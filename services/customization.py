"""Equipment appearance, mounts, costumes, pets, and sticker-book interactions."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import math
import sqlite3
import time

from dso_server.runtime.context import *
from dso_server.runtime import progression_queue
from dso_server.runtime.transport import Session
from dso_server.protocol.item_customization_protocol import (
    APPLY_ITEM_CUSTOMIZATION_COMMAND, CUSTOMIZATION_SLOTS,
    decode_item_customization_changes, apply_item_customizations,
)
from dso_server.gameplay import pvp_arena_rules
from dso_server.gameplay.status_runtime_catalog import load_status_runtime_catalog
from dso_server.gameplay.stickerbook_state import (
    STICKERBOOK_FAVORITE_SLOTS, collector_item_rewards,
    costume_status_effect_wire_ids,
    load_sticker_higher_tiers,
    stickerbook_info_entries,
)
from dso_server.protocol.commerce_protocol import load_purchase_item_definition
from dso_server.protocol.inventory_economy_protocol import (
    InventoryMutationBuilder, credit_currency_template,
)
from dso_server.protocol.item_receipt_protocol import (
    ITEM_RECEIVED_TEMPLATE_CATEGORIES, ItemReceiptGrant, build_item_receipts,
    item_received_message,
)
from dso_server.protocol.player_init_protocol import (
    CURRENCY_CHANGED_COMMAND, ITEM_CUSTOMIZATION_INFO_COMMAND,
    MESSAGE_COMMAND, ItemCustomizationInfo,
)
from dso_server.services.skin_unlock_items import (
    collect_skins, offered_customizations, validate_skin_requests,
)
from dso_server.services.admin_effects import (
    ADMIN_EFFECTS, matching_admin_effects, limited_admin_speed_entries,
)


# Dedicated templates keep admin toggles separate from native gameplay buffs.
ADMIN_SPEED_EFFECT_RESOURCE = ADMIN_EFFECTS["speed"]["resource"]
ADMIN_SPEED_EFFECT_VALUES = ADMIN_EFFECTS["speed"]["values"]


class CustomizationService:
    """Equipment appearance, mounts, costumes, pets, and sticker-book interactions."""

    @staticmethod
    def _select_mount_quickbar_shortcut(
            s: Session, resource_id: str) -> bool:
        """Bind the successfully summoned mount to the shared O shortcut.

        The last mount ridden goes on O, from the album or from the bag: a
        sticker-book mount as a sticker shortcut (kind 2), a mount item that
        is not in the album as an item shortcut (kind 1, used from the bag).
        """

        resource_id = str(resource_id).strip()
        if not resource_id:
            return False
        with s.flow_lock:
            inventory = s.gameplay_inventory
            from_bag = (
                resource_id not in s.gameplay_stickerbook_entries
                and inventory is not None
                and any(
                    str(item.template_id) == resource_id
                    for item in inventory.items
                )
            )
            quick_slots = s.gameplay_quick_slots
            if not isinstance(quick_slots, QuickSlotsInfo) or not quick_slots.quickbars:
                return False
            bars = list(quick_slots.quickbars)
            changed = False
            for bar_index, bar in enumerate(bars):
                slots = list(bar)
                if len(slots) < 17:
                    slots.extend(
                        QuickSlotInfo(0xFFFFFFFF, None)
                        for _ in range(17 - len(slots))
                    )
                selected = QuickSlotInfo(1 if from_bag else 2, resource_id)
                if slots[8] != selected:
                    slots[8] = selected
                    changed = True
                bars[bar_index] = tuple(slots)
            if not changed:
                return False
            updated = QuickSlotsInfo(tuple(bars))
            s.gameplay_quick_slots = updated

        CharacterService._send_stickerbook_commands(
            s,
            (ServerCommand(
                QUICK_SLOTS_INFO_COMMAND,
                updated,
                LOCAL_PLAYER_ACTOR_ID,
            ),),
            label="mount-quickbar-shortcut",
        )
        return True

    @staticmethod
    def _ensure_mercenary_quickbar_shortcut(
            s: Session, resource_id: str) -> bool:
        """Put an owned Shadow Soul in the first free sticker shortcut slot."""

        resource_id = str(resource_id).strip()
        if resource_id.startswith("sb_mercenary_"):
            resource_id = "item_mercenary_" + resource_id.removeprefix(
                "sb_mercenary_"
            )
        if not resource_id.startswith("item_mercenary_"):
            return False

        with s.flow_lock:
            if resource_id not in s.gameplay_stickerbook_entries:
                return False
            quick_slots = s.gameplay_quick_slots
            if not isinstance(quick_slots, QuickSlotsInfo) or not quick_slots.quickbars:
                return False
            bars = list(quick_slots.quickbars)
            first_bar = list(bars[0])
            if len(first_bar) != 17:
                return False
            if any(
                slot.kind == 2 and slot.resource_id == resource_id
                for bar in bars
                for slot in bar
            ):
                return False

            target = 9
            first_bar[target] = QuickSlotInfo(2, resource_id)
            for b_idx in range(len(bars)):
                b_list = list(bars[b_idx])
                while len(b_list) < 17:
                    b_list.append(QuickSlotInfo(0xFFFFFFFF, None))
                b_list[target] = QuickSlotInfo(2, resource_id)
                if b_list[8].kind == 2 and "mercenary" in str(b_list[8].resource_id or ""):
                    b_list[8] = QuickSlotInfo(0xFFFFFFFF, None)
                bars[b_idx] = tuple(b_list)
            updated = QuickSlotsInfo(tuple(bars))
            s.gameplay_quick_slots = updated

        CharacterService._send_stickerbook_commands(
            s,
            (ServerCommand(
                QUICK_SLOTS_INFO_COMMAND,
                updated,
                LOCAL_PLAYER_ACTOR_ID,
            ),),
            label="mercenary-quickbar-shortcut",
        )
        return True

    @staticmethod
    def _select_mercenary_quickbar_shortcut(
            s: Session, resource_id: str) -> bool:
        """Point the mercenary quick slot at the Shadow Soul just activated."""

        resource_id = str(resource_id).strip()
        if resource_id.startswith("sb_mercenary_"):
            resource_id = "item_mercenary_" + resource_id.removeprefix(
                "sb_mercenary_"
            )
        if not resource_id.startswith("item_mercenary_"):
            return False

        with s.flow_lock:
            if resource_id not in s.gameplay_stickerbook_entries:
                return False
            quick_slots = s.gameplay_quick_slots
            if not isinstance(quick_slots, QuickSlotsInfo) or not quick_slots.quickbars:
                return False
            bars = list(quick_slots.quickbars)
            first_bar = list(bars[0])
            if len(first_bar) != 17:
                return False

            def mercenary_resource(slot):
                value = str(slot.resource_id or "").strip()
                if value.startswith("sb_mercenary_"):
                    value = "item_mercenary_" + value.removeprefix(
                        "sb_mercenary_"
                    )
                return value if value.startswith("item_mercenary_") else ""

            target = 9
            has_slot8_mercenary = first_bar[8].kind == 2 and bool(mercenary_resource(first_bar[8]))
            if not has_slot8_mercenary and first_bar[target].resource_id == resource_id:
                return False

            first_bar[target] = QuickSlotInfo(2, resource_id)
            for b_idx in range(len(bars)):
                b_list = list(bars[b_idx])
                while len(b_list) < 17:
                    b_list.append(QuickSlotInfo(0xFFFFFFFF, None))
                b_list[target] = QuickSlotInfo(2, resource_id)
                if b_list[8].kind == 2 and bool(mercenary_resource(b_list[8])):
                    b_list[8] = QuickSlotInfo(0xFFFFFFFF, None)
                bars[b_idx] = tuple(b_list)
            updated = QuickSlotsInfo(tuple(bars))
            s.gameplay_quick_slots = updated

        CharacterService._send_stickerbook_commands(
            s,
            (ServerCommand(
                QUICK_SLOTS_INFO_COMMAND,
                updated,
                LOCAL_PLAYER_ACTOR_ID,
            ),),
            label="active-mercenary-quickbar-shortcut",
        )
        return True

    @staticmethod
    def _mercenary_owner_aura_effects(
            s: Session, monster_id: str) -> tuple[int, ...]:
        """Resolve player-facing buffs authored by a Shadow Soul's auras."""

        combat = s.gameplay_combat_state
        if combat is None:
            return ()
        path = combat.encounter.static_database_path
        is_hub = str(combat.encounter.map_id).casefold() in {
            "a0200_kingscity", "b1200_hub",
        }
        with sqlite3.connect(
            f"file:{path.as_posix()}?mode=ro", uri=True
        ) as database:
            row = database.execute(
                "SELECT PermanentStatusEffect FROM _Template_Monster "
                "WHERE Id=? LIMIT 1",
                (str(monster_id),),
            ).fetchone()
            if row is None:
                return ()
            effect_ids: list[int] = []
            seen: set[str] = set()
            pending: list[str] = []
            for resource_id in str(row[0] or "").split(";"):
                resource_id = resource_id.strip()
                if not resource_id:
                    continue
                aura = database.execute(
                    "SELECT AuraEffectId, COALESCE(AuraTargets, '') "
                    "FROM _Template_StatusEffect WHERE Id=? LIMIT 1",
                    (resource_id,),
                ).fetchone()
                if aura is None or not ({
                    token.strip().casefold()
                    for token in str(aura[1] or "").replace(",", ";").split(";")
                } & {"summoner", "allies"}):
                    continue
                pending.extend(
                    child.strip() for child in str(aura[0] or "").split(";")
                    if child.strip()
                )
            while pending:
                resource_id = pending.pop(0)
                if resource_id in seen:
                    continue
                seen.add(resource_id)
                child = database.execute(
                    "SELECT rowid-1, Groups, COALESCE(StartModifiers, '') "
                    "FROM _Template_StatusEffect WHERE Id=? LIMIT 1",
                    (resource_id,),
                ).fetchone()
                if child is None:
                    continue
                groups = {
                    token.strip().casefold()
                    for token in str(child[1] or "").replace(",", ";").split(";")
                }
                if "buffui" in groups:
                    effect_ids.append(int(child[0]))
                    continue
                for instruction in str(child[2] or "").split(";"):
                    parts = [part.strip() for part in instruction.split(",")]
                    if not parts or not parts[0].casefold().startswith(
                        "actorstatuseffect:add"
                    ) or len(parts) < 2:
                        continue
                    options = {
                        part.partition(":")[0].casefold():
                        part.partition(":")[2].casefold()
                        for part in parts[2:] if ":" in part
                    }
                    if options.get("on", "immediate") not in {
                        "immediate", "immediatemanaged",
                    }:
                        continue
                    if is_hub and options.get("disableonruleset") == "hub":
                        continue
                    pending.append(parts[1])
            return tuple(dict.fromkeys(effect_ids))

    @staticmethod
    def _activate_mercenary(
            self, s: Session, definition, *, source: str) -> bool:
        """Activate an authored ShadowSoul item and publish its companion.

        Mercenary items are reusable inventory/sticker-book entries, not
        consumables.  Their ``ShadowSoul:<monster>`` status program starts the
        client effect, while the ordinary player-summon lifecycle creates the
        authoritative actor visible to every player on the map.
        """

        if definition is None or definition.kind != "mercenary":
            return False
        if pvp_arena_rules.arena_active(s):
            # A PvP arena never hosts a Shadow Soul, and the arena entry
            # already retired the one that was out.
            return False
        monster_id = ""
        for encoded in str(definition.start_modifiers or "").split(";"):
            kind, separator, arguments = encoded.partition(":")
            if not separator or kind.strip().casefold() != "shadowsoul":
                continue
            monster_id = arguments.split(";", 1)[0].strip()
            break
        if not monster_id:
            raise ValueError(
                f"mercenary {definition.resource_id!r} has no ShadowSoul target"
            )

        with s.flow_lock:
            combat = s.gameplay_combat_state
            character = s.gameplay_character
            move = s.gameplay_last_move
            if (
                not s.connected
                or combat is None
                or character is None
                or (move is None and s.gameplay_spawn_position is None)
            ):
                # Sticker-book input can arrive while the client is entering
                # a map. There is no authoritative position/combat state to
                # attach the summon to yet, so treat this as an unavailable
                # action instead of raising through the gameplay dispatcher.
                return False
            owner_actor_id = (
                s.gameplay_remote_actor_id
                or CharacterService._remote_actor_id(character.character_id)
            )
            generation = s.gameplay_chase_generation
            tick = int(s.gameplay_chase_server_tick) & 0xFFFFFFFF
            if tick == 0:
                tick = int(
                    move.start_tick if move is not None else server_time() // 40
                ) & 0xFFFFFFFF
            level = max(1, int(character.level))
            class_name = CLASS_NAMES.get(int(character.class_id), "mage")
            position = (
                combat.encounter.coordinate_frame.wire_to_world(
                    move.relative_position
                )
                if move is not None
                else tuple(float(value) for value in s.gameplay_spawn_position)
            )
            yaw = float(getattr(move, "yaw", 0.0))

        summon_definition = load_socket_minion_definition(
            self.static_database_path,
            monster_id,
            1,
            (0.0, 0.0, 0.0, 0.0),
        )
        if summon_definition is None:
            raise ValueError(
                f"mercenary target {monster_id!r} is missing from the static database"
            )
        owner_auras = self._mercenary_owner_aura_effects(s, monster_id)
        summon_definition = replace(
            summon_definition,
            category="mercenary",
            amount=1,
            limit=1,
            lifetime_seconds=0.0,
            owner_despawn_range=float("inf"),
            follows_owner=True,
        )
        # Apply the database-authored status effect locally and to nearby
        # viewers. The summon lifecycle below owns the actual actor/combat;
        # the item's separate CoolDownCategory belongs to the client action UI.
        with s.flow_lock:
            instance_id = int(s.gameplay_next_status_effect_instance_id)
            s.gameplay_next_status_effect_instance_id += 1
            start_tick = int(s.gameplay_chase_server_tick or tick) & 0xFFFFFFFF
        status_entry = StatusEffectEntry(
            effect_id=int(definition.status_effect_wire_id),
            instance_id=instance_id,
            # The companion remains active until another Shadow Soul replaces
            # it. A one-second database duration made the buff icon disappear
            # while the summoned actor kept following the player.
            end_tick=0,
            tick_interval=0,
            start_tick=0,
            stack_index=0,
            total_duration=0,
            source_level=100,
            source_actor_id=LOCAL_PLAYER_ACTOR_ID,
            update_timing=False,
            stacked=False,
            permanent=True,
            has_details=True,
            values=tuple(definition.values),
        )
        aura_entries = []
        with s.flow_lock:
            for effect_id in owner_auras:
                aura_entries.append(StatusEffectEntry(
                    effect_id=int(effect_id),
                    instance_id=int(s.gameplay_next_status_effect_instance_id),
                    end_tick=0,
                    # Permanent monster effects and sticker-book collector
                    # buffs carry the server tick rate even with end_tick=0.
                    # A zero tick rate leaves these aura children visible but
                    # prevents the client from evaluating their modifiers.
                    tick_interval=SERVER_TICKS_PER_SECOND,
                    start_tick=start_tick,
                    stack_index=0,
                    total_duration=0,
                    source_level=100,
                    source_actor_id=LOCAL_PLAYER_ACTOR_ID,
                    update_timing=False,
                    stacked=False,
                    permanent=True,
                    has_details=True,
                    values=(0.0, 0.0, 0.0, 0.0, 0.0),
                ))
                s.gameplay_next_status_effect_instance_id += 1
        aura_entries = tuple(aura_entries)
        with s.flow_lock:
            previous_status = getattr(
                s, "gameplay_mercenary_status_effect", None
            )
            previous_aura = getattr(
                s, "gameplay_mercenary_aura_status_effect", None
            )
            previous_auras = tuple(getattr(
                s, "gameplay_mercenary_aura_status_effects", ()
            ))
            if previous_aura is not None:
                previous_auras = (previous_aura, *previous_auras)
            # The legacy single field repeats the first entry of the list: one
            # removal per aura instance, not two in the same status batch.
            unique_auras = {}
            for previous in previous_auras:
                unique_auras.setdefault(int(previous.instance_id), previous)
            previous_auras = tuple(unique_auras.values())
            s.gameplay_mercenary_status_effect = status_entry
            s.gameplay_mercenary_aura_status_effect = (
                aura_entries[0] if aura_entries else None
            )
            s.gameplay_mercenary_aura_status_effects = aura_entries
            s.gameplay_active_mercenary = str(definition.resource_id)
            s.gameplay_mercenary_restore_pending = False
            for previous in (previous_status, *previous_auras):
                if previous is not None:
                    s.gameplay_persistent_status_effects.pop(
                        int(previous.instance_id), None
                    )
            s.gameplay_persistent_status_effects[
                int(status_entry.instance_id)
            ] = status_entry
            for aura_entry in aura_entries:
                s.gameplay_persistent_status_effects[
                    int(aura_entry.instance_id)
                ] = aura_entry
        status_entries = []
        if previous_status is not None:
            status_entries.append(replace(
                previous_status,
                has_details=False,
                values=(),
            ))
        for previous_aura in previous_auras:
            status_entries.append(replace(
                previous_aura,
                has_details=False,
                values=(),
            ))
        status_entries.append(status_entry)
        status_entries.extend(aura_entries)
        status = StatusEffect(False, tuple(status_entries))
        s.send_reliable_ordered(
            encode_status_effect_batch(status, actor_id=LOCAL_PLAYER_ACTOR_ID),
            track=True,
            label="mercenary-shadow-soul-activated",
        )
        if s.gameplay_presence_callback is not None:
            s.gameplay_presence_callback(s, ("status_effects", (status,)))

        # The owner aura's BuffUI child is also the server-side modifier
        # source. Rebuild vitals and summon damage after installing it so the
        # health/damage bonuses affect authoritative combat immediately.
        CharacterService._refresh_player_combat_vitals(
            s, inventory_changed=False,
        )
        modifier_sources = tuple(
            CharacterService._active_skill_modifier_sources(s)
        )
        with s.flow_lock:
            inventory = s.gameplay_inventory
        stats = calculate_player_combat_stats(
            combat.encounter.static_database_path,
            cache_owner=s,
            class_name=class_name,
            level=level,
            inventory=inventory,
            modifier_sources=modifier_sources,
        )

        CharacterService._resolve_player_summon(
            s,
            generation,
            ("mercenary-summon", owner_actor_id, start_tick),
            summon_definition,
            int(owner_actor_id),
            position,
            yaw,
            level,
            start_tick,
            (stats.minimum_damage, stats.maximum_damage),
            modifier_sources,
            round_token=CharacterService._pvp_round_token(s),
        )
        quickbar_updated = CharacterService._select_mercenary_quickbar_shortcut(
            s, definition.resource_id
        )
        # Sticker-book activation can restore the Shadow Soul after map
        # initialization has already performed its town rest. Apply the rest
        # after the aura and summon are fully installed so the final maxima
        # are authoritative before this activation is persisted.
        CharacterService._restore_player_full_vitals_in_hub(s)
        CharacterService._persist_gameplay_session(
            self,
            s,
            reason=(
                f"Shadow Soul activated: {definition.resource_id}"
                + (" and quickbar shortcut added" if quickbar_updated else "")
            ),
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] activated mercenary "
            f"{definition.resource_id!r} -> {monster_id!r} from {source}"
        )
        return True

    def _handle_item_customization(self, s: Session, payload: bytes) -> None:
        changes = decode_item_customization_changes(payload)
        with s.flow_lock:
            if (s.gameplay_inventory is None or s.gameplay_currency_state is None
                    or s.gameplay_character is None):
                raise ValueError('customization requires initialized player state')
            previous_currency = s.gameplay_currency_state
            purchased_skins = validate_skin_requests(self, s, changes)
            mutation, currency, items = apply_item_customizations(
                s.gameplay_inventory, s.gameplay_currency_state, changes,
                database_path=self.static_database_path,
                class_id=s.gameplay_character.class_id, level=s.gameplay_character.level,
                next_item_id=s.gameplay_next_item_id,
            )
            inventory_changed = bool(items) or currency != previous_currency
            response_items = {
                int(item.item_id): item for item in items
            }
            # GameItem::GetSkins returns no render skins when ItemInfo.field_3e
            # is false. Change that flag in authoritative item state, then send
            # the normal ItemUpdateCommand so the local client posts its
            # RefreshItemSkin event. The item and equipment allocation remain
            # intact; only this item's render-skin gate changes.
            for change in changes:
                if not (change.skin or change.effect_skin):
                    continue
                inventory_slot = CUSTOMIZATION_SLOTS[int(change.slot_type)]
                for item_id, slots in mutation.inventory.equipment_slots.items():
                    if inventory_slot not in slots:
                        continue
                    item = next(
                        (
                            value for value in mutation.inventory.items
                            if int(value.item_id) == int(item_id)
                        ),
                        None,
                    )
                    if item is not None:
                        item.field_3e = not bool(change.effect_skin)
                        response_items[int(item.item_id)] = item
                    break
            packets = []
            if inventory_changed:
                packets.append(encode_server_command_batch((
                    ServerCommand(CURRENCY_CHANGED_COMMAND, currency, LOCAL_PLAYER_ACTOR_ID),
                    ServerCommand(INVENTORY_INFO_COMMAND, mutation.delta, LOCAL_PLAYER_ACTOR_ID),
                    ServerCommand(INVENTORY_INFO_COMMAND, mutation.final, LOCAL_PLAYER_ACTOR_ID),
                )))
            packets.extend(
                encode_item_info_response(
                    item, actor_id=LOCAL_PLAYER_ACTOR_ID
                )
                for item in response_items.values()
            )
            s.gameplay_inventory = mutation.inventory
            s.gameplay_currency_state = currency
            s.gameplay_next_item_id = mutation.next_item_id
            s.gameplay_client_command_state[APPLY_ITEM_CUSTOMIZATION_COMMAND] = changes
            hidden_skins = dict(
                getattr(s, "gameplay_hidden_equipment_skins", {})
            )
            for change in changes:
                if change.effect_skin:
                    # Client enum order: AddCustomization, RemoveCustomization,
                    # ShowSkin, HideSkin, AddColor, RemoveColor.
                    hidden_skins[int(change.slot_type)] = change.effect_skin
                elif change.skin:
                    hidden_skins.pop(int(change.slot_type), None)
            s.gameplay_hidden_equipment_skins = hidden_skins
        CharacterService._accept_gameplay_state_command(s, APPLY_ITEM_CUSTOMIZATION_COMMAND)
        for packet, bits in packets:
            CharacterService._send_world_loot_state_batch(
                s, packet, bits, label='item-customization')
        character = s.gameplay_character
        class_name = (
            CLASS_NAMES.get(int(character.class_id), "mage")
            if character is not None else "mage"
        )
        if purchased_skins:
            collect_skins(self, s, purchased_skins, reason="skin purchased")
        customization_info = ItemCustomizationInfo(
            offered_customizations(self, s, class_name)
        )
        s.send_reliable_ordered(
            encode_server_command_batch((
                ServerCommand(
                    ITEM_CUSTOMIZATION_INFO_COMMAND,
                    customization_info,
                    LOCAL_PLAYER_ACTOR_ID,
                ),
            )),
            track=True,
            label="item-customization-info-refresh",
        )
        CharacterService._request_account_save(s, 'equipment appearance changed', flush=True)
        if s.gameplay_presence_callback is not None:
            s.gameplay_presence_callback(s, 'appearance')

    @staticmethod
    def _accept_gameplay_state_command(s: Session, command_id: int) -> int:
        """Record one decoded client gameplay command occurrence."""

        with s.flow_lock:
            count = s.gameplay_client_command_counts.get(command_id, 0) + 1
            s.gameplay_client_command_counts[command_id] = count
        if VERBOSE_PACKET_LOGGING:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] recorded client command "
                f"0x{command_id:04x} (occurrence {count})"
            )
        return count

    def _toggle_admin_speed(self, s: Session) -> bool:
        """Toggle a durable +100% movement bonus on this character only."""
        return CustomizationService._set_admin_effect(self, s, "speed", None)

    def _set_admin_effect(self, s: Session, effect: str, enabled: bool | None) -> bool:
        preset = ADMIN_EFFECTS.get(effect)
        if preset is None:
            raise ValueError("unknown admin effect")
        catalog = load_status_runtime_catalog(self.static_database_path)
        effect_id = catalog.effect_ids.get(preset["resource"])
        if effect_id is None:
            raise ValueError("admin buff data is missing; install it on the server and client")
        with s.flow_lock:
            if (
                not s.connected or not s.gameplay_mode
                or s.gameplay_character is None
                or not s.gameplay_initialization_sent
                or not s.gameplay_presence_ready
                or s.gameplay_presence_departed
                or s.gameplay_exit_transition_started
            ):
                raise ValueError("the character is not ready; try again after entering the map")
            current = matching_admin_effects(s.gameplay_persistent_status_effects.values(),
                                             effect_id, preset)
            enabled = not current if enabled is None else enabled
            if enabled == bool(current):
                return enabled
            if enabled:
                # Match live mount/sticker additions; map initialization
                # separately rebases saved admin effects to tick zero.
                last_move = s.gameplay_last_move
                start_tick = (
                    int(last_move.start_tick) + 1 if last_move is not None
                    else max(1, int(s.gameplay_chase_server_tick), server_time() // 40)
                ) & 0xFFFFFFFF
                instance_id = s.gameplay_next_status_effect_instance_id
                s.gameplay_next_status_effect_instance_id += 1
                entry = StatusEffectEntry(
                    effect_id=effect_id, instance_id=instance_id,
                    end_tick=0, tick_interval=25, start_tick=start_tick, stack_index=0,
                    total_duration=0, source_level=100, source_actor_id=LOCAL_PLAYER_ACTOR_ID,
                    update_timing=False, stacked=False, permanent=True,
                    has_details=True, values=preset["values"],
                )
                s.gameplay_persistent_status_effects[instance_id] = entry
                entries = (entry,)
            else:
                entries = tuple(
                    replace(entry, has_details=False, values=()) for entry in current
                )
                for entry in current:
                    s.gameplay_persistent_status_effects.pop(entry.instance_id)
        if enabled and effect == "speed":
            adjustment = CustomizationService._refresh_admin_speed(
                s, static_database_path=self.static_database_path, publish=False,
            )
            if adjustment is not None:
                entries = tuple(e for e in adjustment.entries if e.has_details)
        status = StatusEffect(clear_existing=False, entries=entries)
        s.send_reliable_ordered(
            encode_status_effect_batch(status, actor_id=LOCAL_PLAYER_ACTOR_ID),
            track=True, label="admin-speed-toggle" if effect == "speed" else "admin-effect",
        )
        if s.gameplay_presence_callback is not None:
            s.gameplay_presence_callback(s, ("status_effects", (status,)))
        CharacterService._persist_gameplay_session(self, s, reason="admin effect changed")
        return enabled

    @staticmethod
    def _refresh_admin_speed(
            s: Session, *, stats=None, static_database_path=None, publish=True):
        """Keep the enabled admin bonus within the native Move command range."""
        with s.flow_lock:
            if not s.gameplay_persistent_status_effects or s.gameplay_character is None:
                return None
            combat = s.gameplay_combat_state
        path = static_database_path or (
            combat.encounter.static_database_path if combat is not None
            else DEFAULT_STATIC_DB_PATH
        )
        catalog = load_status_runtime_catalog(path)
        preset = ADMIN_EFFECTS["speed"]
        if not matching_admin_effects(tuple(s.gameplay_persistent_status_effects.values()),
                                     catalog.effect_ids.get(preset["resource"]), preset):
            return None
        sources = CharacterService._active_skill_modifier_sources(s) if stats is None else ()
        with s.flow_lock:
            character = s.gameplay_character
            inventory = s.gameplay_inventory
            previous = dict(s.gameplay_persistent_status_effects)
        if stats is None:
            stats = calculate_player_combat_stats(
                path, cache_owner=s,
                class_name=CLASS_NAMES.get(int(character.class_id), "mage"),
                level=max(1, int(character.level)), inventory=inventory,
                modifier_sources=sources,
            )
        replacements = limited_admin_speed_entries(previous.values(), catalog, stats)
        if not replacements:
            return None
        with s.flow_lock:
            if (s.gameplay_inventory is not inventory or s.gameplay_character is not character
                    or s.gameplay_persistent_status_effects != previous):
                return None
            tick = ((int(s.gameplay_last_move.start_tick) + 1)
                    if s.gameplay_last_move is not None else server_time() // 40) & 0xFFFFFFFF
            entries = []
            for replacement in replacements:
                old = s.gameplay_persistent_status_effects.pop(replacement.instance_id)
                # Remove and re-add explicitly, so the client recomputes the
                # modifier even when its template and duration are unchanged.
                replacement = replace(replacement,
                    instance_id=s.gameplay_next_status_effect_instance_id,
                    start_tick=tick, stack_index=0)
                s.gameplay_next_status_effect_instance_id += 1
                s.gameplay_persistent_status_effects[replacement.instance_id] = replacement
                entries.extend((replace(old, has_details=False, values=()), replacement))
            status = StatusEffect(False, tuple(entries))
        if publish:
            s.send_reliable_ordered(
                encode_status_effect_batch(status, actor_id=LOCAL_PLAYER_ACTOR_ID),
                track=True, label="admin-speed-adjust",
            )
            if s.gameplay_presence_callback is not None:
                s.gameplay_presence_callback(s, ("status_effects", (status,)))
        return status

    @staticmethod
    def _send_mount_effect(
            s: Session, state, *, active: bool, label: str) -> None:
        effect = mount_status_effect(
            state,
            actor_id=LOCAL_PLAYER_ACTOR_ID,
            active=active,
        )
        packet = encode_status_effect_batch(
            effect,
            actor_id=LOCAL_PLAYER_ACTOR_ID,
        )
        s.send_reliable_ordered(
            packet,
            track=True,
            label=label,
        )
        if s.gameplay_presence_callback is not None:
            s.gameplay_presence_callback(
                s, ("status_effect", effect)
            )

    @staticmethod
    def _remove_mount_ride(
            s: Session, *, reason: str, label: str = "mount-ride-remove",
            persist: bool = True) -> bool:
        """Remove the authoritative ride and its persisted status atomically."""

        with s.flow_lock:
            active_ride = s.gameplay_mount_ride
            if active_ride is None:
                return False
            s.gameplay_mount_ride = None
            s.gameplay_persistent_status_effects.pop(
                active_ride.instance_id, None
            )
            restored_groundmarker_entry = None
            if "vanitygroundmarker" in s.gameplay_active_decorations:
                resource_id, instance_id = s.gameplay_active_decorations["vanitygroundmarker"]
                if resource_id and instance_id is None:
                    combat = getattr(s, "gameplay_combat_state", None)
                    path = (
                        combat.encounter.static_database_path
                        if combat is not None
                        else DEFAULT_STATIC_DB_PATH
                    )
                    definition = load_sticker_definition(path, resource_id)
                    if definition is not None:
                        new_instance_id = s.gameplay_next_status_effect_instance_id
                        s.gameplay_next_status_effect_instance_id += 1
                        last_move = getattr(s, "gameplay_last_move", None)
                        start_tick = (
                            (last_move.start_tick + 1) & 0xFFFFFFFF
                            if last_move is not None
                            else (server_time() // 40) & 0xFFFFFFFF
                        )
                        new_effect = sticker_status_entry(
                            definition,
                            instance_id=new_instance_id,
                            start_tick=start_tick,
                            actor_id=LOCAL_PLAYER_ACTOR_ID,
                            active=True,
                        )
                        s.gameplay_persistent_status_effects[new_instance_id] = new_effect
                        s.gameplay_active_decorations["vanitygroundmarker"] = (
                            resource_id, new_instance_id,
                        )
                        restored_groundmarker_entry = new_effect
        CharacterService._send_mount_effect(
            s,
            active_ride,
            active=False,
            label=label,
        )
        if restored_groundmarker_entry is not None:
            restore_effect = StatusEffect(
                clear_existing=False,
                entries=(restored_groundmarker_entry,),
            )
            packet = encode_status_effect_batch(
                restore_effect,
                actor_id=LOCAL_PLAYER_ACTOR_ID,
            )
            s.send_reliable_ordered(
                packet,
                track=True,
                label="groundmarker-restore",
            )
            if s.gameplay_presence_callback is not None:
                s.gameplay_presence_callback(
                    s, ("status_effect", restore_effect)
                )
        CharacterService._refresh_admin_speed(s)
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] unmounted "
            f"{active_ride.definition.mount_resource_id} ({reason})"
        )
        callback = s.gameplay_persist_callback
        if persist and callback is not None:
            callback(s, f"mount removed: {reason}")
        return True

    @staticmethod
    def _cancel_mount_cast(s: Session, reason: str = 'cancelled') -> bool:
        with s.flow_lock:
            state = s.gameplay_mount_cast
            timer = s.gameplay_mount_cast_timer
            if state is None:
                return False
            s.gameplay_mount_cast = None
            s.gameplay_mount_cast_timer = None
            s.gameplay_mount_generation += 1
        if timer is not None:
            timer.cancel()
        CharacterService._send_mount_effect(
            s,
            state,
            active=False,
            label='mount-cast-remove',
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] removed mount cast "
            f"{state.definition.stickerbook_resource_id} ({reason})"
        )
        return True

    def _complete_mount_cast(
            self, s: Session, generation: int) -> None:
        if not self.is_session_current(s):
            return
        with s.flow_lock:
            cast = s.gameplay_mount_cast
            if cast is None or generation != s.gameplay_mount_generation:
                return
            ride_instance_id = s.gameplay_next_status_effect_instance_id
            s.gameplay_next_status_effect_instance_id += 1
            ride = begin_mount_ride(
                cast,
                instance_id=ride_instance_id,
            )
            s.gameplay_mount_cast = None
            s.gameplay_mount_cast_timer = None
            s.gameplay_mount_ride = ride
            ride_effect = mount_status_effect(
                ride,
                actor_id=LOCAL_PLAYER_ACTOR_ID,
                active=True,
            ).entries[0]
            s.gameplay_persistent_status_effects[
                ride_effect.instance_id
            ] = ride_effect

            # Suppress active groundmarker (alchemy circle) while mounted
            groundmarker_removal_entry = None
            if "vanitygroundmarker" in s.gameplay_active_decorations:
                resource_id, instance_id = s.gameplay_active_decorations["vanitygroundmarker"]
                if instance_id is not None:
                    old_effect = s.gameplay_persistent_status_effects.pop(
                        int(instance_id), None
                    )
                    s.gameplay_active_decorations["vanitygroundmarker"] = (
                        resource_id, None,
                    )
                    if old_effect is not None:
                        groundmarker_removal_entry = replace(
                            old_effect,
                            end_tick=0,
                            tick_interval=old_effect.tick_interval,
                            stack_index=0,
                            total_duration=old_effect.total_duration,
                            update_timing=False,
                            stacked=False,
                            permanent=bool(old_effect.permanent),
                            has_details=False,
                            values=(),
                            field_38=False,
                            field_3c=0xFF,
                            shape_values=(),
                        )

        CharacterService._achievement_feed(
            self, s, "use", (ride.definition.stickerbook_resource_id,),
        )

        # Retail puts both 0x004f commands in one reliable 0x85 batch: ride
        # addition first, followed by the completed-cast removal.
        transitions = mount_transition_status_effects(
            cast,
            ride,
            actor_id=LOCAL_PLAYER_ACTOR_ID,
        )
        adjustment = CharacterService._refresh_admin_speed(
            s, static_database_path=self.static_database_path, publish=False,
        )
        if adjustment is not None:
            transitions = (adjustment,) + transitions
        packet = encode_monster_spawn_batch(
            MonsterSpawnBatch(
                tuple(
                    StatusEffectServerCommand(
                        value,
                        LOCAL_PLAYER_ACTOR_ID,
                    )
                    for value in transitions
                )
            )
        )
        s.send_reliable_ordered(
            packet,
            track=True,
            label='mount-cast-to-ride',
        )
        if s.gameplay_presence_callback is not None:
            s.gameplay_presence_callback(
                s, ("status_effects", transitions)
            )
        if groundmarker_removal_entry is not None:
            # Send the circle removal after the mount state so the client's
            # ride transition cannot re-render the groundmarker from the same
            # batch.
            removal = StatusEffect(
                clear_existing=False,
                entries=(groundmarker_removal_entry,),
            )
            s.send_reliable_ordered(
                encode_status_effect_batch(
                    removal, actor_id=LOCAL_PLAYER_ACTOR_ID
                ),
                track=True,
                label="groundmarker-suppress",
            )
            if s.gameplay_presence_callback is not None:
                s.gameplay_presence_callback(s, ("status_effect", removal))
        CharacterService._select_mount_quickbar_shortcut(
            s, ride.definition.stickerbook_resource_id
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] completed mount cast; applied "
            f"{ride.definition.mount_resource_id} to actor "
            f"{LOCAL_PLAYER_ACTOR_ID}"
        )
        CharacterService._persist_gameplay_session(
            self, s, reason='mount summoned'
        )

    def _achievement_on_stickerbook_changed(self, s: Session) -> None:
        """Count owned cosmetics, independent of favorites and tier upgrades."""

        with s.flow_lock:
            owned = tuple(s.gameplay_stickerbook_entries)
        by_kind = {}
        for resource in owned:
            definition = load_sticker_definition(self.static_database_path, resource)
            if definition is not None:
                by_kind.setdefault(definition.kind, set()).add(definition.resource_id)
        for kind, parameter in (("costume", "Costumes"), ("mount", "Mounts"),
                                ("pet", "Pets"), ("emote", "Emotes")):
            CharacterService._achievement_feed(
                self, s, "stickerbook", (parameter,),
                progress=len(by_kind.get(kind, ())),
            )

    def _grant_stickerbook_rewards(self, s: Session) -> None:
        """Pay the item rewards the collection has reached, each one once.

        The client has no claim command: its window only compares the owned
        count with each threshold, so reaching one is the claim. A reward the
        bags cannot hold stays pending for the next sticker or map entry.
        """

        for _attempt in range(3):
            with s.flow_lock:
                if (s.gameplay_exit_transition_started or not s.connected
                        or s.gameplay_character is None):
                    return
                inventory = original_inventory = s.gameplay_inventory
                currency = original_currency = s.gameplay_currency_state
                wallet = dict(s.gameplay_game_currencies)
                original_wallet = dict(wallet)
                next_item_id = int(s.gameplay_next_item_id)
                original_next_item_id = next_item_id
                paid = tuple(s.gameplay_stickerbook_rewards)
                owned = tuple(s.gameplay_stickerbook_entries)
                level = max(1, int(s.gameplay_character.level))
            if not owned or inventory is None or currency is None:
                return
            pending = tuple(
                reward for reward in collector_item_rewards(
                    self.static_database_path, owned,
                )
                if reward.key not in paid
            )
            if not pending:
                return
            commands = []
            granted = []
            for reward in pending:
                try:
                    credit = credit_currency_template(
                        self.static_database_path, currency, wallet,
                        reward.template_id, reward.amount,
                        scale_by_item_value=False,
                    )
                    if credit is not None:
                        receipts, next_item_id = build_item_receipts(
                            inventory, inventory, (), {},
                            (ItemReceiptGrant(
                                reward.template_id, reward.amount,
                                materialized=False,
                            ),),
                            next_item_id=next_item_id,
                        )
                        if credit.currency != currency:
                            commands.append(ServerCommand(
                                CURRENCY_CHANGED_COMMAND, credit.currency,
                                LOCAL_PLAYER_ACTOR_ID,
                            ))
                        if credit.game_currency_update is not None:
                            commands.append(ServerCommand(
                                GAME_CURRENCY_CHANGED_COMMAND,
                                credit.game_currency_update,
                                LOCAL_PLAYER_ACTOR_ID,
                            ))
                        currency = credit.currency
                        wallet = dict(credit.game_currencies)
                        final_commands = ()
                    else:
                        definition = load_purchase_item_definition(
                            self.static_database_path, reward.template_id,
                        )
                        builder = InventoryMutationBuilder(inventory, next_item_id)
                        builder.add_item(definition, reward.amount, item_level=level)
                        mutation = builder.finish()
                        receipts, next_item_id = build_item_receipts(
                            inventory, mutation.inventory,
                            (item.item_id for item in mutation.changed_items),
                            mutation.replacements,
                            (ItemReceiptGrant(
                                definition.template_id, reward.amount,
                                include_template_id=(
                                    definition.item_category
                                    in ITEM_RECEIVED_TEMPLATE_CATEGORIES
                                ),
                            ),),
                            next_item_id=mutation.next_item_id,
                        )
                        inventory = mutation.inventory
                        # The client asserts on an ingredient-bag stack in a
                        # delta (see the Season Pass claim): send the full view.
                        if set(item.item_id for item in mutation.changed_items
                               ).intersection(inventory.ingredient_bag_item_ids):
                            commands.append(ServerCommand(
                                INVENTORY_INFO_COMMAND, inventory,
                                LOCAL_PLAYER_ACTOR_ID,
                            ))
                            final_commands = ()
                        else:
                            commands.append(ServerCommand(
                                INVENTORY_INFO_COMMAND, mutation.delta,
                                LOCAL_PLAYER_ACTOR_ID,
                            ))
                            final_commands = (ServerCommand(
                                INVENTORY_INFO_COMMAND, mutation.final,
                                LOCAL_PLAYER_ACTOR_ID,
                            ),)
                except (OSError, ValueError, KeyError) as exc:
                    print(
                        f"[{GAMEPLAY_SERVICE_NAME}] sticker-book reward "
                        f"{reward.key!r} pending: {exc}"
                    )
                    continue
                commands.extend(ServerCommand(
                    MESSAGE_COMMAND, item_received_message(receipt),
                    LOCAL_PLAYER_ACTOR_ID,
                ) for receipt in receipts)
                commands.extend(final_commands)
                granted.append(reward.key)
            if not granted:
                return
            packet, packet_bits = encode_server_command_batch(
                tuple(commands), include_terminator=True,
            )
            with s.flow_lock:
                if (s.gameplay_inventory is not original_inventory
                        or s.gameplay_currency_state != original_currency
                        or dict(s.gameplay_game_currencies) != original_wallet
                        or int(s.gameplay_next_item_id) != original_next_item_id
                        or tuple(s.gameplay_stickerbook_rewards) != paid):
                    continue
                s.gameplay_inventory = inventory
                s.gameplay_currency_state = currency
                s.gameplay_game_currencies = wallet
                s.gameplay_next_item_id = next_item_id
                s.gameplay_stickerbook_rewards = (*paid, *granted)
            break
        else:
            return
        CharacterService._request_account_save(
            s, "Collector's Bag rewards granted", flush=True,
        )
        s.send_reliable_ordered_split(
            packet, total_bit_length=packet_bits, track=True,
            label_prefix="stickerbook-rewards",
        )
        for currency_id, balance in wallet.items():
            gained = int(balance) - int(original_wallet.get(currency_id, 0))
            if gained > 0:
                CharacterService._achievement_feed(
                    self, s, "collectedgamecurrency", (currency_id,), count=gained,
                )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] granted {len(granted)} sticker-book "
            f"reward(s) to {s.addr}: {granted}"
        )

    def _handle_add_stickerbook_from_inventory(
            self, s: Session, payload: bytes) -> None:
        """Consume one inventory item and permanently unlock its cosmetic."""

        request = decode_add_stickerbook_from_inventory(payload)
        with s.flow_lock:
            inventory = copy.deepcopy(s.gameplay_inventory)
            next_item_id = int(s.gameplay_next_item_id)
            owned = dict(s.gameplay_stickerbook_entries)
            persistent_effects = dict(
                s.gameplay_persistent_status_effects
            )
            next_status_effect_instance_id = int(
                s.gameplay_next_status_effect_instance_id
            )
            s.gameplay_client_command_state[
                ADD_STICKER_BOOK_FROM_INVENTORY_COMMAND
            ] = request
        CharacterService._accept_gameplay_state_command(
            s, ADD_STICKER_BOOK_FROM_INVENTORY_COMMAND
        )
        if inventory is None:
            raise ValueError("player inventory is not initialized")
        item = next(
            (
                entry
                for entry in inventory.items
                if entry.item_id == request.item_id
            ),
            None,
        )
        if item is None:
            raise ValueError(
                f"sticker-book source item {request.item_id} is missing"
            )
        definition = load_sticker_definition(
            self.static_database_path, item.template_id
        )
        if definition is None:
            raise ValueError(
                f"item {item.template_id!r} is not a live sticker-book item"
            )
        if any(alias in owned for alias in definition.aliases):
            raise ValueError(
                f"sticker-book item {definition.resource_id!r} is owned"
            )

        mutation = consume_sticker_inventory_item(
            inventory,
            request.item_id,
            next_item_id=next_item_id,
        )
        entry = StickerbookEntry(2, 0, definition.resource_id)
        owned[definition.resource_id] = entry
        collector_transition = reconcile_collector_effects(
            self.static_database_path,
            set(owned),
            persistent_effects,
            actor_id=LOCAL_PLAYER_ACTOR_ID,
            next_instance_id=next_status_effect_instance_id,
            server_tick=(server_time() // 40) & 0xFFFFFFFF,
        )
        commands = [
                ServerCommand(
                    INVENTORY_INFO_COMMAND,
                    mutation.delta,
                    LOCAL_PLAYER_ACTOR_ID,
                ),
                ServerCommand(
                    INVENTORY_INFO_COMMAND,
                    mutation.final,
                    LOCAL_PLAYER_ACTOR_ID,
                ),
                ServerCommand(
                    STICKERBOOK_ITEM_INFO_COMMAND,
                    StickerbookItemInfo(1, entry),
                    LOCAL_PLAYER_ACTOR_ID,
                ),
        ]
        if collector_transition.status_effect is not None:
            commands.append(
                ServerCommand(
                    STATUS_EFFECT_COMMAND,
                    collector_transition.status_effect,
                    LOCAL_PLAYER_ACTOR_ID,
                )
            )
        packet, packet_bits = encode_server_command_batch(
            tuple(commands),
            include_terminator=True,
        )
        with s.flow_lock:
            s.gameplay_inventory = mutation.inventory
            s.gameplay_next_item_id = mutation.next_item_id
            s.gameplay_stickerbook_entries = owned
            s.gameplay_persistent_status_effects = (
                collector_transition.effects
            )
            s.gameplay_next_status_effect_instance_id = (
                collector_transition.next_instance_id
            )
        s.send_reliable_ordered_split(
            packet,
            total_bit_length=packet_bits,
            track=True,
            label_prefix=(
                'stickerbook-unlock-stickerbook-unlock'
            ),
        )
        if collector_transition.status_effect is not None:
            # A reached reward raises a variable that the active pet's or
            # Shadow Soul's effect reads (+3% health and so on). Combat stats
            # see it at once, but the authoritative health pool keeps its old
            # maximum until rebuilt, which login did and an unlock did not:
            # a collection gathered one item at a time only paid at relog.
            CharacterService._refresh_player_combat_vitals(
                s, inventory_changed=False,
            )
        if not progression_queue.defer(
            CharacterService._achievement_on_stickerbook_changed, self, s,
            label="sticker-book achievements",
            guard=progression_queue.same_character(s),
        ):
            CharacterService._achievement_on_stickerbook_changed(self, s)
        if not progression_queue.defer(
            CharacterService._grant_stickerbook_rewards, self, s,
            label="sticker-book rewards",
            guard=progression_queue.same_character(s),
        ):
            CharacterService._grant_stickerbook_rewards(self, s)
        if definition.kind == "mercenary":
            CharacterService._ensure_mercenary_quickbar_shortcut(
                s, definition.resource_id
            )
        CharacterService._persist_gameplay_session(
            self,
            s,
            reason=f"sticker-book unlocked: {definition.resource_id}",
            flush=True,
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] consumed item {request.item_id} and "
            f"unlocked {definition.kind} {definition.resource_id!r}"
        )

    @staticmethod
    def _send_stickerbook_commands(
            s: Session, commands: tuple[ServerCommand, ...], *,
            label: str) -> None:
        packet, packet_bits = encode_server_command_batch(
            commands, include_terminator=True
        )
        s.send_reliable_ordered_split(
            packet,
            total_bit_length=packet_bits,
            track=True,
            label_prefix=f'{label}-{label}',
        )

    def _handle_stickerbook_favorite(
            self, s: Session, payload: bytes) -> None:
        """Persist and refresh a sticker-book front-page assignment."""

        request = decode_set_stickerbook_favorite(payload)
        CharacterService._accept_gameplay_state_command(
            s, SET_STICKER_BOOK_FAVORITE_COMMAND
        )
        with s.flow_lock:
            owned = dict(s.gameplay_stickerbook_entries)
            entry = owned.get(request.resource_id)
            if entry is None:
                raise ValueError(
                    f"sticker-book item {request.resource_id!r} is not owned"
                )
            # The 2026-09-09 retail trace toggles the first uint32 from 2 to 3
            # for a favorite and back to 2 when removed.  The second uint32
            # stays zero (or retains an authored pet-tier value); it is not a
            # generated front-page slot.  Writing 1..64 into field_18 made
            # otherwise valid entries appear unavailable to the client.
            updated = replace(
                entry,
                field_14=3 if request.favorite else 2,
                field_18=0,
            )
            owned[request.resource_id] = updated
            favorite_slots = list(
                getattr(s, "gameplay_stickerbook_favorite_slots", ())
            )
            favorite_slots = (favorite_slots + [None] * STICKERBOOK_FAVORITE_SLOTS)[
                :STICKERBOOK_FAVORITE_SLOTS
            ]
            if request.favorite:
                if request.resource_id not in favorite_slots:
                    try:
                        favorite_slots[favorite_slots.index(None)] = request.resource_id
                    except ValueError as exc:
                        raise ValueError(
                            "sticker-book favorite slots are full"
                        ) from exc
            else:
                favorite_slots = [
                    None if resource_id == request.resource_id else resource_id
                    for resource_id in favorite_slots
                ]
            s.gameplay_stickerbook_entries = owned
            s.gameplay_stickerbook_favorite_slots = tuple(favorite_slots)
            s.gameplay_client_command_state[
                SET_STICKER_BOOK_FAVORITE_COMMAND
            ] = request
        # A full StickerbookInfo rebuild compacts the visible favorites unless
        # each remaining favorite carries its actual one-based cell position.
        positioned_owned = dict(owned)
        for position, resource_id in enumerate(favorite_slots):
            if resource_id in positioned_owned:
                positioned_owned[resource_id] = replace(
                    positioned_owned[resource_id],
                    field_18=position + 1,
                )
        CharacterService._send_stickerbook_commands(
            s,
            (
                ServerCommand(
                    STICKERBOOK_INFO_COMMAND,
                    StickerbookInfo(
                        2,
                        stickerbook_info_entries(
                            positioned_owned, tuple(favorite_slots)
                        ),
                    ),
                    LOCAL_PLAYER_ACTOR_ID,
                ),
            ),
            label="stickerbook-favorite-refresh",
        )
        CharacterService._persist_gameplay_session(
            self,
            s,
            reason=(
                f"sticker favorite {'added' if request.favorite else 'removed'}: "
                f"{request.resource_id}"
            ),
            flush=True,
        )

    def _handle_stickerbook_favorite_position(
            self, s: Session, payload: bytes) -> None:
        """Move a favorite to a front-page slot and persist the layout."""

        request = decode_set_stickerbook_favorite_position(payload)
        CharacterService._accept_gameplay_state_command(
            s, SET_STICKER_BOOK_FAVORITE_POS_COMMAND
        )
        # The client numbers the 30 visible cells from 1 through 30.
        if not 1 <= request.position <= STICKERBOOK_FAVORITE_SLOTS:
            raise ValueError(
                f"sticker-book favorite position {request.position} is out of range"
            )
        target_position = request.position - 1
        with s.flow_lock:
            owned = dict(s.gameplay_stickerbook_entries)
            entry = owned.get(request.resource_id)
            if entry is None or int(entry.field_14) < 3:
                raise ValueError(
                    f"sticker-book item {request.resource_id!r} is not a favorite"
                )
            favorite_slots = list(
                getattr(s, "gameplay_stickerbook_favorite_slots", ())
            )
            favorite_slots = (favorite_slots + [None] * STICKERBOOK_FAVORITE_SLOTS)[
                :STICKERBOOK_FAVORITE_SLOTS
            ]
            try:
                old_position = favorite_slots.index(request.resource_id)
            except ValueError:
                old_position = next(
                    (
                        index for index, value in enumerate(favorite_slots)
                        if value is None
                    ),
                    None,
                )
                if old_position is None:
                    raise ValueError(
                        "favorite slot state has no room for the owned favorite"
                    )
            displaced = favorite_slots[target_position]
            if old_position != target_position:
                favorite_slots[target_position] = request.resource_id
                favorite_slots[old_position] = displaced
            s.gameplay_stickerbook_favorite_slots = tuple(favorite_slots)
            s.gameplay_client_command_state[
                SET_STICKER_BOOK_FAVORITE_POS_COMMAND
            ] = request
        # StickerbookItemInfo updates the item model but does not redraw the
        # open favorites grid. Rebuild that grid with each favorite's current
        # one-based cell position embedded in the snapshot; the list is still
        # sent in slot order so gaps are not compacted.
        positioned_owned = dict(owned)
        for position, resource_id in enumerate(favorite_slots):
            if resource_id in positioned_owned:
                positioned_owned[resource_id] = replace(
                    positioned_owned[resource_id],
                    field_18=position + 1,
                )
        CharacterService._send_stickerbook_commands(
            s,
            (
                ServerCommand(
                    STICKERBOOK_INFO_COMMAND,
                    StickerbookInfo(
                        2,
                        stickerbook_info_entries(
                            positioned_owned, tuple(favorite_slots)
                        ),
                    ),
                    LOCAL_PLAYER_ACTOR_ID,
                ),
            ),
            label="stickerbook-favorite-position-refresh",
        )
        CharacterService._persist_gameplay_session(
            self,
            s,
            reason=(
                f"sticker favorite moved: {request.resource_id} "
                f"to slot {request.position}"
            ),
            flush=True,
        )

    def _handle_upgrade_stickerbook_item(
            self, s: Session, payload: bytes) -> None:
        """Buy the next database-authored pet rarity tier."""

        request = decode_upgrade_stickerbook_item(payload)
        CharacterService._accept_gameplay_state_command(
            s, UPGRADE_STICKER_BOOK_ITEM_COMMAND
        )
        upgrade = load_sticker_upgrade(
            self.static_database_path, request.resource_id
        )
        if upgrade is None:
            raise ValueError(
                f"sticker-book item {request.resource_id!r} has no next tier"
            )
        target_definition = load_sticker_definition(
            self.static_database_path, upgrade.target_resource_id
        )
        if target_definition is None or target_definition.kind != "pet":
            raise ValueError(
                f"sticker tier {upgrade.target_resource_id!r} is not a pet"
            )
        higher_tiers = load_sticker_higher_tiers(
            self.static_database_path, request.resource_id
        )
        currency_id = "currency_stickerbook_upgrade"
        consumed_mutation = None
        target_resource_id = upgrade.target_resource_id
        upgraded_definition = target_definition
        charged_cost = 0
        with s.flow_lock:
            owned = dict(s.gameplay_stickerbook_entries)
            source_entry = owned.get(request.resource_id)
            if source_entry is None:
                raise ValueError(
                    f"sticker-book item {request.resource_id!r} is not owned"
                )
            inventory = s.gameplay_inventory
            inventory_match = None
            if inventory is not None and higher_tiers:
                tier_rank = {
                    rid: rank for rank, rid in enumerate(higher_tiers)
                }
                best_rank = -1
                for item in inventory.items:
                    item_def = load_sticker_definition(
                        self.static_database_path, item.template_id
                    )
                    if item_def is None or item_def.kind != "pet":
                        continue
                    rank = tier_rank.get(item_def.resource_id, -1)
                    if (
                        rank > best_rank
                        and item_def.resource_id not in owned
                    ):
                        best_rank = rank
                        inventory_match = (item, item_def)
            if inventory_match is not None:
                matched_item, matched_def = inventory_match
                consumed_mutation = consume_sticker_inventory_item(
                    inventory,
                    matched_item.item_id,
                    next_item_id=int(s.gameplay_next_item_id),
                )
                target_resource_id = matched_def.resource_id
                upgraded_definition = matched_def
            else:
                if upgrade.target_resource_id in owned:
                    raise ValueError(
                        f"sticker tier {upgrade.target_resource_id!r} is owned"
                    )
                wallet = dict(s.gameplay_game_currencies)
                balance = int(wallet.get(currency_id, 0))
                if balance < int(upgrade.cost):
                    print(
                        f"[{GAMEPLAY_SERVICE_NAME}] refused pet upgrade "
                        f"{request.resource_id!r} -> "
                        f"{upgrade.target_resource_id!r}: need "
                        f"{upgrade.cost} altered crescerite, have {balance}"
                    )
                    return
                charged_cost = int(upgrade.cost)
                wallet[currency_id] = balance - charged_cost
                s.gameplay_game_currencies = wallet
            upgraded_entry = replace(
                source_entry,
                resource_id=target_resource_id,
            )
            owned.pop(request.resource_id)
            owned[target_resource_id] = upgraded_entry
            was_active_pet = (
                str(s.gameplay_active_pet or "") == request.resource_id
            )
            s.gameplay_stickerbook_entries = owned
            if consumed_mutation is not None:
                s.gameplay_inventory = consumed_mutation.inventory
                s.gameplay_next_item_id = consumed_mutation.next_item_id
            s.gameplay_client_command_state[
                UPGRADE_STICKER_BOOK_ITEM_COMMAND
            ] = request
        if consumed_mutation is not None:
            upgrade_commands = (
                ServerCommand(
                    INVENTORY_INFO_COMMAND,
                    consumed_mutation.delta,
                    LOCAL_PLAYER_ACTOR_ID,
                ),
                ServerCommand(
                    INVENTORY_INFO_COMMAND,
                    consumed_mutation.final,
                    LOCAL_PLAYER_ACTOR_ID,
                ),
                ServerCommand(
                    STICKERBOOK_ITEM_INFO_COMMAND,
                    StickerbookItemInfo(
                        3,
                        upgraded_entry,
                        related_resource_id=request.resource_id,
                    ),
                    LOCAL_PLAYER_ACTOR_ID,
                ),
            )
        else:
            upgrade_commands = (
                ServerCommand(
                    GAME_CURRENCY_CHANGED_COMMAND,
                    GameCurrencyChanged(
                        currency_id, wallet[currency_id]
                    ),
                    LOCAL_PLAYER_ACTOR_ID,
                ),
                ServerCommand(
                    STICKERBOOK_ITEM_INFO_COMMAND,
                    StickerbookItemInfo(
                        3,
                        upgraded_entry,
                        related_resource_id=request.resource_id,
                    ),
                    LOCAL_PLAYER_ACTOR_ID,
                ),
            )
        CharacterService._send_stickerbook_commands(
            s,
            upgrade_commands,
            label="stickerbook-upgrade",
        )
        if was_active_pet:
            CharacterService._toggle_switchable_sticker(
                self, s, upgraded_definition
            )
        else:
            CharacterService._persist_gameplay_session(
                self,
                s,
                reason=(
                    f"sticker upgraded: {request.resource_id} -> "
                    f"{target_resource_id}"
                ),
                flush=True,
            )

    def _toggle_switchable_sticker(
            self, s: Session, definition, *, source_item=None) -> None:
        """Toggle a cosmetic, replacing only its own equipment/effect group."""

        if definition.kind not in {"costume", "pet", "decoration", "wings"}:
            raise ValueError(
                f"unsupported switchable sticker kind {definition.kind!r}"
            )
        if definition.kind == "pet" and pvp_arena_rules.arena_active(s):
            # Pets never act in a PvP arena; the arena entry retired the one
            # that was out and kept the selection for the hub.
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] refused pet "
                f"{definition.resource_id!r} in a PvP arena"
            )
            return
        resource_attribute = (
            "gameplay_active_costume"
            if definition.kind == "costume"
            else "gameplay_active_pet"
        )
        instance_attribute = (
            "gameplay_active_costume_effect_instance_id"
            if definition.kind == "costume"
            else "gameplay_active_pet_effect_instance_id"
        )
        decoration_group = (
            definition.exclusive_group.casefold() or definition.resource_id
            if definition.kind in {"decoration", "wings"} else None
        )
        costume_effect_ids = (
            costume_status_effect_wire_ids(self.static_database_path)
            if definition.kind == "costume" else frozenset()
        )
        if decoration_group == "vanitygroundmarker" and s.gameplay_mount_ride is not None:
            transitions = []
            with s.flow_lock:
                current_resource, current_instance_id = (
                    s.gameplay_active_decorations.get(decoration_group, ("", None))
                )
                current_effect = (
                    s.gameplay_persistent_status_effects.get(
                        int(current_instance_id)
                    )
                    if current_instance_id is not None else None
                )
                if current_resource == definition.resource_id:
                    s.gameplay_active_decorations.pop(decoration_group, None)
                else:
                    s.gameplay_active_decorations[decoration_group] = (
                        definition.resource_id, None,
                    )
                if current_effect is not None:
                    removed = s.gameplay_persistent_status_effects.pop(
                        int(current_instance_id), None
                    )
                    s.gameplay_timed_status_effect_expiries.pop(
                        int(current_instance_id), None
                    )
                    if removed is not None:
                        transitions.append(StatusEffect(
                            clear_existing=False,
                            entries=(
                                replace(
                                    removed,
                                    end_tick=0,
                                    tick_interval=removed.tick_interval,
                                    stack_index=0,
                                    total_duration=removed.total_duration,
                                    update_timing=False,
                                    stacked=False,
                                    permanent=bool(removed.permanent),
                                    has_details=False,
                                    values=(),
                                    field_38=False,
                                    field_3c=0xFF,
                                    shape_values=(),
                                ),
                            ),
                        ))
            if transitions:
                packet = encode_monster_spawn_batch(
                    MonsterSpawnBatch(
                        tuple(
                            StatusEffectServerCommand(
                                transition,
                                LOCAL_PLAYER_ACTOR_ID,
                            )
                            for transition in transitions
                        )
                    )
                )
                s.send_reliable_ordered(
                    packet,
                    track=True,
                    label=f"{definition.kind}-mounted-toggle",
                )
                if s.gameplay_presence_callback is not None:
                    s.gameplay_presence_callback(
                        s, ("status_effects", tuple(transitions))
                    )
            CharacterService._persist_gameplay_session(
                self, s, reason=f"{definition.kind} toggle"
            )
            return
        transitions = []
        with s.flow_lock:
            if decoration_group is not None:
                current_resource, current_instance_id = (
                    s.gameplay_active_decorations.get(decoration_group, ("", None))
                )
            else:
                current_resource = str(getattr(s, resource_attribute) or "")
                current_instance_id = getattr(s, instance_attribute)
            current_effect = (
                s.gameplay_persistent_status_effects.get(
                    int(current_instance_id)
                )
                if current_instance_id is not None
                else None
            )
            cleanup_effects = (
                tuple(
                    effect
                    for effect in s.gameplay_persistent_status_effects.values()
                    if int(effect.effect_id) in costume_effect_ids
                )
                if definition.kind == "costume"
                else ((current_effect,) if current_effect is not None else ())
            )
            new_instance_id = None

            # Add the replacement first. Retail does the same for exclusive
            # effects so the actor never briefly falls back to its base skin.
            if current_resource != definition.resource_id:
                expires_at = None
                lifetime = max(
                    0.0,
                    float(getattr(definition, "item_lifetime_seconds", 0.0)),
                )
                if lifetime > 0.0 and source_item is not None:
                    try:
                        created = datetime(
                            *(int(value) for value in source_item.created_at),
                            tzinfo=timezone.utc,
                        )
                        expires_at = created.timestamp() + lifetime
                    except (OverflowError, TypeError, ValueError):
                        expires_at = None
                remaining_ticks = None
                if expires_at is not None:
                    remaining_seconds = expires_at - time.time()
                    if remaining_seconds <= 0.0:
                        print(
                            f"[{GAMEPLAY_SERVICE_NAME}] ignored expired "
                            f"costume {definition.resource_id!r}"
                        )
                        return
                    remaining_ticks = max(
                        1,
                        int(math.ceil(
                            remaining_seconds * SERVER_TICKS_PER_SECOND
                        )),
                    )
                last_move = s.gameplay_last_move
                start_tick = (
                    (last_move.start_tick + 1) & 0xFFFFFFFF
                    if last_move is not None
                    else (server_time() // 40) & 0xFFFFFFFF
                )
                new_instance_id = (
                    s.gameplay_next_status_effect_instance_id
                )
                s.gameplay_next_status_effect_instance_id += 1
                new_effect = sticker_status_entry(
                    definition,
                    instance_id=new_instance_id,
                    start_tick=start_tick,
                    actor_id=LOCAL_PLAYER_ACTOR_ID,
                    active=True,
                )
                if remaining_ticks is not None:
                    new_effect = replace(
                        new_effect,
                        end_tick=(
                            int(start_tick) + remaining_ticks
                        ) & 0xFFFFFFFF,
                        tick_interval=SERVER_TICKS_PER_SECOND,
                        total_duration=remaining_ticks,
                        permanent=False,
                    )
                s.gameplay_persistent_status_effects[
                    new_instance_id
                ] = new_effect
                if expires_at is not None:
                    s.gameplay_timed_status_effect_expiries[
                        new_instance_id
                    ] = expires_at
                if decoration_group is not None:
                    s.gameplay_active_decorations[decoration_group] = (
                        definition.resource_id, new_instance_id,
                    )
                else:
                    setattr(s, resource_attribute, definition.resource_id)
                    setattr(s, instance_attribute, new_instance_id)
                transitions.append(
                    StatusEffect(
                        clear_existing=False,
                        entries=(new_effect,),
                    )
                )
            else:
                if decoration_group is not None:
                    s.gameplay_active_decorations.pop(decoration_group, None)
                else:
                    setattr(s, resource_attribute, "")
                    setattr(s, instance_attribute, None)

            for old_effect in cleanup_effects:
                if (
                    new_instance_id is not None
                    and int(old_effect.instance_id) == int(new_instance_id)
                ):
                    continue
                removed_effect = s.gameplay_persistent_status_effects.pop(
                    int(old_effect.instance_id), None
                )
                s.gameplay_timed_status_effect_expiries.pop(
                    int(old_effect.instance_id), None
                )
                if removed_effect is None:
                    continue
                transitions.append(
                    StatusEffect(
                        clear_existing=False,
                        entries=(
                            replace(
                                removed_effect,
                                end_tick=0,
                                tick_interval=removed_effect.tick_interval,
                                stack_index=0,
                                total_duration=removed_effect.total_duration,
                                update_timing=False,
                                stacked=False,
                                permanent=bool(removed_effect.permanent),
                                has_details=False,
                                values=(),
                                field_38=False,
                                field_3c=0xFF,
                                shape_values=(),
                            ),
                        ),
                    )
                )

        if current_resource != definition.resource_id:
            CharacterService._achievement_feed(
                self, s, "use", (definition.resource_id, *definition.source_item_ids),
            )
        if transitions:
            packet = encode_monster_spawn_batch(
                MonsterSpawnBatch(
                    tuple(
                        StatusEffectServerCommand(
                            transition,
                            LOCAL_PLAYER_ACTOR_ID,
                        )
                        for transition in transitions
                    )
                )
            )
            s.send_reliable_ordered(
                packet,
                track=True,
                label=f"{definition.kind}-toggle",
            )
            if s.gameplay_presence_callback is not None:
                s.gameplay_presence_callback(
                    s, ("status_effects", tuple(transitions))
                )
            # A pet carries its own bonuses and the Collector's Bag ones
            # (MaxHealthPoints:$pet_hitpoint_01). Rebuild the health pool
            # as a Shadow Soul summon does, or it keeps the old maximum.
            CharacterService._refresh_player_combat_vitals(
                s, inventory_changed=False,
            )
        CharacterService._refresh_admin_speed(s, static_database_path=self.static_database_path)
        CharacterService._persist_gameplay_session(
            self,
            s,
            reason=f"{definition.kind} toggled",
            flush=True,
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] "
            f"{'activated' if current_resource != definition.resource_id else 'removed'} "
            f"{definition.kind} {definition.resource_id!r}"
        )

    @staticmethod
    def _restore_active_pet(server, s: Session) -> None:
        """Bring back the pet a PvP arena entry switched off.

        The arena retires the pet's status entry so it neither shows nor
        contributes; the saved selection stays in ``gameplay_active_pet``.
        This runs on the following non-arena map load.
        """

        with s.flow_lock:
            resource_id = str(getattr(s, "gameplay_active_pet", "") or "")
            if (
                not resource_id
                or not bool(getattr(s, "gameplay_pet_restore_pending", False))
                or getattr(s, "gameplay_active_pet_effect_instance_id", None)
                is not None
                or s.gameplay_combat_state is None
                or pvp_arena_rules.arena_active(s)
            ):
                return
            s.gameplay_pet_restore_pending = False
        definition = load_cosmetic_definition(
            server.static_database_path, resource_id
        )
        if definition is None or definition.kind != "pet":
            return
        with s.flow_lock:
            last_move = s.gameplay_last_move
            start_tick = (
                (last_move.start_tick + 1) & 0xFFFFFFFF
                if last_move is not None
                else (server_time() // 40) & 0xFFFFFFFF
            )
            instance_id = s.gameplay_next_status_effect_instance_id
            s.gameplay_next_status_effect_instance_id += 1
            entry = sticker_status_entry(
                definition,
                instance_id=instance_id,
                start_tick=start_tick,
                actor_id=LOCAL_PLAYER_ACTOR_ID,
                active=True,
            )
            s.gameplay_persistent_status_effects[instance_id] = entry
            s.gameplay_active_pet_effect_instance_id = instance_id
        value = StatusEffect(False, (entry,))
        s.send_reliable_ordered(
            encode_status_effect_batch(
                value, actor_id=LOCAL_PLAYER_ACTOR_ID,
            ),
            track=True,
            label="pet-restore",
        )
        if s.gameplay_presence_callback is not None:
            s.gameplay_presence_callback(s, ("status_effects", (value,)))
        CharacterService._refresh_player_combat_vitals(
            s, inventory_changed=False,
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] restored pet {resource_id!r} after "
            f"leaving the arena"
        )

    def _mount_duration_scale(self, s: Session) -> float:
        """The Mount group's duration factor from gear and talents."""

        character = s.gameplay_character
        if character is None:
            return 1.0
        return calculate_player_combat_stats(
            self.static_database_path,
            cache_owner=s,
            class_name=CLASS_NAMES.get(int(character.class_id), "mage"),
            level=max(1, int(character.level)),
            inventory=s.gameplay_inventory,
            modifier_sources=CharacterService._active_skill_modifier_sources(s),
        ).mount_duration_scale

    def _toggle_mount_definition(
            self, s: Session, definition, *, source: str) -> None:
        """Run the shared timed cast/ride flow for any authored mount source."""
        if not pvp_arena_rules.mount_allowed(s):
            # Mounts are only ridden outside arenas and on the 5v5 arenas.
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] refused mount "
                f"{definition.stickerbook_resource_id!r} in a PvP arena "
                f"({source})"
            )
            return
        with s.flow_lock:
            # A mount the player raises again supersedes the arena restore.
            s.gameplay_mount_restore_pending = ""
        # Mounting must not interrupt an in-progress urban-area teleport.
        # Reusing the active mount is the normal unmount operation.
        with s.flow_lock:
            active_ride = s.gameplay_mount_ride
        if (
            active_ride is not None
            and active_ride.definition.stickerbook_resource_id
            == definition.stickerbook_resource_id
        ):
            CharacterService._remove_mount_ride(
                s,
                reason=f"{source} toggle",
            )
            return

        # A new request replaces any pending cast or different active mount.
        CharacterService._cancel_mount_cast(s, 'replaced by a new request')
        CharacterService._remove_mount_ride(
            s,
            reason="replaced by a new mount",
            label="mount-ride-replaced",
            persist=False,
        )
        definition = with_duration_scale(
            definition, CharacterService._mount_duration_scale(self, s)
        )

        with s.flow_lock:
            last_move = s.gameplay_last_move
            start_tick = (
                (last_move.start_tick + 1) & 0xFFFFFFFF
                if last_move is not None
                else (server_time() // 40) & 0xFFFFFFFF
            )
            instance_id = s.gameplay_next_status_effect_instance_id
            s.gameplay_next_status_effect_instance_id += 1
            cast = begin_mount_cast(
                definition,
                instance_id=instance_id,
                start_tick=start_tick,
            )
            s.gameplay_mount_generation += 1
            generation = s.gameplay_mount_generation
            s.gameplay_mount_cast = cast
            cast_delay = max(0.0, definition.cast_duration_seconds)
            timer = threading.Timer(
                cast_delay,
                CharacterService._complete_mount_cast,
                args=(self, s, generation),
            )
            timer.daemon = True
            s.gameplay_mount_cast_timer = timer

        CharacterService._send_mount_effect(
            s,
            cast,
            active=True,
            label='mount-cast-add',
        )
        timer.start()
        # O takes the mount the moment it is used, not when the summon ends.
        CharacterService._select_mount_quickbar_shortcut(
            s, definition.stickerbook_resource_id
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] started typed mount cast for "
            f"{definition.stickerbook_resource_id} from {source}; "
            f"ride effect follows in {cast_delay:.1f}s"
        )
        CharacterService._persist_gameplay_session(
            self, s, reason='mount cast started'
        )

    def _handle_use_stickerbook_item(
            self, s: Session, payload: bytes) -> None:
        request = decode_simple_gameplay_command(payload)
        with s.flow_lock:
            s.gameplay_client_command_state[0x0135] = request
        CharacterService._accept_gameplay_state_command(s, 0x0135)

        database_definition = load_sticker_definition(
            self.static_database_path, request.value
        )
        with s.flow_lock:
            owned_entry = s.gameplay_stickerbook_entries.get(request.value)
            if owned_entry is None and database_definition is not None:
                owned_entry = next((
                    s.gameplay_stickerbook_entries[alias]
                    for alias in database_definition.aliases
                    if alias in s.gameplay_stickerbook_entries
                ), None)
        if owned_entry is None:
            raise ValueError(
                f"sticker-book item {request.value!r} is not owned"
            )
        if database_definition is not None and database_definition.kind == "emote":
            effect = load_consumable_definition(
                self.static_database_path, database_definition.resource_id
            )
            if effect is None:
                raise ValueError(f"emote {request.value!r} has no status effect")
            CharacterService._cancel_home_teleport(s, "emote")
            CharacterService._cancel_mount_cast(s, "emote")
            CharacterService._remove_mount_ride(s, reason="emote")
            # Reusable emotes play their authored finite status animation.
            # Keep them map-local and restart a full playback on every use.
            CharacterService._apply_instant_consumable_effect(
                s, replace(effect, persistent=False, reset_run_time=True,
                           max_stack_size=1),
                database_path=self.static_database_path,
            )
            return
        if (
            database_definition is not None
            and database_definition.kind in {
                "costume", "pet", "decoration", "wings",
            }
        ):
            CharacterService._toggle_switchable_sticker(
                self, s, database_definition
            )
            return
        if (
            database_definition is not None
            and database_definition.kind == "mercenary"
        ):
            CharacterService._activate_mercenary(
                self, s, database_definition, source="sticker book"
            )
            return

        # The database's own definition first: its effect ids are its rows'
        # (gameplay/local_mount_state.py find_mount).
        definition = (
            database_definition.mount
            if database_definition is not None
            and database_definition.mount is not None
            else find_mount(request.value, self.static_database_path)
        )
        if definition is None:
            raise ValueError(
                f"owned sticker-book item {request.value!r} has no "
                "supported mount/costume/pet/emote definition"
            )
        CharacterService._toggle_mount_definition(
            self,
            s,
            definition,
            source="sticker book",
        )

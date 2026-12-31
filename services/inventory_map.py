"""Inventory actions, NPC/prop interaction, and map transitions."""

from __future__ import annotations

import copy
import random
from dataclasses import replace

from dso_server.runtime.context import *
from dso_server.runtime.transport import Session
from dso_server.gameplay import pvp_arena_rules


class ArenaLoadoutLocked(ValueError):
    """Raised when a PvP arena refuses an equipment change."""


class InventoryMapService:
    """Inventory actions, NPC/prop interaction, and map transitions."""

    def _activate_season_pass_item(
            self, s: Session, item_id: int, template_id: str) -> bool:
        from dso_server.gameplay.season_pass import (
            SEASON_PASS_NO_SEASON_MESSAGE,
            SEASON_PASS_TICKETS,
            season_pass_state_for_season,
            season_pass_ticket_types,
        )
        if str(template_id).casefold() not in SEASON_PASS_TICKETS:
            return False
        # A ticket opens "the current season pass". Between seasons the client
        # has no Season Pass to show it on, so the ticket waits for the next.
        season = CharacterService._season_pass_season(self)
        if season is None:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] kept Season Pass ticket "
                f"{template_id!r}: no season is running"
            )
            callback = getattr(self, "system_chat_callback", None)
            if callback is not None and s.gameplay_character is not None:
                callback(
                    s.gameplay_character.character_id,
                    SEASON_PASS_NO_SEASON_MESSAGE,
                )
            return True

        from dso_server.protocol.inventory_economy_protocol import InventoryMutationBuilder
        from dso_server.protocol.player_init_protocol import (
            INVENTORY_INFO_COMMAND,
            SEASON_PASS_REWARDS_INFO_RESULT_COMMAND,
            SeasonPassRewardsInfoResult,
            ServerCommand,
            encode_server_command_batch,
        )

        with s.flow_lock:
            inventory = s.gameplay_inventory
            if inventory is None or s.gameplay_character is None:
                raise ValueError("player inventory is not initialized")
            item = next((entry for entry in inventory.items
                         if int(entry.item_id) == int(item_id)), None)
            if item is None or str(item.template_id).casefold() != str(template_id).casefold():
                raise ValueError("Season Pass ticket is no longer in inventory")
            state = season_pass_state_for_season(
                getattr(s, "gameplay_season_pass", None) or {}, season,
            )
            current_types = set(state["pass_types"])
            unlocks = season_pass_ticket_types(template_id, current_types)
            if not unlocks:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] kept Season Pass ticket "
                    f"{template_id!r}: not usable with pass types "
                    f"{tuple(sorted(current_types))}"
                )
                return True

            builder = InventoryMutationBuilder(
                inventory, s.gameplay_next_item_id,
            )
            builder.consume(int(item_id), 1)
            mutation = builder.finish()
            state["pass_types"] = tuple(sorted(current_types | set(unlocks)))
            result = SeasonPassRewardsInfoResult(
                int(state["level"]), int(state["experience"]),
                tuple(state["pass_types"]), tuple(state["claimed_awards"]),
            )
            packet, packet_bits = encode_server_command_batch((
                ServerCommand(
                    INVENTORY_INFO_COMMAND, mutation.delta,
                    LOCAL_PLAYER_ACTOR_ID,
                ),
                ServerCommand(
                    SEASON_PASS_REWARDS_INFO_RESULT_COMMAND, result, 0,
                ),
                ServerCommand(
                    INVENTORY_INFO_COMMAND, mutation.final,
                    LOCAL_PLAYER_ACTOR_ID,
                ),
            ), include_terminator=True)
            s.gameplay_inventory = mutation.inventory
            s.gameplay_next_item_id = mutation.next_item_id
            s.gameplay_season_pass = state

        s.send_reliable_ordered_split(
            packet,
            total_bit_length=packet_bits,
            track=True,
            label_prefix="season-pass-ticket-activated",
        )
        CharacterService._request_account_save(
            s, "Season Pass ticket activated", flush=True,
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] activated Season Pass ticket "
            f"{template_id!r}; pass types={state['pass_types']}"
        )
        return True

    def _activate_season_pass_experience_item(
            self, s: Session, item_id: int, template_id: str) -> bool:
        from dso_server.gameplay.season_pass import (
            SEASON_PASS_EXPERIENCE_ITEM,
            SEASON_PASS_EXPERIENCE_PER_ITEM,
            SEASON_PASS_NO_SEASON_EXPERIENCE_MESSAGE,
            season_pass_state_for_season,
        )
        if str(template_id).casefold() != SEASON_PASS_EXPERIENCE_ITEM:
            return False
        # "Upon use, you will receive Season Pass Experience *100." Without a
        # running season there is nowhere to put it, so the item waits.
        season = CharacterService._season_pass_season(self)
        if season is None:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] kept Season Pass Experience "
                f"{template_id!r}: no season is running"
            )
            callback = getattr(self, "system_chat_callback", None)
            if callback is not None and s.gameplay_character is not None:
                callback(
                    s.gameplay_character.character_id,
                    SEASON_PASS_NO_SEASON_EXPERIENCE_MESSAGE,
                )
            return True

        from dso_server.protocol.inventory_economy_protocol import InventoryMutationBuilder
        from dso_server.protocol.player_init_protocol import (
            INVENTORY_INFO_COMMAND,
            SEASON_PASS_REWARDS_INFO_RESULT_COMMAND,
            SeasonPassRewardsInfoResult,
            ServerCommand,
            encode_server_command_batch,
        )

        with s.flow_lock:
            inventory = s.gameplay_inventory
            if inventory is None or s.gameplay_character is None:
                raise ValueError("player inventory is not initialized")
            item = next((entry for entry in inventory.items
                         if int(entry.item_id) == int(item_id)), None)
            if item is None or str(item.template_id).casefold() != str(template_id).casefold():
                raise ValueError("Season Pass Experience is no longer in inventory")
            catalog = CharacterService._season_pass_catalog(self)
            state = season_pass_state_for_season(
                getattr(s, "gameplay_season_pass", None) or {}, season,
            )
            maximum_experience = int(catalog.level_thresholds[-1][1])
            experience = min(
                maximum_experience,
                int(state["experience"]) + SEASON_PASS_EXPERIENCE_PER_ITEM,
            )
            if experience == int(state["experience"]):
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] kept Season Pass Experience "
                    f"{template_id!r}: already at the final level"
                )
                return True

            builder = InventoryMutationBuilder(
                inventory, s.gameplay_next_item_id,
            )
            builder.consume(int(item_id), 1)
            mutation = builder.finish()
            state["experience"] = experience
            state["level"] = catalog.level_for_experience(experience)
            result = SeasonPassRewardsInfoResult(
                int(state["level"]), experience,
                tuple(state["pass_types"]), tuple(state["claimed_awards"]),
            )
            packet, packet_bits = encode_server_command_batch((
                ServerCommand(
                    INVENTORY_INFO_COMMAND, mutation.delta,
                    LOCAL_PLAYER_ACTOR_ID,
                ),
                ServerCommand(
                    SEASON_PASS_REWARDS_INFO_RESULT_COMMAND, result, 0,
                ),
                ServerCommand(
                    INVENTORY_INFO_COMMAND, mutation.final,
                    LOCAL_PLAYER_ACTOR_ID,
                ),
            ), include_terminator=True)
            s.gameplay_inventory = mutation.inventory
            s.gameplay_next_item_id = mutation.next_item_id
            s.gameplay_season_pass = state

        s.send_reliable_ordered_split(
            packet,
            total_bit_length=packet_bits,
            track=True,
            label_prefix="season-pass-experience-used",
        )
        CharacterService._request_account_save(
            s, "Season Pass Experience used", flush=True,
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] used Season Pass Experience "
            f"{template_id!r}; level={state['level']} xp={experience}"
        )
        return True

    def _handle_inventory_sort(
            self, s: Session, action, inventory) -> None:
        """Sort the active inventory page reported by operation 0x19.

        The client sends the active page's first storage slot in ``field_0c``
        and its slot count in ``field_10`` (28 for a normal inventory page).
        Item ID is zero and the argument count is zero because this is a
        container operation, not an item operation.
        """

        try:
            if inventory is None:
                raise ValueError("player inventory is not initialized")
            if int(action.item_id) != 0 or action.argument_count != 0:
                raise ValueError(
                    "sort request must target the inventory with no item "
                    "arguments"
                )
            page_start = int(action.field_0c)
            page_size = int(action.field_10)
            if page_size <= 0 or page_size > 224:
                raise ValueError(
                    f"invalid inventory sort page size {page_size}"
                )
            if page_start < 0:
                raise ValueError(
                    f"invalid inventory sort page start {page_start}"
                )
            if page_start < 0 or page_start + page_size > int(
                inventory.storage_size
            ):
                raise ValueError(
                    f"inventory sort page [{page_start}, "
                    f"{page_start + page_size}) is outside capacity "
                    f"{inventory.storage_size}"
                )

            page_end = page_start + page_size
            page_items = [
                (int(item_id), int(slot))
                for item_id, slot in inventory.storage_slots.items()
                if page_start <= int(slot) < page_end
            ]
            item_by_id = {
                int(item.item_id): item for item in inventory.items
            }
            if any(item_id not in item_by_id for item_id, _ in page_items):
                raise ValueError(
                    "inventory page contains an allocation without an item"
                )

            sorted_item_ids = sorted(
                (item_id for item_id, _ in page_items),
                key=lambda item_id: (
                    str(item_by_id[item_id].template_id).casefold(),
                    int(item_by_id[item_id].item_level),
                    int(item_by_id[item_id].dye_color_id),
                    item_id,
                ),
            )
            updated_inventory = clone_inventory_info(inventory)
            for item_id, _ in page_items:
                updated_inventory.storage_slots.pop(item_id, None)
            for offset, item_id in enumerate(sorted_item_ids):
                updated_inventory.storage_slots[item_id] = page_start + offset

            response_inventory = equipment_allocation_snapshot(
                updated_inventory
            )
            packet, packet_bits = encode_server_command_batch(
                (
                    ServerCommand(
                        INVENTORY_INFO_COMMAND,
                        response_inventory,
                        LOCAL_PLAYER_ACTOR_ID,
                    ),
                ),
                include_terminator=True,
            )
        except (AttributeError, TypeError, ValueError) as exc:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] rejected inventory sort: {exc}"
            )
            return

        with s.flow_lock:
            s.gameplay_inventory = updated_inventory
        CharacterService._send_world_loot_state_batch(
            s, packet, packet_bits, label="inventory-page-sorted"
        )
        CharacterService._request_account_save(
            s, "inventory page sorted", flush=True
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] sorted inventory page "
            f"[{page_start}, {page_end}) containing "
            f"{len(sorted_item_ids)} item(s)"
        )

    def _handle_inventory_split(
            self, s: Session, action, inventory, next_item_id: int) -> None:
        """Apply ``SplitStack`` operations 0x1e..0x21.

        The client splits its own stack optimistically but cannot invent the
        second stack's item id, so it needs the authoritative pair back before
        the new stack becomes usable.  Without this the split silently
        reverted on the next inventory snapshot.
        """

        storage_name = SPLIT_STACK_OPERATIONS[action.operation]
        try:
            if inventory is None:
                raise ValueError("player inventory is not initialized")
            arguments = tuple(action.arguments)
            if len(arguments) != 2:
                raise ValueError(
                    f"split operation 0x{action.operation:02x} needs a "
                    f"remaining amount and a slot, got {arguments}"
                )
            remaining_amount, storage_slot = (
                int(arguments[0]), int(arguments[1])
            )
            builder = InventoryMutationBuilder(inventory, next_item_id)
            source_amount = int(builder.item(action.item_id).amount)
            moved = builder.split_stack(
                action.item_id,
                remaining_amount,
                storage_name=storage_name,
                storage_slot=storage_slot,
            )
            mutation = builder.finish()
            packet, packet_bits = encode_server_command_batch(
                (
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
                ),
                include_terminator=True,
            )
        except ValueError as exc:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] rejected stack split for item "
                f"{action.item_id}: {exc}"
            )
            return
        with s.flow_lock:
            s.gameplay_inventory = mutation.inventory
            s.gameplay_next_item_id = mutation.next_item_id
        CharacterService._send_world_loot_state_batch(
            s, packet, packet_bits, label="inventory-stack-split"
        )
        CharacterService._request_account_save(
            s, "inventory stack split", flush=True
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] split {moved.template_id!r} x"
            f"{source_amount} into {remaining_amount} + {moved.amount}; "
            f"new stack {moved.item_id} at {storage_name}[{storage_slot}]"
        )

    def _handle_inventory_merge(
            self, s: Session, action, inventory, next_item_id: int) -> None:
        """Apply ``MergeStack`` operations 0x0d..0x10: the item joins the stack
        named by the one argument, as much as its MaxStackSize lets in.

        Ignored before, so a stack dropped on another never joined it and the
        client waited on an answer that never came.
        """

        try:
            if inventory is None:
                raise ValueError("player inventory is not initialized")
            arguments = tuple(action.arguments)
            if len(arguments) != 1 or not int(arguments[0]):
                raise ValueError(f"merge needs one target item id, got {arguments}")
            target_id = int(arguments[0])
            builder = InventoryMutationBuilder(inventory, next_item_id)
            template_id = builder.item(action.item_id).template_id
            definition = load_purchase_item_definition(
                self.static_database_path, template_id)
            moved = builder.merge_stacks(
                action.item_id, target_id, definition.max_stack_size)
            mutation = builder.finish()
            packet, packet_bits = encode_server_command_batch(
                (
                    ServerCommand(INVENTORY_INFO_COMMAND, mutation.delta, LOCAL_PLAYER_ACTOR_ID),
                    ServerCommand(INVENTORY_INFO_COMMAND, mutation.final, LOCAL_PLAYER_ACTOR_ID),
                ),
                include_terminator=True,
            )
        except ValueError as exc:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] rejected stack merge for item "
                f"{action.item_id}: {exc}"
            )
            return
        with s.flow_lock:
            s.gameplay_inventory = mutation.inventory
            s.gameplay_next_item_id = mutation.next_item_id
        CharacterService._send_world_loot_state_batch(
            s, packet, packet_bits, label="inventory-stack-merge"
        )
        CharacterService._request_account_save(
            s, "inventory stack merge", flush=True
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] merged {moved} of {template_id!r} "
            f"from item {action.item_id} onto item {target_id}"
        )

    def _handle_inventory_move(
            self, s: Session, action, inventory, next_item_id: int) -> None:
        """Apply ``MoveItem`` operations 0x07..0x0a (storage relocation).

        Slot allocation is authoritative state: the previous build ignored
        these, so every drag survived only until the next full InventoryInfo
        and items appeared to jump back on relog or map change.
        """

        storage_name = MOVE_ITEM_STORAGE_OPERATIONS[action.operation]
        try:
            if inventory is None:
                raise ValueError("player inventory is not initialized")
            arguments = tuple(action.arguments)
            if len(arguments) != 1:
                raise ValueError(
                    f"move operation 0x{action.operation:02x} needs exactly "
                    f"one destination slot, got {arguments}"
                )
            storage_slot = int(arguments[0])
            was_worn = int(action.item_id) in {
                int(item_id) for item_id in inventory.equipment_slots
            }
            builder = InventoryMutationBuilder(inventory, next_item_id)
            item = builder.move_item(
                action.item_id,
                storage_name=storage_name,
                storage_slot=storage_slot,
            )
            mutation = builder.finish()
            previous_inventory = inventory
            item_set_evaluation = None
            item_set_transition = None
            socket_effect_evaluation = None
            socket_effect_transition = None
            if was_worn:
                with s.flow_lock:
                    character = s.gameplay_character
                    item_set_effects = dict(s.gameplay_item_set_effects)
                    socket_effects = dict(s.gameplay_socket_effects)
                    next_status_effect_instance_id = int(
                        s.gameplay_next_status_effect_instance_id
                    )
                server_tick = int(time.perf_counter() * 25) & 0xFFFFFFFF
                if self.item_set_database is not None:
                    item_set_evaluation = (
                        self.item_set_database.evaluate_inventory(
                            mutation.inventory,
                            class_name=(
                                CLASS_NAMES[int(character.class_id)]
                                if character is not None else ""
                            ),
                        )
                    )
                    item_set_transition = (
                        self.item_set_database.reconcile_effects(
                            item_set_evaluation,
                            item_set_effects,
                            actor_id=LOCAL_PLAYER_ACTOR_ID,
                            next_instance_id=next_status_effect_instance_id,
                            server_tick=server_tick,
                        )
                    )
                if (
                    self.socket_effect_database is not None
                    and not pvp_arena_rules.arena_active(s)
                ):
                    socket_effect_evaluation = (
                        self.socket_effect_database.evaluate_inventory(
                            mutation.inventory
                        )
                    )
                    socket_effect_transition = (
                        self.socket_effect_database.reconcile_effects(
                            socket_effect_evaluation,
                            socket_effects,
                            actor_id=LOCAL_PLAYER_ACTOR_ID,
                            next_instance_id=(
                                item_set_transition.next_instance_id
                                if item_set_transition is not None
                                else next_status_effect_instance_id
                            ),
                            server_tick=server_tick,
                        )
                    )
            # The client already holds the item object; only the allocation
            # changed. Replaying the definition makes it rebuild the item.
            commands = [
                ServerCommand(
                    INVENTORY_INFO_COMMAND,
                    equipment_allocation_snapshot(mutation.inventory),
                    LOCAL_PLAYER_ACTOR_ID,
                )
            ]
            if (
                item_set_transition is not None
                and item_set_transition.status_effect is not None
            ):
                commands.append(ServerCommand(
                    STATUS_EFFECT_COMMAND,
                    item_set_transition.status_effect,
                    LOCAL_PLAYER_ACTOR_ID,
                ))
            if (
                socket_effect_transition is not None
                and socket_effect_transition.status_effect is not None
            ):
                commands.append(ServerCommand(
                    STATUS_EFFECT_COMMAND,
                    socket_effect_transition.status_effect,
                    LOCAL_PLAYER_ACTOR_ID,
                ))
            packet, packet_bits = encode_server_command_batch(
                tuple(commands),
                include_terminator=True,
            )
        except ValueError as exc:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] rejected inventory move for item "
                f"{action.item_id}: {exc}"
            )
            return
        with s.flow_lock:
            s.gameplay_inventory = mutation.inventory
            s.gameplay_next_item_id = mutation.next_item_id
            if item_set_transition is not None:
                s.gameplay_item_set_effects = item_set_transition.effects
                s.gameplay_item_set_evaluation = item_set_evaluation
                s.gameplay_next_status_effect_instance_id = (
                    item_set_transition.next_instance_id
                )
            if socket_effect_transition is not None:
                s.gameplay_socket_effects = socket_effect_transition.effects
                s.gameplay_socket_effect_evaluation = socket_effect_evaluation
                active_cadence_keys = {
                    ("periodic-aura", aura.key)
                    for aura in socket_effect_evaluation.periodic_auras
                }
                s.gameplay_socket_event_state = {
                    key: value
                    for key, value in s.gameplay_socket_event_state.items()
                    if (
                        not (
                            isinstance(key, tuple)
                            and key[:1] == ("periodic-aura",)
                        )
                        or key in active_cadence_keys
                    )
                }
                s.gameplay_next_status_effect_instance_id = (
                    socket_effect_transition.next_instance_id
                )
        CharacterService._send_world_loot_state_batch(
            s, packet, packet_bits, label="inventory-slot-moved"
        )
        if was_worn:
            # Taken off into a bag cell (the client's drop on a bag sends
            # 0x07): the same follow-ups as an equipment change, the other
            # players' view of us included.
            # FAILURE: "je retire mon arme l'autre me voit toujours avec
            #   l'arme".
            from dso_server.services.item_set_programs import (
                cleanse_unequipped_items,
                reconcile_item_set_programs,
            )
            reconcile_item_set_programs(s)
            cleanse_unequipped_items(
                s, previous_inventory, mutation.inventory
            )
            CharacterService._achievement_on_equipment_changed(self, s)
            CharacterService._refresh_player_combat_vitals(s)
            if s.gameplay_presence_callback is not None:
                s.gameplay_presence_callback(s, "appearance")
        CharacterService._request_account_save(
            s, "inventory slot changed", flush=True
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] moved item {action.item_id} "
            f"({item.template_id}) to {storage_name}[{storage_slot}]"
        )

    def _handle_inventory_storage_swap(
            self, s: Session, action, inventory, next_item_id: int) -> None:
        '''Apply operation 0x0b when both items are in storage.'''

        try:
            arguments = tuple(action.arguments)
            if inventory is None:
                raise ValueError('player inventory is not initialized')
            if len(arguments) != 1 or not int(arguments[0]):
                raise ValueError(
                    'storage swap requires one displaced item id'
                )
            builder = InventoryMutationBuilder(inventory, next_item_id)
            item, displaced = builder.swap_storage_items(
                action.item_id, int(arguments[0])
            )
            mutation = builder.finish()
            packet, packet_bits = encode_server_command_batch(
                (
                    ServerCommand(
                        INVENTORY_INFO_COMMAND,
                        equipment_allocation_snapshot(mutation.inventory),
                        LOCAL_PLAYER_ACTOR_ID,
                    ),
                ),
                include_terminator=True,
            )
        except ValueError as exc:
            print(
                f'[{GAMEPLAY_SERVICE_NAME}] rejected inventory swap for '
                f'item {action.item_id}: {exc}'
            )
            return
        with s.flow_lock:
            s.gameplay_inventory = mutation.inventory
            s.gameplay_next_item_id = mutation.next_item_id
        CharacterService._send_world_loot_state_batch(
            s, packet, packet_bits, label='inventory-slots-swapped'
        )
        CharacterService._request_account_save(
            s, 'inventory slots swapped', flush=True
        )
        print(
            f'[{GAMEPLAY_SERVICE_NAME}] swapped stored items '
            f'{item.item_id} ({item.template_id}) and '
            f'{displaced.item_id} ({displaced.template_id})'
        )

    def _return_displaced_equipment(
            self, inventory, displaced_ids, former_slots):
        """Re-equip a displaced item into the slot the mover just left.

        Only when that item may legally occupy exactly those slots and they
        are still free; otherwise it stays where ``equip_inventory_item`` put
        it.  Returns the inventory and the ids that were swapped back.
        """

        items_by_id = {
            int(item.item_id): item for item in inventory.items
        }
        wanted = set(int(slot) for slot in former_slots)
        swapped: list[int] = []
        for displaced_id in displaced_ids:
            displaced_item = items_by_id.get(int(displaced_id))
            if displaced_item is None:
                continue
            occupied = tuple(
                int(slot)
                for equipped_item_id, equipped_slots
                in inventory.equipment_slots.items()
                if int(equipped_item_id) != int(displaced_id)
                for slot in equipped_slots
            )
            if wanted.intersection(occupied):
                break
            try:
                allowed = self.static_database.item_equipment_slots(
                    displaced_item.template_id,
                    preferred_slots=tuple(former_slots),
                    occupied_slots=occupied,
                )
            except Exception:
                continue
            if set(int(slot) for slot in allowed) != wanted:
                continue
            inventory = equip_inventory_item(
                inventory, int(displaced_id), tuple(allowed)
            )
            swapped.append(int(displaced_id))
            break
        return inventory, tuple(swapped)

    # InventoryCommand opcodes that put an item onto an equipment slot: equip
    # to a slot, move to an equipment slot, and the occupied-slot swap.
    _ARENA_LOCKED_EQUIP_OPERATIONS = frozenset({0x01, 0x06, 0x0B})
    # Storing into ordinary/extra/bank/extra-bank storage only changes the
    # loadout when the stored item was worn, i.e. it is an unequip.
    _ARENA_LOCKED_STORE_OPERATIONS = frozenset({0x02, 0x03, 0x04, 0x05})

    def _refuse_arena_loadout_change(self, inventory, item, action) -> None:
        """An arena freezes the loadout: nothing may be worn or taken off.

        The ban list alone was not enough: the client applies an inventory
        move locally before it reaches the server, so a piece swapped mid
        match could still act from the client's own item table.  Refusing
        every equip/unequip keeps both sides on the loadout the match began
        with.
        """

        equipped = int(item.item_id) in inventory.equipment_slots
        if action.operation in self._ARENA_LOCKED_EQUIP_OPERATIONS or (
            equipped
            and action.operation in self._ARENA_LOCKED_STORE_OPERATIONS
        ):
            raise ArenaLoadoutLocked(
                f"item {item.template_id!r} cannot be equipped or removed in "
                f"a PvP arena (operation 0x{action.operation:02x})"
            )

    def _handle_inventory_item_action(
            self, s: Session, payload: bytes) -> None:
        # Socket insertion updates the item, consumes the rune, and persists
        # one copy-on-write inventory. Serialize that whole transaction with
        # source-map snapshots so a concurrent handoff cannot save the old
        # empty socket after the client has already completed the action.
        with s.gameplay_inventory_action_lock:
            with s.flow_lock:
                if s.gameplay_exit_transition_started:
                    return
            self._handle_inventory_item_action_locked(s, payload)

    def _handle_inventory_item_action_locked(
            self, s: Session, payload: bytes) -> None:
        from dso_server.services.rune_progression import (
            EXTRA_RUNE_SLOTS, unlocked_rune_slots,
        )

        action = decode_inventory_item_action(payload)
        with s.flow_lock:
            s.gameplay_client_command_state[0x0055] = action
            inventory = s.gameplay_inventory
            s.gameplay_rune_trinket_unlocked_slots = set(unlocked_rune_slots(s))
            currency = s.gameplay_currency_state
            next_item_id = s.gameplay_next_item_id
            character = s.gameplay_character
            item_set_effects = dict(s.gameplay_item_set_effects)
            socket_effects = dict(s.gameplay_socket_effects)
            next_status_effect_instance_id = (
                s.gameplay_next_status_effect_instance_id
            )
        CharacterService._accept_gameplay_state_command(s, 0x0055)

        if action.operation == 0x19:
            self._handle_inventory_sort(s, action, inventory)
            return

        if action.action == UNLOCK_GEM_SOCKET_ACTION:
            try:
                if inventory is None or currency is None:
                    raise ValueError("player inventory is not initialized")
                mutation = unlock_gem_socket(
                    inventory,
                    action.item_id,
                    static_database_path=self.static_database_path,
                    owner_level=int(
                        getattr(s.gameplay_character, "level", 0) or 0
                    ),
                )
                updated_currency, updated_ic = debit_currency(
                    currency,
                    PurchasePrice(rc=mutation.price_rc),
                    ic_balance=s.gameplay_currency_ic,
                )
                packet, packet_bits = encode_socket_unlock_sequence(
                    mutation.inventory,
                    equipment_item=mutation.equipment_item,
                    currency=updated_currency,
                    actor_id=LOCAL_PLAYER_ACTOR_ID,
                )
            except (OSError, ValueError) as exc:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] rejected socket unlock "
                    f"for item {action.item_id}: {exc}"
                )
                return
            with s.flow_lock:
                s.gameplay_currency_state = updated_currency
                s.gameplay_inventory = mutation.inventory
                s.gameplay_currency_ic = updated_ic
            CharacterService._send_world_loot_state_batch(
                s,
                packet,
                packet_bits,
                label="gem-socket-unlocked",
            )
            CharacterService._request_account_save(
                s, "equipment gem socket unlocked", flush=True
            )
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] unlocked socket "
                f"{mutation.unlocked_socket_count}/"
                f"{mutation.maximum_socket_count} on item "
                f"{mutation.equipment_item_id}; debited "
                f"{mutation.price_rc} RC"
            )
            return

        if (
            action.action == INSERT_GEM_ACTION
            and inventory is not None
            and any(
                int(candidate.item_id) == int(action.item_id)
                and candidate.template_id == "gem_crafting"
                for candidate in inventory.items
            )
        ):
            try:
                if not action.field_0c:
                    raise ValueError(
                        "gem upgrade has no target gem item id"
                    )
                # The Gem Crafting Joker reuses the insert-gem inventory
                # action. Its target is the gem to upgrade, not a socket.
                action.insertion_socket_index
                mutation = upgrade_gem(
                    inventory,
                    action.item_id,
                    action.field_0c,
                    static_database_path=self.static_database_path,
                    next_item_id=next_item_id,
                )
                packet, packet_bits = encode_server_command_batch(
                    (
                        ServerCommand(
                            INVENTORY_INFO_COMMAND,
                            mutation.delta,
                            LOCAL_PLAYER_ACTOR_ID,
                        ),
                    ),
                    include_terminator=True,
                )
            except (OSError, ValueError) as exc:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] rejected gem upgrade "
                    f"0x{action.action:03x}: {exc}"
                )
                return
            with s.flow_lock:
                s.gameplay_inventory = mutation.inventory
                s.gameplay_next_item_id = mutation.next_item_id
            CharacterService._send_world_loot_state_batch(
                s,
                packet,
                packet_bits,
                label="gem-upgraded",
            )
            CharacterService._request_account_save(
                s, "equipment gem upgraded", flush=True
            )
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] upgraded gem "
                f"{action.field_0c}: {mutation.previous_template_id} -> "
                f"{mutation.upgraded_template_id} using item "
                f"{action.item_id}"
            )
            return

        if (
            action.action == INSERT_GEM_ACTION
            and inventory is not None
            and any(
                int(candidate.item_id) == int(action.item_id)
                and candidate.template_id == "unique_gem_crafting"
                for candidate in inventory.items
            )
        ):
            try:
                if not action.field_0c:
                    raise ValueError(
                        "rune upgrade has no target rune item id"
                    )
                # The client reuses InventoryCommand's insert-item opcode for
                # the Rune Crafting Joker drop. Its target is a rune stack,
                # not an equipment socket container.
                action.insertion_socket_index
                mutation = upgrade_rune(
                    inventory,
                    action.item_id,
                    action.field_0c,
                    static_database_path=self.static_database_path,
                    next_item_id=next_item_id,
                )
                mutation.delta.field_1e0 = False
                packet, packet_bits = encode_server_command_batch(
                    (
                        ServerCommand(
                            INVENTORY_INFO_COMMAND,
                            mutation.delta,
                            LOCAL_PLAYER_ACTOR_ID,
                        ),
                    ),
                    include_terminator=True,
                )
            except (OSError, ValueError) as exc:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] rejected rune upgrade "
                    f"0x{action.action:03x}: {exc}"
                )
                return
            with s.flow_lock:
                s.gameplay_inventory = mutation.inventory
                s.gameplay_next_item_id = mutation.next_item_id
            CharacterService._send_world_loot_state_batch(
                s,
                packet,
                packet_bits,
                label="rune-upgraded",
            )
            CharacterService._request_account_save(
                s, "rune upgraded", flush=True
            )
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] upgraded rune "
                f"{action.field_0c}: {mutation.previous_template_id} -> "
                f"{mutation.upgraded_template_id} using item "
                f"{action.item_id}"
            )
            return

        if (
            action.action == INSERT_GEM_ACTION
            and inventory is not None
            and any(
                int(candidate.item_id) == int(action.item_id)
                and candidate.template_id == "pet_melt_tool"
                for candidate in inventory.items
            )
        ):
            try:
                if not action.field_0c:
                    raise ValueError(
                        "pet cage has no target pet item id"
                    )
                action.insertion_socket_index
                target_pet = next(
                    (
                        entry
                        for entry in inventory.items
                        if int(entry.item_id) == int(action.field_0c)
                    ),
                    None,
                )
                if target_pet is None:
                    raise ValueError(
                        f"pet item {action.field_0c} is missing from inventory"
                    )
                import sqlite3
                from dso_server.protocol.inventory_economy_protocol import (
                    InventoryMutationBuilder,
                )

                with sqlite3.connect(
                    f"file:{self.static_database_path}?mode=ro", uri=True
                ) as db:
                    recipe = db.execute(
                        "SELECT CraftedItemId FROM _Template_CraftingRecipes "
                        "WHERE IsLive<>0 AND CraftingRecipeType='ItemUpgrade' "
                        "AND IngredientItemId1=? AND IngredientItemId2='pet_melt_tool:1' "
                        "LIMIT 1",
                        (target_pet.template_id,),
                    ).fetchone()
                if recipe is None or not str(recipe[0] or ""):
                    raise ValueError(
                        f"pet {target_pet.template_id!r} cannot be melted with pet_melt_tool"
                    )
                currency_id, sep, raw_amount = str(recipe[0]).partition(":")
                melt_amount = int(raw_amount) if sep else 1
                if not currency_id or melt_amount <= 0:
                    raise ValueError(
                        f"invalid pet melt reward {recipe[0]!r}"
                    )
                builder = InventoryMutationBuilder(
                    inventory, next_item_id=next_item_id
                )
                builder.consume(action.item_id, 1, preserve_item_id=True)
                builder.consume(target_pet.item_id, 1)
                mutation = builder.finish()
                mutation.delta.field_1e0 = False
                with s.flow_lock:
                    wallet = dict(s.gameplay_game_currencies)
                    new_balance = int(wallet.get(currency_id, 0)) + melt_amount
                    wallet[currency_id] = new_balance
                    s.gameplay_inventory = mutation.inventory
                    s.gameplay_next_item_id = mutation.next_item_id
                    s.gameplay_game_currencies = wallet
                packet, packet_bits = encode_server_command_batch(
                    (
                        ServerCommand(
                            INVENTORY_INFO_COMMAND,
                            mutation.delta,
                            LOCAL_PLAYER_ACTOR_ID,
                        ),
                        ServerCommand(
                            GAME_CURRENCY_CHANGED_COMMAND,
                            GameCurrencyChanged(currency_id, new_balance),
                            LOCAL_PLAYER_ACTOR_ID,
                        ),
                    ),
                    include_terminator=True,
                )
            except (OSError, ValueError) as exc:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] rejected pet cage "
                    f"0x{action.action:03x}: {exc}"
                )
                return
            CharacterService._send_world_loot_state_batch(
                s,
                packet,
                packet_bits,
                label="pet-melted",
            )
            CharacterService._request_account_save(
                s, "pet melted with cage", flush=True
            )
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] melted pet {target_pet.item_id} "
                f"({target_pet.template_id}) with pet_melt_tool -> "
                f"+{melt_amount} {currency_id} (balance {new_balance})"
            )
            return

        if action.action in {REMOVE_GEM_ACTION, INSERT_GEM_ACTION}:
            socket_effect_evaluation = None
            socket_effect_transition = None
            try:
                if inventory is None:
                    raise ValueError("player inventory is not initialized")
                if action.action == REMOVE_GEM_ACTION:
                    mutation = remove_gem(
                        inventory,
                        action.item_id,
                        static_database_path=self.static_database_path,
                        next_item_id=next_item_id,
                        socket_index=action.removal_socket_index,
                    )
                    next_item_id = mutation.next_item_id
                else:
                    if not action.field_0c:
                        raise ValueError(
                            "gem insertion has no destination item id"
                        )
                    mutation = insert_gem(
                        inventory,
                        action.item_id,
                        action.field_0c,
                        static_database_path=self.static_database_path,
                        socket_index=action.insertion_socket_index,
                    )
                if action.action == REMOVE_GEM_ACTION:
                    if currency is None:
                        raise ValueError(
                            "player currency is not initialized"
                        )
                    if mutation.response_inventory is None:
                        raise ValueError(
                            "gem removal has no InventoryInfo response"
                        )
                    packet, packet_bits = encode_gem_removal_sequence(
                        mutation.response_inventory,
                        gem_item_id=mutation.gem_item_id,
                        replaced_gem_item_id=(
                            mutation.replaced_gem_item_id
                        ),
                        equipment_item=mutation.equipment_item,
                        currency=currency,
                        actor_id=LOCAL_PLAYER_ACTOR_ID,
                    )
                else:
                    packet, packet_bits = encode_item_info_response(
                        mutation.equipment_item,
                        actor_id=LOCAL_PLAYER_ACTOR_ID,
                    )
                if (
                    self.socket_effect_database is not None
                    and not pvp_arena_rules.arena_active(s)
                ):
                    socket_effect_evaluation = (
                        self.socket_effect_database.evaluate_inventory(
                            mutation.inventory
                        )
                    )
                    socket_effect_transition = (
                        self.socket_effect_database.reconcile_effects(
                            socket_effect_evaluation,
                            socket_effects,
                            actor_id=LOCAL_PLAYER_ACTOR_ID,
                            next_instance_id=(
                                next_status_effect_instance_id
                            ),
                            server_tick=(
                                int(time.perf_counter() * 25) & 0xFFFFFFFF
                            ),
                        )
                    )
            except (OSError, ValueError) as exc:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] rejected gem action "
                    f"0x{action.action:03x}: {exc}"
                )
                return
            with s.flow_lock:
                s.gameplay_inventory = mutation.inventory
                s.gameplay_next_item_id = next_item_id
                if socket_effect_transition is not None:
                    s.gameplay_socket_effects = (
                        socket_effect_transition.effects
                    )
                    s.gameplay_socket_effect_evaluation = (
                        socket_effect_evaluation
                    )
                    active_cadence_keys = {
                        ("periodic-aura", aura.key)
                        for aura in socket_effect_evaluation.periodic_auras
                    }
                    s.gameplay_socket_event_state = {
                        key: value
                        for key, value in s.gameplay_socket_event_state.items()
                        if (
                            not (
                                isinstance(key, tuple)
                                and key[:1] == ("periodic-aura",)
                            )
                            or key in active_cadence_keys
                        )
                    }
                    s.gameplay_next_status_effect_instance_id = (
                        socket_effect_transition.next_instance_id
                    )
            CharacterService._send_world_loot_state_batch(
                s,
                packet,
                packet_bits,
                label=(
                    "gem-removed"
                    if action.action == REMOVE_GEM_ACTION
                    else "gem-inserted"
                ),
            )
            if (
                socket_effect_transition is not None
                and socket_effect_transition.status_effect is not None
            ):
                s.send_reliable_ordered(
                    encode_status_effect_batch(
                        socket_effect_transition.status_effect,
                        actor_id=LOCAL_PLAYER_ACTOR_ID,
                    ),
                    track=True,
                    label="socket-effects-updated",
                )
            CharacterService._refresh_player_combat_vitals(s)
            CharacterService._request_account_save(
                s, "equipment gems changed", flush=True
            )
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] "
                f"{'removed' if action.action == REMOVE_GEM_ACTION else 'inserted'} "
                f"gem {mutation.gem_template_id!r} on item "
                f"{mutation.equipment_item_id} socket "
                f"{mutation.socket_index}"
            )
            return

        if action.operation == 0x12:
            # Retail predicts this flag change on right click; commit it so
            # inventory refreshes and reconnects cannot undo identification.
            with s.flow_lock:
                current = s.gameplay_inventory
                if current is None:
                    raise ValueError("player inventory is not initialized")
                item = next((i for i in current.items if i.item_id == action.item_id), None)
                if item is None or not any(action.item_id in getattr(current, name)
                                          for name in ("storage_slots", "extra_storage_slots", "bank_storage_slots", "extra_bank_storage_slots")):
                    raise ValueError("identification requires an owned stored item")
                if not item.needs_identification:
                    return
                inventory = copy.deepcopy(current)
                item = next(i for i in inventory.items if i.item_id == action.item_id)
                item.needs_identification = False
                packet, packet_bits = encode_item_info_response(item, actor_id=LOCAL_PLAYER_ACTOR_ID)
                s.gameplay_inventory = inventory
            CharacterService._send_world_loot_state_batch(
                s, packet, packet_bits, label="inventory-item-identified")
            CharacterService._request_account_save(s, "inventory item identified", flush=True)
            return

        if action.operation in SPLIT_STACK_OPERATIONS:
            self._handle_inventory_split(s, action, inventory, next_item_id)
            return

        if action.operation in MERGE_STACK_OPERATIONS:
            self._handle_inventory_merge(s, action, inventory, next_item_id)
            return

        if action.operation in MOVE_ITEM_STORAGE_OPERATIONS:
            self._handle_inventory_move(s, action, inventory, next_item_id)
            return

        if action.operation == 0x0B:
            try:
                swap_arguments = tuple(action.arguments)
            except ValueError as exc:
                print(
                    f'[{GAMEPLAY_SERVICE_NAME}] rejected inventory swap '
                    f'for item {action.item_id}: {exc}'
                )
                return
            if (
                inventory is not None
                and swap_arguments
                and action.item_id not in inventory.equipment_slots
                and all(
                    int(item_id) not in inventory.equipment_slots
                    for item_id in swap_arguments
                )
            ):
                self._handle_inventory_storage_swap(
                    s, action, inventory, next_item_id
                )
                return
            if (
                inventory is not None
                and len(swap_arguments) == 1
                and action.item_id in inventory.equipment_slots
                and int(swap_arguments[0]) not in inventory.equipment_slots
                and int(swap_arguments[0])
            ):
                # Normalize the inverse drag direction. Equipping the stored
                # target automatically moves this equipped source into the
                # target's exact storage allocation.
                source_item_id = int(action.item_id)
                target_item_id = int(swap_arguments[0])
                action = type(action)(
                    target_item_id,
                    action.action,
                    action.field_08,
                    source_item_id,
                    action.field_10,
                    action.field_14,
                    action.field_18,
                )

        # NetworkCommandCreatorProperty emits distinct allocation operations:
        #   1     equip (optional destination EquipmentSlotId argument)
        #   2..5  store in ordinary/extra/bank/extra-bank inventory
        #   6..0xa move to equipment/ordinary/extra/bank/extra-bank slot
        #   0x0b  occupied-slot swap (arguments are displaced item IDs)
        #   0x1e..0x21 split a stack into ordinary/extra/bank/extra-bank
        # All are applied by the client before they arrive.  Ignoring operation
        # 1 left empty-slot accessory equips client-only; a later operation
        # 0x0b replacement then exposed the stale authoritative allocation and
        # appeared to remove every such item.
        if action.operation in {
            0x01, 0x02, 0x03, 0x04, 0x05,
            MOVE_ITEM_EQUIPMENT_OPERATION, 0x0B,
        }:
            try:
                if inventory is None:
                    raise ValueError("player inventory is not initialized")
                # Repair saves made while the incorrect slot 34 was still used
                # for a second essence before interpreting a switch/equip.
                # Otherwise the client cannot display that item, and a later
                # X-key swap can displace it into ordinary inventory.
                inventory, _relocated_essences = (
                    repair_ammunition_slot_allocations(inventory)
                )
                item = next(
                    (
                        item for item in inventory.items
                        if item.item_id == action.item_id
                    ),
                    None,
                )
                if item is None:
                    raise ValueError(
                        f"inventory item {action.item_id} does not exist"
                    )
                arguments = tuple(action.arguments)
                replaced_ids: tuple[int, ...] = ()
                slots: tuple[int, ...] = ()
                storage_name: str | None = None
                storage_slot: int | None = None

                if action.operation in {
                    0x01, MOVE_ITEM_EQUIPMENT_OPERATION, 0x0B
                }:
                    if pvp_arena_rules.arena_active(s):
                        self._refuse_arena_loadout_change(
                            inventory, item, action,
                        )
                    if action.operation != 0x0B:
                        # Operation 6 is MoveItemToEquipmentAt: the same
                        # destination-slot argument as an ordinary equip.
                        if len(arguments) > 1:
                            raise ValueError(
                                "equip operation has more than one "
                                "destination slot"
                            )
                        preferred_slots = tuple(
                            int(value) for value in arguments
                        )
                        # Older clients may still name the retired secondary
                        # slot. Treat that request as the supported partner;
                        # the item's SlotType resolver still rejects items
                        # that cannot occupy an essence slot.
                        preferred_slots = tuple(
                            SECONDARY_AMMUNITION_SLOT
                            if slot == LEGACY_SECONDARY_AMMUNITION_SLOT
                            else slot
                            for slot in preferred_slots
                        )
                    else:
                        replaced_ids = tuple(
                            int(value) for value in arguments if value
                        )
                        preferred_slots = tuple(
                            slot
                            for replaced_id in replaced_ids
                            for slot in inventory.equipment_slots.get(
                                replaced_id, ()
                            )
                        )
                    # The X-key essence toggle can arrive as a move/swap with
                    # no explicit destination or displaced-item list. Infer
                    # the opposite supported essence slot from the current
                    # allocation so the client and authoritative inventory
                    # cannot disagree about which essence is active.
                    if (
                        not preferred_slots
                        and action.operation in {
                            MOVE_ITEM_EQUIPMENT_OPERATION, 0x0B
                        }
                    ):
                        former_ammunition_slots = tuple(
                            int(slot)
                            for slot in inventory.equipment_slots.get(
                                int(action.item_id), ()
                            )
                            if int(slot) in AMMUNITION_SLOTS
                        )
                        if former_ammunition_slots:
                            current_slot = former_ammunition_slots[0]
                            preferred_slots = (
                                SECONDARY_AMMUNITION_SLOT
                                if current_slot == ACTIVE_AMMUNITION_SLOT
                                else ACTIVE_AMMUNITION_SLOT,
                            )
                    occupied_slots = tuple(
                        int(slot)
                        for equipped_item_id, equipped_slots
                        in inventory.equipment_slots.items()
                        if int(equipped_item_id) != int(action.item_id)
                        for slot in equipped_slots
                    )
                    slots = self.static_database.item_equipment_slots(
                        item.template_id,
                        preferred_slots=preferred_slots,
                        occupied_slots=occupied_slots,
                        unavailable_slots=tuple(
                            slot for slot in EXTRA_RUNE_SLOTS
                            if slot not in s.gameplay_rune_trinket_unlocked_slots
                        ),
                    )
                    if (
                        action.operation != 0x0B
                        and preferred_slots
                        and not set(preferred_slots).intersection(slots)
                    ):
                        raise ValueError(
                            f"item {item.template_id!r} cannot be equipped "
                            f"in requested slot {preferred_slots[0]}"
                        )
                    # An equipped item moving between equivalent slots (the
                    # essence switch, one ring onto the other) swaps with
                    # whatever it displaces: the displaced item takes the
                    # mover's former slot instead of dropping into a bag,
                    # which is where ``equip_inventory_item`` would put it.
                    former_slots = tuple(
                        int(slot)
                        for slot in inventory.equipment_slots.get(
                            int(action.item_id), ()
                        )
                    )
                    displaced_ids = tuple(
                        int(equipped_item_id)
                        for equipped_item_id, equipped_slots
                        in inventory.equipment_slots.items()
                        if int(equipped_item_id) != int(action.item_id)
                        and set(slots).intersection(
                            int(slot) for slot in equipped_slots
                        )
                    )
                    inventory = equip_inventory_item(
                        inventory, action.item_id, slots
                    )
                    swapped_ids: tuple[int, ...] = ()
                    if (
                        former_slots
                        and displaced_ids
                        and not set(former_slots).intersection(slots)
                    ):
                        inventory, swapped_ids = (
                            self._return_displaced_equipment(
                                inventory, displaced_ids, former_slots
                            )
                        )
                else:
                    swapped_ids = ()
                    if pvp_arena_rules.arena_active(s):
                        self._refuse_arena_loadout_change(
                            inventory, item, action,
                        )
                    if len(arguments) > 1:
                        raise ValueError(
                            "store operation has more than one destination "
                            "slot"
                        )
                    storage_name = {
                        0x02: "storage_slots",
                        0x03: "extra_storage_slots",
                        0x04: "bank_storage_slots",
                        0x05: "extra_bank_storage_slots",
                    }[action.operation]
                    storage_slot = (
                        int(arguments[0]) if arguments else None
                    )
                    inventory = store_inventory_item(
                        inventory,
                        action.item_id,
                        storage_name=storage_name,
                        storage_slot=storage_slot,
                    )
                # InventoryCommand already applied the visual/object swap on
                # the client.  Acknowledge only the resulting allocations;
                # replaying existing ItemInfo objects makes it rebuild them.
                response_inventory = equipment_allocation_snapshot(inventory)
                item_set_evaluation = None
                item_set_transition = None
                socket_effect_evaluation = None
                socket_effect_transition = None
                if self.item_set_database is not None:
                    item_set_evaluation = (
                        self.item_set_database.evaluate_inventory(
                            inventory,
                            class_name=(
                                CLASS_NAMES[int(character.class_id)]
                                if character is not None
                                else ""
                            ),
                        )
                    )
                    item_set_transition = (
                        self.item_set_database.reconcile_effects(
                            item_set_evaluation,
                            item_set_effects,
                            actor_id=LOCAL_PLAYER_ACTOR_ID,
                            next_instance_id=(
                                next_status_effect_instance_id
                            ),
                            server_tick=(
                                int(time.perf_counter() * 25)
                                & 0xFFFFFFFF
                            ),
                        )
                    )
                if (
                    self.socket_effect_database is not None
                    and not pvp_arena_rules.arena_active(s)
                ):
                    socket_effect_evaluation = (
                        self.socket_effect_database.evaluate_inventory(
                            inventory
                        )
                    )
                    socket_effect_transition = (
                        self.socket_effect_database.reconcile_effects(
                            socket_effect_evaluation,
                            socket_effects,
                            actor_id=LOCAL_PLAYER_ACTOR_ID,
                            next_instance_id=(
                                item_set_transition.next_instance_id
                                if item_set_transition is not None
                                else next_status_effect_instance_id
                            ),
                            server_tick=(
                                int(time.perf_counter() * 25)
                                & 0xFFFFFFFF
                            ),
                        )
                    )
                commands = [
                    ServerCommand(
                        INVENTORY_INFO_COMMAND,
                        response_inventory,
                        LOCAL_PLAYER_ACTOR_ID,
                    )
                ]
                if (
                    item_set_transition is not None
                    and item_set_transition.status_effect is not None
                ):
                    commands.append(
                        ServerCommand(
                            STATUS_EFFECT_COMMAND,
                            item_set_transition.status_effect,
                            LOCAL_PLAYER_ACTOR_ID,
                        )
                    )
                if (
                    socket_effect_transition is not None
                    and socket_effect_transition.status_effect is not None
                ):
                    commands.append(
                        ServerCommand(
                            STATUS_EFFECT_COMMAND,
                            socket_effect_transition.status_effect,
                            LOCAL_PLAYER_ACTOR_ID,
                        )
                    )
                packet, packet_bits = encode_server_command_batch(
                    tuple(commands),
                    include_terminator=True,
                )
            except ArenaLoadoutLocked as exc:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] arena loadout locked: {exc}"
                )
                # The client applied the move before sending it, so the
                # authoritative allocations have to be replayed to undo the
                # local result; otherwise the player keeps a client-only
                # loadout for the rest of the match.
                packet, packet_bits = encode_server_command_batch(
                    (
                        ServerCommand(
                            INVENTORY_INFO_COMMAND,
                            equipment_allocation_snapshot(inventory),
                            LOCAL_PLAYER_ACTOR_ID,
                        ),
                    ),
                    include_terminator=True,
                )
                CharacterService._send_world_loot_state_batch(
                    s, packet, packet_bits, label="arena-loadout-locked",
                )
                return
            except ValueError as exc:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] rejected equipment action "
                    f"{action.item_id}: {exc}"
                )
                return
            with s.flow_lock:
                previous_inventory = s.gameplay_inventory
                s.gameplay_inventory = inventory
                if item_set_transition is not None:
                    s.gameplay_item_set_effects = (
                        item_set_transition.effects
                    )
                    s.gameplay_item_set_evaluation = (
                        item_set_evaluation
                    )
                    s.gameplay_next_status_effect_instance_id = (
                        item_set_transition.next_instance_id
                    )
                if socket_effect_transition is not None:
                    s.gameplay_socket_effects = (
                        socket_effect_transition.effects
                    )
                    s.gameplay_socket_effect_evaluation = (
                        socket_effect_evaluation
                    )
                    active_cadence_keys = {
                        ("periodic-aura", aura.key)
                        for aura in socket_effect_evaluation.periodic_auras
                    }
                    s.gameplay_socket_event_state = {
                        key: value
                        for key, value in s.gameplay_socket_event_state.items()
                        if (
                            not (
                                isinstance(key, tuple)
                                and key[:1] == ("periodic-aura",)
                            )
                            or key in active_cadence_keys
                        )
                    }
                    s.gameplay_next_status_effect_instance_id = (
                        socket_effect_transition.next_instance_id
                    )
            CharacterService._send_world_loot_state_batch(
                s,
                packet,
                packet_bits,
                label="equipment-snapshot",
            )
            from dso_server.services.item_set_programs import (
                cleanse_unequipped_items, reconcile_item_set_programs,
            )
            reconcile_item_set_programs(s)
            cleanse_unequipped_items(s, previous_inventory, inventory)
            CharacterService._achievement_on_equipment_changed(self, s)
            CharacterService._refresh_player_combat_vitals(s)
            CharacterService._request_account_save(
                s, "equipment changed", flush=True
            )
            if s.gameplay_presence_callback is not None:
                s.gameplay_presence_callback(s, "appearance")
            if action.operation in {
                0x01, MOVE_ITEM_EQUIPMENT_OPERATION, 0x0B
            }:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] equipped item "
                    f"{action.item_id} ({item.template_id}) in slots {slots}; "
                    f"operation=0x{action.operation:02x}; "
                    f"replaced={replaced_ids}; "
                    f"swapped_into_former_slot={swapped_ids}; "
                    f"active_sets="
                    f"{getattr(item_set_evaluation, 'active_set_ids', ())}"
                )
            else:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] stored equipped item "
                    f"{action.item_id} ({item.template_id}) in "
                    f"{storage_name}[{storage_slot if storage_slot is not None else 'first-free'}]; "
                    f"operation=0x{action.operation:02x}; active_sets="
                    f"{getattr(item_set_evaluation, 'active_set_ids', ())}"
                )
            return

        # Discard is predicted by the client, but it must still remove the
        # item and its allocation from authoritative state.  Previously this
        # fell through to the payment-package path, leaving an invisible item
        # occupying what looked like a free slot after the next refresh.
        if action.operation == 0x00:
            try:
                if inventory is None:
                    raise ValueError("player inventory is not initialized")
                builder = InventoryMutationBuilder(inventory, next_item_id)
                discarded = builder.consume(action.item_id)
                mutation = builder.finish()
                packet, packet_bits = encode_server_command_batch(
                    (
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
                    ),
                    include_terminator=True,
                )
            except ValueError as exc:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] rejected inventory discard "
                    f"for item {action.item_id}: {exc}"
                )
                return
            with s.flow_lock:
                s.gameplay_inventory = mutation.inventory
                s.gameplay_next_item_id = mutation.next_item_id
            CharacterService._send_world_loot_state_batch(
                s, packet, packet_bits, label="inventory-discarded"
            )
            CharacterService._request_account_save(
                s, "inventory item discarded", flush=True
            )
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] discarded inventory item "
                f"{discarded.item_id} ({discarded.template_id})"
            )
            return

        # Some legacy/event mounts deliberately exist only as reusable
        # inventory items and have no _Template_StickerbookItem row. Their
        # ordinary use operation still points to the same authored
        # cast_mount_* -> ride_mount_* status-effect flow.
        if action.operation == 0x13 and inventory is not None:
            from dso_server.services.storage_extensions import handle_storage_extension_use
            if handle_storage_extension_use(self, s, action.item_id):
                return
            from dso_server.services.rune_progression import handle_rune_extension_use
            from dso_server.services.recipe_progression import handle_recipe_item_use

            if handle_rune_extension_use(self, s, action.item_id):
                return
            if handle_recipe_item_use(self, s, action.item_id):
                return
            from dso_server.services.membership_items import handle_membership_item_use
            if handle_membership_item_use(self, s, action.item_id):
                return
            from dso_server.services.skin_unlock_items import handle_skin_consumable_use
            if handle_skin_consumable_use(self, s, action.item_id):
                return
            inventory_item = next(
                (
                    candidate
                    for candidate in inventory.items
                    if candidate.item_id == action.item_id
                ),
                None,
            )
            if CharacterService._arm_travel_item(
                self, s, inventory_item
            ):
                return
            mount_definition = (
                load_inventory_mount_definition(
                    self.static_database_path,
                    inventory_item.template_id,
                )
                if inventory_item is not None
                else None
            )
            if mount_definition is not None:
                CharacterService._toggle_mount_definition(
                    self,
                    s,
                    mount_definition,
                    source="inventory item",
                )
                return

            # Costumes and pets are ``Switchable`` items: using one from the
            # bag wears it, using it again takes it off, and nothing is
            # consumed.  This is the same toggle the sticker book drives,
            # resolved from the item's own status effect when the costume is
            # not a collectible.  Previously these fell through to the
            # package/chest path and were rejected as "not an inventory
            # container".
            cosmetic_definition = (
                load_cosmetic_definition(
                    self.static_database_path,
                    inventory_item.template_id,
                )
                if inventory_item is not None
                else None
            )
            if (
                cosmetic_definition is not None
                and cosmetic_definition.kind in {
                    "costume", "pet", "decoration", "wings",
                }
            ):
                CharacterService._toggle_switchable_sticker(
                    self, s, cosmetic_definition,
                    source_item=inventory_item,
                )
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] toggled "
                    f"{cosmetic_definition.kind} "
                    f"{inventory_item.template_id!r} from inventory item "
                    f"{action.item_id}"
                )
                return

            # Shadow souls are reusable companions.  Their inventory action
            # must not fall through to the consumable/chest route, which
            # either rejects the item or consumes the quest reward.
            mercenary_definition = (
                load_sticker_definition(
                    self.static_database_path,
                    inventory_item.template_id,
                )
                if inventory_item is not None
                else None
            )
            if (
                mercenary_definition is not None
                and mercenary_definition.kind == "mercenary"
            ):
                CharacterService._activate_mercenary(
                    self, s, mercenary_definition, source="inventory item"
                )
                return

            # Currency items are consumed into either the fixed legacy
            # balances or the keyed currency bag.  Perform this before the
            # LootGenItem/payment-package route because currencies such as a
            # gilded clover are authored as ItemCurrency rather than boxes.
            try:
                if currency is None:
                    raise ValueError("player currency is not initialized")
                currency_credit = (
                    credit_currency_item(
                        self.static_database_path,
                        currency,
                        dict(s.gameplay_game_currencies),
                        inventory_item,
                    )
                    if inventory_item is not None
                    else None
                )
                if currency_credit is not None:
                    builder = InventoryMutationBuilder(
                        inventory, next_item_id
                    )
                    builder.consume(action.item_id)
                    currency_mutation = builder.finish()
                    commands = [
                        ServerCommand(
                            INVENTORY_INFO_COMMAND,
                            currency_mutation.delta,
                            LOCAL_PLAYER_ACTOR_ID,
                        ),
                        ServerCommand(
                            CURRENCY_CHANGED_COMMAND,
                            currency_credit.currency,
                            LOCAL_PLAYER_ACTOR_ID,
                        ),
                    ]
                    if currency_credit.game_currency_update is not None:
                        commands.append(
                            ServerCommand(
                                GAME_CURRENCY_CHANGED_COMMAND,
                                currency_credit.game_currency_update,
                                LOCAL_PLAYER_ACTOR_ID,
                            )
                        )
                    commands.append(
                        ServerCommand(
                            INVENTORY_INFO_COMMAND,
                            currency_mutation.final,
                            LOCAL_PLAYER_ACTOR_ID,
                        )
                    )
                if currency_credit is not None:
                    packet, packet_bits = encode_server_command_batch(
                        tuple(commands), include_terminator=True
                    )
            except ValueError as exc:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] rejected currency item "
                    f"{action.item_id}: {exc}"
                )
                return
            if currency_credit is not None:
                with s.flow_lock:
                    s.gameplay_inventory = currency_mutation.inventory
                    s.gameplay_next_item_id = (
                        currency_mutation.next_item_id
                    )
                    s.gameplay_currency_state = currency_credit.currency
                    s.gameplay_game_currencies = dict(
                        currency_credit.game_currencies
                    )
                CharacterService._request_account_save(
                    s, "currency item consumed", flush=True
                )
                deferred_achievement_packets = []
                if currency_credit.game_currency_update is not None:
                    CharacterService._achievement_feed(
                        self, s, "collectedgamecurrency",
                        (inventory_item.template_id,), count=currency_credit.amount,
                        deferred_packets=deferred_achievement_packets,
                    )
                CharacterService._send_world_loot_state_batch(
                    s, packet, packet_bits, label="currency-item-consumed"
                )
                for achievement_packet, achievement_bits, achievement_label in deferred_achievement_packets:
                    CharacterService._send_world_loot_state_batch(
                        s, achievement_packet, achievement_bits, label=achievement_label
                    )
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] consumed currency item "
                    f"{inventory_item.template_id!r}: credited "
                    f"{currency_credit.amount} {currency_credit.name}"
                )
                return

            # Buff extracts, flat-stat tonics, and health potions are all
            # ordinary operation-0x13 consumables. Their effect identity,
            # parameters, duration and exclusive family come from static.db4.
            if CharacterService._handle_consumable_item_use(
                self, s, action.item_id
            ):
                return

        if action.operation != 0x13:
            detail = ""
            if action.operation == 0x19:
                try:
                    detail = (
                        f" (action=0x{action.action:08x}, "
                        f"argument_count={action.argument_count}, "
                        f"arguments={action.arguments}, "
                        f"fields=({action.field_08}, {action.field_0c}, "
                        f"{action.field_10}, {action.field_14}, "
                        f"{action.field_18}))"
                    )
                except ValueError as exc:
                    detail = f" (could not decode arguments: {exc})"
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] ignored unsupported inventory "
                f"item operation 0x{action.operation:02x} for "
                f"item {action.item_id}{detail}"
            )
            return

        anniversary_progress_credit = None
        try:
            if inventory is None or currency is None:
                raise ValueError("player inventory is not initialized")
            item = next(
                (
                    item for item in inventory.items
                    if item.item_id == action.item_id
                ),
                None,
            )
            if item is None:
                raise ValueError(
                    f"inventory item {action.item_id} does not exist"
                )
            if self._activate_season_pass_item(
                s, action.item_id, item.template_id,
            ):
                return
            if self._activate_season_pass_experience_item(
                s, action.item_id, item.template_id,
            ):
                return
            wisdom_points = None
            try:
                contents = load_payment_package_contents(
                    self.static_database_path,
                    item.template_id,
                )
                mutation = open_payment_package(
                    inventory,
                    currency,
                    contents,
                    action.item_id,
                    next_item_id=next_item_id,
                )
                route_name = "payment-package"
                route_id = contents.package_id
                game_currencies = dict(s.gameplay_game_currencies)
                game_currency_updates = ()
                receipt_grants = tuple(
                    ItemReceiptGrant(
                        reward.definition.ingredient_bag_template_id
                        or reward.definition.template_id,
                        reward.amount,
                        materialized=(
                            reward.definition.item_category != "Currency"
                        ),
                        include_template_id=(
                            reward.definition.item_category
                            in ITEM_RECEIVED_TEMPLATE_CATEGORIES
                        ),
                    )
                    for reward in contents.rewards
                )
            except ValueError:
                contents = roll_chest_contents(
                    self.static_database_path,
                    item.template_id,
                    map_path=CHEST_CONTENTS_MAP_PATH,
                    player_level=(
                        max(1, int(character.level))
                        if character is not None
                        else 1
                    ),
                    class_name=(
                        CLASS_NAMES[int(character.class_id)]
                        if character is not None
                        else ""
                ),
            )
                from dso_server.gameplay.equipment_drop_buffs import (
                    is_event_equipment_chest,
                    premium_equipment_drop_buff_active_for_session,
                    roll_premium_equipment_reward,
                )
                if (
                    is_event_equipment_chest(
                        self.static_database_path, item.template_id,
                    )
                    and premium_equipment_drop_buff_active_for_session(
                        self.static_database_path, s,
                    )
                ):
                    try:
                        reward = roll_premium_equipment_reward(
                            self.static_database_path,
                            class_name=(
                                CLASS_NAMES[int(character.class_id)].lower()
                                if character is not None else ""
                            ),
                            player_level=(
                                max(1, int(character.level))
                                if character is not None else 1
                            ),
                            rng=random.SystemRandom(),
                        )
                        from dso_server.protocol.chest_loot_protocol import (
                            ChestReward,
                        )
                        reward_definition = load_purchase_item_definition(
                            self.static_database_path, reward.template_id,
                        )
                        contents = replace(
                            contents,
                            rewards=(
                                *contents.rewards,
                                ChestReward(
                                    definition=reward_definition,
                                    amount=1,
                                    item_level=reward.item_level,
                                    rarity=reward.rarity_index,
                                    appearance=reward.appearance,
                                ),
                            ),
                        )
                    except ValueError:
                        pass
                anniversary_chest_prefix = "e_anniversary_progress_chest_"
                anniversary_chest_template = str(
                    item.template_id or ""
                ).casefold()
                if (
                    anniversary_chest_template.startswith(
                        anniversary_chest_prefix
                    )
                    and anniversary_chest_template.endswith("_00")
                ):
                    region = anniversary_chest_template[
                        len(anniversary_chest_prefix):-3
                    ]
                    collectible_id = (
                        f"e_anniversary_main_progress_{region}"
                    )
                    progress_reward = next((
                        reward for reward in contents.rewards
                        if reward.definition.template_id.casefold()
                        == collectible_id
                    ), None)
                    if progress_reward is not None:
                        anniversary_progress_credit = (
                            collectible_id, max(1, int(progress_reward.amount)),
                        )
                        contents = replace(
                            contents,
                            rewards=tuple(
                                reward for reward in contents.rewards
                                if reward is not progress_reward
                            ),
                        )
                mutation = open_mapped_chest(
                    inventory,
                    currency,
                    dict(s.gameplay_game_currencies),
                    contents,
                    action.item_id,
                    static_database_path=self.static_database_path,
                    next_item_id=next_item_id,
                    player_level=(
                        max(1, int(character.level))
                        if character is not None
                        else 1
                    ),
                    class_name=(
                        CLASS_NAMES[int(character.class_id)]
                        if character is not None
                        else ""
                    ),
                    map_difficulty=int(s.gameplay_map_difficulty),
                )
                route_name = "mapped-chest"
                route_id = contents.box_template_id
                game_currencies = dict(mutation.game_currencies)
                game_currency_updates = mutation.game_currency_updates
                receipt_grants = tuple(
                    ItemReceiptGrant(
                        reward.definition.ingredient_bag_template_id
                        or reward.definition.template_id,
                        reward.amount,
                        materialized=not (
                            reward.definition.item_category in {
                                "Currency",
                                "ItemCurrency",
                                "NoAutoUseCurrency",
                            }
                            or reward.definition.template_id
                            in GAME_CURRENCY_BY_WIRE_ID
                        ),
                        include_template_id=(
                            reward.definition.item_category
                            in ITEM_RECEIVED_TEMPLATE_CATEGORIES
                        ),
                    )
                    for reward in contents.rewards
                )
            receipts, receipt_next_item_id = build_item_receipts(
                inventory,
                mutation.inventory,
                (item.item_id for item in mutation.delta.items),
                mutation.delta.item_id_replacements,
                receipt_grants,
                next_item_id=mutation.next_item_id,
            )
            if getattr(mutation, "wisdom_amount", 0):
                with s.flow_lock:
                    points = tuple(s.gameplay_talent_category_points)
                    maximum = max(0, int(s.gameplay_wisdom_maximum_xp))
                    talent_categories = copy.deepcopy(
                        s.gameplay_talent_categories
                    )
                if len(points) != 4 or maximum <= 0:
                    raise ValueError(
                        "wisdom progression state is unavailable"
                    )
                wisdom_points = (
                    int(points[0]),
                    min(maximum, int(points[1]) + int(mutation.wisdom_amount)),
                    int(points[2]),
                    int(points[3]),
                )
            commands = [
                ServerCommand(
                    INVENTORY_INFO_COMMAND,
                    mutation.delta,
                    LOCAL_PLAYER_ACTOR_ID,
                ),
                ServerCommand(
                    CURRENCY_CHANGED_COMMAND,
                    mutation.currency,
                    LOCAL_PLAYER_ACTOR_ID,
                ),
            ]
            commands.extend(
                ServerCommand(
                    GAME_CURRENCY_CHANGED_COMMAND,
                    update,
                    LOCAL_PLAYER_ACTOR_ID,
                )
                for update in game_currency_updates
            )
            commands.extend(
                ServerCommand(
                    MESSAGE_COMMAND,
                    item_received_message(receipt),
                    LOCAL_PLAYER_ACTOR_ID,
                )
                for receipt in receipts
            )
            commands.extend((
                ServerCommand(
                    INVENTORY_INFO_COMMAND,
                    mutation.final,
                    LOCAL_PLAYER_ACTOR_ID,
                ),
                ServerCommand(
                    QUICKBAR_INFO_COMMAND,
                    s.gameplay_quickbar_info,
                    LOCAL_PLAYER_ACTOR_ID,
                ),
                ServerCommand(
                    CURRENCY_CHANGED_COMMAND,
                    mutation.currency,
                    LOCAL_PLAYER_ACTOR_ID,
                ),
            ))
            if wisdom_points is not None:
                commands.extend((
                    ServerCommand(
                        TALENT_CATEGORY_POINTS_INFO_COMMAND,
                        TalentCategoryPointsInfo(0xFF, wisdom_points),
                        LOCAL_PLAYER_ACTOR_ID,
                    ),
                    ServerCommand(
                        TALENT_SELECTION_INFO_COMMAND,
                        CharacterService._client_talent_selection_info(
                            s,
                            TalentSelectionInfo(
                                0, tuple(talent_categories)
                            ),
                        ),
                        LOCAL_PLAYER_ACTOR_ID,
                    ),
                ))
            packet, packet_bits = encode_server_command_batch(
                tuple(commands),
                include_terminator=True,
            )
        except (OSError, ValueError) as exc:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] inventory item action "
                f"{action.item_id}/{action.action} could not open a fixed "
                f"package or mapped chest: {exc}"
            )
            # No loot table: tell the player why nothing happened.
            if isinstance(exc, UnresolvedChestError):
                callback = getattr(self, "system_chat_callback", None)
                if callback is not None and character is not None:
                    callback(character.character_id, UNRESOLVED_CHEST_MESSAGE)
            # The client may optimistically remove a right-clicked chest.
            # Send the authoritative inventory snapshot back when the server
            # rejects the open, so an unsupported/under-level chest is not
            # lost from the visible inventory.
            if inventory is not None:
                try:
                    packet, packet_bits = encode_server_command_batch(
                        (
                            ServerCommand(
                                INVENTORY_INFO_COMMAND,
                                inventory,
                                LOCAL_PLAYER_ACTOR_ID,
                            ),
                        ),
                        include_terminator=True,
                    )
                    s.send_reliable_ordered_split(
                        packet,
                        total_bit_length=packet_bits,
                        track=True,
                        label_prefix="rejected-chest-inventory-resync",
                    )
                except (AttributeError, OSError, ValueError) as resync_exc:
                    print(
                        f"[{GAMEPLAY_SERVICE_NAME}] could not restore "
                        f"inventory after rejected item action: {resync_exc}"
                    )
            return

        with s.flow_lock:
            previous_game_currencies = dict(s.gameplay_game_currencies)
            s.gameplay_currency_state = mutation.currency
            s.gameplay_inventory = mutation.inventory
            s.gameplay_game_currencies = game_currencies
            s.gameplay_next_item_id = receipt_next_item_id
            if wisdom_points is not None:
                s.gameplay_talent_category_points = wisdom_points
        CharacterService._persist_gameplay_session(
            self, s, reason=f'{route_name} opened', flush=True
        )
        deferred_achievement_packets = []
        for currency_id, balance in game_currencies.items():
            gained = int(balance) - int(previous_game_currencies.get(currency_id, 0))
            if gained > 0:
                CharacterService._achievement_feed(
                    self, s, "collectedgamecurrency", (currency_id,), count=gained,
                    deferred_packets=deferred_achievement_packets,
                )
        s.send_reliable_ordered_split(
            packet,
            total_bit_length=packet_bits,
            track=True,
            label_prefix=(
                f'{route_name}-open-{route_name}-open'
            ),
        )
        # Opening an inventory chest grants its contents directly, so an
        # event progress collectible never passes through world pickup's
        # progress hook. Credit those rewards after the chest transaction has
        # committed and its inventory packet has been sent.
        event_catalog = getattr(s, "gameplay_event_catalog", None)
        progress_callback = getattr(
            s, "gameplay_event_progress_callback", None,
        )
        if event_catalog is not None and progress_callback is not None:
            for reward in contents.rewards:
                collectible_id = str(reward.definition.template_id)
                if event_catalog.is_event_collectible(collectible_id):
                    progress_callback(
                        s, collectible_id, max(1, int(reward.amount)),
                    )
            if anniversary_progress_credit is not None:
                collectible_id, amount = anniversary_progress_credit
                progress_callback(s, collectible_id, amount)
        for achievement_packet, achievement_bits, achievement_label in deferred_achievement_packets:
            CharacterService._send_world_loot_state_batch(
                s, achievement_packet, achievement_bits, label=achievement_label
            )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] opened {route_name} "
            f"{route_id!r} from item {action.item_id}; delivered "
            f"{[(reward.definition.template_id, reward.amount) for reward in contents.rewards]} "
            f"(currency_changed={mutation.currency_changed}, "
            f"{len(packet)} bytes/{packet_bits} bits)"
        )

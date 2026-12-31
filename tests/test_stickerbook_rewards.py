"""Collector's Bag rewards: every category pays what its count reaches, once."""

from dataclasses import replace
import sqlite3
import unittest
from unittest.mock import Mock

import pytest

from dso_server.gameplay.player_combat_stats import calculate_player_combat_stats
from dso_server.gameplay.stickerbook_state import (
    collector_effect_definitions, collector_item_rewards, load_sticker_definition,
    reconcile_collector_effects,
)
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.persistence.account_state import _state_from_document, _state_to_document
from dso_server.protocol.gameplay_protocol import (
    AddStickerbookFromInventoryRequest, Message, StatusEffectEntry,
    encode_add_stickerbook_from_inventory,
)
from dso_server.protocol.inventory_codec import InventoryInfo
from dso_server.protocol.player_init_protocol import (
    StickerbookEntry, decode_server_command_batch,
)
from dso_server.services.base import CharacterService
from dso_server.services.character_server import CharacterServer
from dso_server.tests.fixtures.characters import character_server
from dso_server.tests.test_item_set_persistence import initialize as enter_map
from dso_server.tests.test_recipe_progression import initialize
from dso_server.tests.test_rune_progression import add_item, player, saved_state  # noqa: F401 (fixture)


def _database():
    database = sqlite3.connect(f"file:{DEFAULT_STATIC_DB_PATH}?mode=ro", uri=True)
    database.row_factory = sqlite3.Row
    return database


def _live_items(subgroup=None):
    query = "SELECT Id, StickerbookId FROM _Template_StickerbookItem WHERE IsLive<>0"
    return [row["Id"] for row in _database().execute(query)
            if subgroup is None or row["StickerbookId"] == subgroup]


def _authored_rewards():
    """(key, reward, amount) of every item reward a real collection can reach."""
    database = _database()
    live = {}
    for row in database.execute(
            "SELECT StickerbookId FROM _Template_StickerbookItem WHERE IsLive<>0"):
        live[row[0]] = live.get(row[0], 0) + 1
    effects = {row[0] for row in database.execute("SELECT Id FROM _Template_StatusEffect")}
    rewards = []
    for row in database.execute("SELECT Id, StickerbookRewardItems FROM _Template_Stickerbook"):
        for encoded in str(row[1] or "").split(";"):
            fields = [field.strip() for field in encoded.split(":")]
            if len(fields) < 2 or fields[1] in effects:
                continue
            if int(fields[0]) <= live.get(row[0], 0):
                rewards.append((
                    f"{row[0]}:{fields[0]}:{fields[1]}", fields[1],
                    int(fields[2]) if len(fields) > 2 and fields[2] else 1,
                ))
    return rewards


def _own(session, *resources):
    session.gameplay_stickerbook_entries = {
        resource: StickerbookEntry(2, 0, resource) for resource in resources
    }


def _grant(server, session):
    """The item-received messages of one grant, as (amount, item id, template)."""
    session.connected = True
    session.send_reliable_ordered_split = Mock()
    CharacterService._grant_stickerbook_rewards(server, session)
    messages = []
    for call in session.send_reliable_ordered_split.call_args_list:
        commands = decode_server_command_batch(call.args[0], call.kwargs["total_bit_length"])
        messages.extend(command.value for command in commands
                        if isinstance(command.value, Message))
    assert all(message.message_type == 2 for message in messages)
    return [
        (message.arguments[1].uint32_value, message.arguments[2].uint32_value,
         message.arguments[3].string_value if len(message.arguments) > 3 else None)
        for message in messages
    ]


def _stack(session, template):
    return next((item for item in session.gameplay_inventory.items
                 if item.template_id == template), None)


def test_reward_keys_identify_each_reward_once():
    keys = [key for key, _reward, _amount in _authored_rewards()]
    assert len(keys) == 125
    assert len(set(keys)) == len(keys)


def test_every_item_reward_of_every_category_is_paid_once(player):
    server, session, _ = player
    session.gameplay_inventory.storage_size = 2000
    session.gameplay_game_currencies = {}
    _own(session, *_live_items())
    authored = {key: (reward, amount) for key, reward, amount in _authored_rewards()}
    notifications = _grant(server, session)
    assert set(session.gameplay_stickerbook_rewards) == set(authored)
    assert sum(amount for amount, _id, _name in notifications) == sum(
        amount for _reward, amount in authored.values())
    assert _grant(server, session) == []
    session.send_reliable_ordered_split.assert_not_called()


def test_a_reward_arrives_at_its_threshold(player):
    server, session, _ = player
    items = _live_items("sb_costumes_strong_women")
    _own(session, *items[:1])
    assert _grant(server, session) == []
    _own(session, *items[:2])
    (lockpicks,) = _grant(server, session)
    assert lockpicks[0] == 25
    _own(session, *items[:3])
    assert _grant(server, session) == []
    _own(session, *items[:4])
    (boxes,) = _grant(server, session)
    assert boxes[0] == 2
    assert session.gameplay_stickerbook_rewards == (
        "sb_costumes_strong_women:2:lockpick",
        "sb_costumes_strong_women:4:lootbox_gems_d",
    )


def test_the_notification_names_the_item_received(player):
    server, session, _ = player
    _own(session, *_live_items("sb_costumes_strong_women")[:2])
    (lockpicks,) = _grant(server, session)
    assert lockpicks == (25, _stack(session, "lockpick").item_id, "lockpick")


def test_a_currency_reward_is_credited_and_notified_without_an_item(player):
    server, session, _ = player
    before = session.gameplay_currency_state.currency_type
    _own(session, *_live_items("sb_emotes_showing_power"))
    notifications = _grant(server, session)
    assert session.gameplay_currency_state.currency_type == before + 5000
    assert _stack(session, "money_rc") is None
    (andermant,) = [entry for entry in notifications if entry[2] == "money_rc"]
    assert andermant[0] == 5000
    assert andermant[1] not in {item.item_id for item in session.gameplay_inventory.items}
    assert andermant[1] < session.gameplay_next_item_id


def test_status_effect_rewards_are_not_items(player):
    server, session, _ = player
    _own(session, *_live_items("sb_mounts_birds")[:5])
    _grant(server, session)
    assert session.gameplay_stickerbook_rewards == ("sb_mounts_birds:3:e_sar_chest_key",)
    assert [definition.resource_id for definition in collector_effect_definitions(
        DEFAULT_STATIC_DB_PATH, _live_items("sb_mounts_birds")[:5],
    )] == ["sb_mounts_birds_increase_ride_speed"]


def test_a_parent_category_without_items_is_never_reached():
    assert not any(reward.key.startswith("sb_mercenary:") for reward in collector_item_rewards(
        DEFAULT_STATIC_DB_PATH, _live_items()))


def test_a_reward_that_does_not_fit_waits_and_the_rest_is_paid(player):
    server, session, _ = player
    session.gameplay_inventory.storage_size = 0
    session.gameplay_inventory.extra_storage_size = 0
    _own(session, *_live_items("sb_costumes_strong_women"))
    # Lockpicks go to the ingredient bag, which has no slots to run out of.
    assert [entry[0] for entry in _grant(server, session)] == [25]
    assert session.gameplay_stickerbook_rewards == ("sb_costumes_strong_women:2:lockpick",)
    assert _stack(session, "lootbox_gems_d") is None

    session.gameplay_inventory.storage_size = 100
    assert [entry[0] for entry in _grant(server, session)] == [2]
    assert _stack(session, "lootbox_gems_d").amount == 2
    assert _stack(session, "lockpick").amount == 25
    assert len(session.gameplay_stickerbook_rewards) == 2


def test_paid_rewards_survive_a_save(player):
    server, session, _ = player
    _own(session, *_live_items("sb_costumes_strong_women")[:2])
    _grant(server, session)
    saved = saved_state(server, session)
    assert saved.stickerbook_rewards == ("sb_costumes_strong_women:2:lockpick",)
    assert _state_from_document(_state_to_document(saved)).stickerbook_rewards == (
        saved.stickerbook_rewards)


def test_unlocking_a_sticker_pays_the_threshold_it_reaches(player):
    server, session, _ = player
    resource, *rest = _live_items("sb_costumes_strong_women")
    _own(session, rest[0])
    session.connected = True
    session.send_reliable_ordered_split = Mock()
    source_items = _database().execute(
        "SELECT Items FROM _Template_StickerbookItem WHERE Id=?", (resource,),
    ).fetchone()[0].split(";")
    item_id = add_item(session, source_items[0].strip())
    request, _ = encode_add_stickerbook_from_inventory(
        AddStickerbookFromInventoryRequest(item_id))
    server._handle_add_stickerbook_from_inventory(session, request)
    assert session.gameplay_stickerbook_rewards == ("sb_costumes_strong_women:2:lockpick",)
    assert _stack(session, "lockpick").amount == 25


def _effect(resource, instance):
    row = _database().execute(
        "SELECT rowid FROM _Template_StatusEffect WHERE Id=?", (resource,),
    ).fetchone()
    return StatusEffectEntry(
        effect_id=row[0] - 1, instance_id=instance, end_tick=0, tick_interval=25, start_tick=0,
        stack_index=0, total_duration=0, source_level=100, source_actor_id=1, update_timing=False, stacked=False,
        permanent=True, has_details=True,
    )


def _damage(*resources):
    return calculate_player_combat_stats(
        DEFAULT_STATIC_DB_PATH, class_name="warrior", level=50, inventory=InventoryInfo(),
        modifier_sources=tuple(_effect(resource, index + 1)
                               for index, resource in enumerate(resources)),
    ).minimum_damage


def test_the_collector_damage_bonus_counts_alone_and_again_with_a_pet():
    base = _damage()
    assert _damage("sb_pets_increased_damage_01") == pytest.approx(base * 1.02)
    assert _damage("pet_dragon") == base
    assert _damage("pet_dragon", "sb_pets_increased_damage_01") == pytest.approx(base * 1.04)


# Domestic Animals reaches 3 with plain pets. Water and Fairy Beings reach it only
# through an upgraded pet, owned under its rarity tier: a real character's pets.
COLLECTED_PETS = (
    "pet_rabbit", "pet_dog_01", "pet_chicken_white", "pet_jindo_uncommon",
    "pet_turtle_uncommon", "e_sar_pet_kraken", "pet_frogman_epic",
    "pet_pixie_uncommon", "pet_redhair_harpy_uncommon", "pet_harpy_black_10_percent_armor",
)
HEALTH_REWARD = "sb_pets_increased_hitpoints_01"


def test_an_upgraded_pet_counts_for_its_collection():
    assert [effect.resource_id for effect in collector_effect_definitions(
        DEFAULT_STATIC_DB_PATH, COLLECTED_PETS,
    )] == [HEALTH_REWARD] * 3


def test_a_pet_counts_once_whichever_tiers_are_owned():
    assert collector_effect_definitions(
        DEFAULT_STATIC_DB_PATH, ("pet_turtle_uncommon", "pet_frogman", "pet_frogman_epic"),
    ) == ()


def test_an_upgraded_pet_counts_for_item_rewards_too():
    rows = _database().execute(
        "SELECT StickerbookId, Items, RarityUpgradeItems FROM _Template_StickerbookItem "
        "WHERE IsLive<>0 AND COALESCE(RarityUpgradeItems, '') != ''"
    ).fetchall()
    by_subgroup = {}
    for row in rows:
        by_subgroup.setdefault(row["StickerbookId"], []).append(row)
    subgroup, books = next(
        (subgroup, books) for subgroup, books in by_subgroup.items()
        if collector_item_rewards(DEFAULT_STATIC_DB_PATH, _live_items(subgroup))
    )
    tiers = [row["RarityUpgradeItems"].split(":")[0] for row in books]
    bases = [row["Items"].split(";")[0] for row in books]
    assert {reward.key for reward in collector_item_rewards(DEFAULT_STATIC_DB_PATH, tiers)} == {
        reward.key for reward in collector_item_rewards(DEFAULT_STATIC_DB_PATH, bases)}


def _health(*resources):
    return calculate_player_combat_stats(
        DEFAULT_STATIC_DB_PATH, class_name="mage", level=100, inventory=InventoryInfo(),
        modifier_sources=tuple(_effect(resource, index + 1)
                               for index, resource in enumerate(resources)),
    ).maximum_health


def test_three_health_rewards_add_up_to_nine_percent():
    frogman = "pet_jabbax"  # the effect of pet_frogman_epic
    base = _health(frogman)
    assert _health(frogman, HEALTH_REWARD) == pytest.approx(base * 1.03)
    assert _health(frogman, HEALTH_REWARD, HEALTH_REWARD, HEALTH_REWARD) == pytest.approx(base * 1.09)


def test_a_saved_character_gains_the_rewards_it_was_missing():
    def reconcile(owned, effects, instance):
        return reconcile_collector_effects(
            DEFAULT_STATIC_DB_PATH, owned, effects,
            actor_id=1, next_instance_id=instance, server_tick=0,
        )

    saved = reconcile(COLLECTED_PETS[:3], {}, 1)
    assert len(saved.effects) == 1
    entered = reconcile(COLLECTED_PETS, saved.effects, saved.next_instance_id)
    assert len(entered.effects) == 3
    assert len(entered.status_effect.entries) == 2
    assert len({entry.instance_id for entry in entered.effects.values()}) == 3
    # The client keeps each as its own instance and, with this bit clear, ignores stack_index.
    assert not any(entry.stacked for entry in entered.effects.values())


def test_collection_effects_are_permanent():
    (speed,) = collector_effect_definitions(
        DEFAULT_STATIC_DB_PATH, _live_items("sb_mounts_birds")[:5])
    assert speed.duration_ticks == 0


def test_a_save_with_the_one_second_duration_goes_back_to_permanent():
    def reconcile(owned, effects, instance):
        return reconcile_collector_effects(
            DEFAULT_STATIC_DB_PATH, owned, effects,
            actor_id=1, next_instance_id=instance, server_tick=0,
        )

    saved = reconcile(COLLECTED_PETS, {}, 1).effects
    timed = {key: replace(entry, total_duration=25) for key, entry in saved.items()}
    restored = reconcile(COLLECTED_PETS, timed, 100).effects
    assert len(restored) == 3
    assert {entry.total_duration for entry in restored.values()} == {0}


@pytest.fixture
def fighter(monkeypatch):
    """A new character on a map, with a live combat health pool."""
    case = unittest.TestCase()
    try:
        server = character_server(case)
        monkeypatch.setattr(CharacterServer, "_send_world_loot_state_batch", Mock())
        session, _ = enter_map(server)
        session.send_reliable_ordered_split = Mock()
        session.gameplay_spawn_position = (0.0, 0.0, 0.0)
        CharacterService._refresh_player_combat_vitals(session)
        yield server, session
    finally:
        case.doCleanups()


def _unlock(server, session, template):
    item_id = add_item(session, template)
    request, _ = encode_add_stickerbook_from_inventory(AddStickerbookFromInventoryRequest(item_id))
    server._handle_add_stickerbook_from_inventory(session, request)


def _pool_maximum(session):
    return session.gameplay_combat_state.player_health[int(session.gameplay_remote_actor_id)][1]


def _earned_maximum(session):
    return calculate_player_combat_stats(
        DEFAULT_STATIC_DB_PATH, cache_owner=session, class_name="mage",
        level=session.gameplay_character.level, inventory=session.gameplay_inventory,
        modifier_sources=CharacterService._active_skill_modifier_sources(session),
    ).maximum_health


def test_pets_collected_one_at_a_time_raise_the_health_pool_at_once(fighter):
    # A collection gathered in play, not filled offline by the CMS: before, the
    # pool kept its login maximum and the bonuses only arrived at relog.
    server, session = fighter
    base = _pool_maximum(session)
    _unlock(server, session, "pet_rabbit")
    CharacterService._toggle_switchable_sticker(
        server, session, load_sticker_definition(DEFAULT_STATIC_DB_PATH, "pet_rabbit"))
    with_pet = _pool_maximum(session)
    assert with_pet > base
    assert with_pet == _earned_maximum(session)
    _unlock(server, session, "pet_dog_01")
    _unlock(server, session, "pet_chicken_white")  # the third Domestic Animal: +3% health
    assert _pool_maximum(session) > with_pet
    assert _pool_maximum(session) == _earned_maximum(session)


def test_a_soul_collected_while_another_is_out_raises_the_health_pool(fighter):
    server, session = fighter
    _unlock(server, session, "item_mercenary_shadow_stalker")
    CharacterService._activate_mercenary(
        server, session,
        load_sticker_definition(DEFAULT_STATIC_DB_PATH, "item_mercenary_shadow_stalker"),
        source="test",
    )
    one_soul = _pool_maximum(session)
    _unlock(server, session, "item_mercenary_ancient_watcher")  # sb_souls_increased_02
    assert _pool_maximum(session) > one_soul
    assert _pool_maximum(session) == _earned_maximum(session)

def test_saved_collector_effects_are_rebased_to_the_new_server_clock():
    def reconcile(owned, effects, instance, tick=0):
        return reconcile_collector_effects(
            DEFAULT_STATIC_DB_PATH, owned, effects,
            actor_id=1, next_instance_id=instance, server_tick=tick,
        )

    saved = reconcile(COLLECTED_PETS, {}, 1).effects
    # A long-running map recorded the tick its buffs were unlocked on.
    stale = {
        key: replace(entry, start_tick=5_000_000)
        for key, entry in saved.items()
    }
    restored = reconcile(COLLECTED_PETS, stale, 100)
    assert {entry.start_tick for entry in restored.effects.values()} == {0}
    assert set(restored.effects) == set(stale)
    # Retained instances need no client-side ADD: the initialization snapshot
    # carries the rebased entry instead.
    assert restored.status_effect is None


def test_a_restart_restores_live_collector_effects_on_the_new_clock(player):
    server, session, _ = player
    owned = {resource: StickerbookEntry(2, 0, resource) for resource in COLLECTED_PETS}
    session.gameplay_stickerbook_entries = owned
    live = reconcile_collector_effects(
        DEFAULT_STATIC_DB_PATH, set(owned), {},
        actor_id=1, next_instance_id=session.gameplay_next_status_effect_instance_id,
        server_tick=5_000_000,
    )
    session.gameplay_persistent_status_effects = live.effects
    session.gameplay_next_status_effect_instance_id = live.next_instance_id
    assert {entry.start_tick for entry in live.effects.values()} == {5_000_000}

    server._persist_gameplay_session(session, reason="collector restart", flush=True)
    saved = server.account_store.get(session.gameplay_character.character_id)
    server.account_store.put(
        _state_from_document(_state_to_document(saved)), flush=True,
    )
    restored = initialize(server, 47943)
    collector_ids = {
        definition.wire_id for definition in collector_effect_definitions(
            DEFAULT_STATIC_DB_PATH, set(owned),
        )
    }
    effects = [
        entry for entry in restored.gameplay_persistent_status_effects.values()
        if entry.effect_id in collector_ids
    ]
    assert len(effects) == 3
    assert {entry.start_tick for entry in effects} == {0}


def _first_upgradeable_pet():
    from dso_server.gameplay.stickerbook_state import load_sticker_upgrade

    database = _database()
    for row in database.execute(
        "SELECT Items, RarityUpgradeItems FROM _Template_StickerbookItem "
        "WHERE IsLive<>0 AND COALESCE(RarityUpgradeItems, '') != ''"
    ):
        base_id = row["Items"].split(";")[0].strip()
        upgrade = load_sticker_upgrade(DEFAULT_STATIC_DB_PATH, base_id)
        if upgrade is None or upgrade.cost <= 0:
            continue
        target_def = load_sticker_definition(
            DEFAULT_STATIC_DB_PATH, upgrade.target_resource_id
        )
        if target_def is not None and target_def.kind == "pet":
            return base_id, upgrade, target_def
    raise AssertionError("no upgradeable pet found in static.db4")


def test_pet_upgrade_consumes_higher_tier_inventory_copy_without_charging():
    from dso_server.protocol.gameplay_protocol import (
        UpgradeStickerbookItemRequest,
        encode_upgrade_stickerbook_item,
    )
    from dso_server.protocol.player_init_protocol import (
        GAME_CURRENCY_CHANGED_COMMAND,
        INVENTORY_INFO_COMMAND,
        STICKERBOOK_ITEM_INFO_COMMAND,
    )

    base_id, upgrade, target_def = _first_upgradeable_pet()
    case = unittest.TestCase()
    server = character_server(case)
    session = initialize(server, 47950)
    session.gameplay_stickerbook_entries = {
        base_id: StickerbookEntry(2, 0, base_id)
    }
    session.gameplay_game_currencies = {"currency_stickerbook_upgrade": 0}
    item_id = add_item(session, target_def.resource_id)
    sent_commands = []
    orig_send = CharacterService._send_stickerbook_commands
    CharacterService._send_stickerbook_commands = staticmethod(
        lambda s, cmds, *, label: sent_commands.extend(c.command_id for c in cmds)
    )
    try:
        payload, _bits = encode_upgrade_stickerbook_item(
            UpgradeStickerbookItemRequest(base_id)
        )
        server._handle_upgrade_stickerbook_item(session, payload)
    finally:
        CharacterService._send_stickerbook_commands = orig_send
        case.doCleanups()

    assert target_def.resource_id in session.gameplay_stickerbook_entries
    assert base_id not in session.gameplay_stickerbook_entries
    assert session.gameplay_game_currencies["currency_stickerbook_upgrade"] == 0
    assert all(i.item_id != item_id for i in session.gameplay_inventory.items)
    assert sent_commands == [
        INVENTORY_INFO_COMMAND,
        INVENTORY_INFO_COMMAND,
        STICKERBOOK_ITEM_INFO_COMMAND,
    ]
    assert GAME_CURRENCY_CHANGED_COMMAND not in sent_commands


def test_pet_upgrade_insufficient_crescerite_without_inventory_copy_refuses_cleanly():
    from dso_server.protocol.gameplay_protocol import (
        UpgradeStickerbookItemRequest,
        encode_upgrade_stickerbook_item,
    )

    base_id, upgrade, _target_def = _first_upgradeable_pet()
    case = unittest.TestCase()
    server = character_server(case)
    session = initialize(server, 47951)
    session.gameplay_stickerbook_entries = {
        base_id: StickerbookEntry(2, 0, base_id)
    }
    session.gameplay_game_currencies = {"currency_stickerbook_upgrade": upgrade.cost - 1}
    sent_commands = []
    orig_send = CharacterService._send_stickerbook_commands
    CharacterService._send_stickerbook_commands = staticmethod(
        lambda s, cmds, *, label: sent_commands.extend(c.command_id for c in cmds)
    )
    try:
        payload, _bits = encode_upgrade_stickerbook_item(
            UpgradeStickerbookItemRequest(base_id)
        )
        server._handle_upgrade_stickerbook_item(session, payload)
    finally:
        CharacterService._send_stickerbook_commands = orig_send
        case.doCleanups()

    assert base_id in session.gameplay_stickerbook_entries
    assert upgrade.target_resource_id not in session.gameplay_stickerbook_entries
    assert session.gameplay_game_currencies["currency_stickerbook_upgrade"] == upgrade.cost - 1
    assert sent_commands == []


def test_pet_cage_melts_pet_and_grants_altered_crescerite():
    from dso_server.protocol.gameplay_protocol import (
        InventoryItemAction,
        encode_inventory_item_action,
    )
    from dso_server.protocol.player_init_protocol import (
        GAME_CURRENCY_CHANGED_COMMAND,
        INVENTORY_INFO_COMMAND,
    )

    case = unittest.TestCase()
    server = character_server(case)
    session = initialize(server, 47952)
    session.gameplay_game_currencies = {"currency_stickerbook_upgrade": 10}
    cage_id = add_item(session, "pet_melt_tool", amount=6)
    pet_id = add_item(session, "e_bos_01_pet_heredur_rare", amount=1)
    sent_batches = []
    orig_send = CharacterService._send_world_loot_state_batch
    CharacterService._send_world_loot_state_batch = staticmethod(
        lambda s, packet, bits, *, label: sent_batches.append((packet, bits, label))
    )
    try:
        payload, bits = encode_inventory_item_action(
            InventoryItemAction(cage_id, 0x211, 0, pet_id, 0)
        )
        session.current_message_bit_length = bits
        server._handle_inventory_item_action(session, payload)
    finally:
        CharacterService._send_world_loot_state_batch = orig_send
        case.doCleanups()

    # Pet consumed, 1 cage consumed (6 -> 5), +5 Altered Crescerite (10 -> 15).
    assert all(i.item_id != pet_id for i in session.gameplay_inventory.items)
    cage = next(i for i in session.gameplay_inventory.items if i.item_id == cage_id)
    assert cage.amount == 5
    assert session.gameplay_game_currencies["currency_stickerbook_upgrade"] == 15
    assert len(sent_batches) == 1
    packet, bits, label = sent_batches[0]
    assert label == "pet-melted"
    commands = decode_server_command_batch(packet, bits)
    assert [c.command_id for c in commands] == [
        INVENTORY_INFO_COMMAND,
        GAME_CURRENCY_CHANGED_COMMAND,
    ]

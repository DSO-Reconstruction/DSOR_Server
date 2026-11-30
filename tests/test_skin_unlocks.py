"""Retail skin unlocks: ItemCustomizationUpdate, collected mode, skin consumables."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.character_selection import BitReader, BitWriter
from dso_server.protocol.inventory_codec import InventoryInfo, ItemInfo
from dso_server.protocol.item_customization_protocol import (
    ItemCustomizationChange, decode_item_customization_changes,
)
from dso_server.protocol.player_init_protocol import (
    CurrencyChanged, ITEM_CUSTOMIZATION_UPDATE_COMMAND, ItemCustomizationUpdate,
    ServerCommand, decode_server_command_batch, encode_server_command_batch,
)
from dso_server.runtime.transport import Session
from dso_server.services import skin_unlock_items
from dso_server.services.character_server import CharacterServer

FIXTURE = json.loads(
    (Path(__file__).parent / 'fixtures/item_customization_retail.json').read_text())
WALLET = CurrencyChanged(100_000, 100_000_000, (0, 0, 0), 0, False)
CONSUMABLE = 'skin_mage_unique_2h_staff_corruption_set_FX'
CONSUMABLE_SKIN = 'mage_unique_2h_staff_corruption_set_FX'


@pytest.fixture
def collected(monkeypatch):
    monkeypatch.setenv('DSO_SKIN_UNLOCKS', 'collected')


def server():
    value = object.__new__(CharacterServer)
    value.static_database_path = DEFAULT_STATIC_DB_PATH
    return value


def session(items, equipment=None, unlocked=()):
    value = Session(('127.0.0.1', 40992), Mock())
    value.gameplay_mode = True
    value.gameplay_initialization_sent = True
    value.gameplay_inventory = InventoryInfo(
        items=list(items), equipment_slots=dict(equipment or {}),
        storage_slots={item.item_id: index for index, item in enumerate(items)
                       if item.item_id not in (equipment or {})},
    )
    value.gameplay_next_item_id = 1_000_000
    value.gameplay_currency_state = WALLET
    value.gameplay_character = SimpleNamespace(class_id=1, level=100)
    value.gameplay_unlocked_skins = set(unlocked)
    value.gameplay_presence_callback = Mock()
    return value


def decoded(send):
    """Batches this module can decode (item packets use another codec)."""
    batches = []
    for call in send.call_args_list:
        try:
            batches.append(decode_server_command_batch(*call.args[1:3]))
        except ValueError:
            pass
    return batches


def test_item_customization_update_is_a_presence_bool_and_the_skin_atom():
    writer = BitWriter()
    writer.write_bool(True)
    writer.write_string('all_helmet_fullmoon')
    expected = writer.finish()
    packet, bits = encode_server_command_batch((
        ServerCommand(ITEM_CUSTOMIZATION_UPDATE_COMMAND,
                      ItemCustomizationUpdate('all_helmet_fullmoon'), 1),
    ))
    (command,) = decode_server_command_batch(packet, bits)
    assert ITEM_CUSTOMIZATION_UPDATE_COMMAND == 0x0141
    assert command.command_id == ITEM_CUSTOMIZATION_UPDATE_COMMAND
    assert command.value == ItemCustomizationUpdate('all_helmet_fullmoon')
    reader = BitReader(expected[0])
    assert reader.read_bool() and reader.read_string() == 'all_helmet_fullmoon'


def test_default_mode_offers_every_class_skin():
    s = session(())
    offered = skin_unlock_items.offered_customizations(server(), s, 'mage')
    assert len(offered) > 400


def test_collected_mode_offers_only_owned_and_held_looks(collected):
    helmet = ItemInfo(100, template_id='mage_base_helmet_crafted', item_level=100)
    s = session((helmet,), {100: (0,)}, unlocked={'all_helmet_fullmoon'})
    offered = {entry.item_id for entry in
               skin_unlock_items.offered_customizations(server(), s, 'mage')}
    assert 'all_helmet_fullmoon' in offered
    assert 'mage_basic_helmet_01' in offered
    assert 'all_helmet_pestmask' not in offered
    assert len(offered) < 10


def test_collected_mode_refuses_a_locked_skin_without_a_price(collected):
    helmet = ItemInfo(100, template_id='mage_base_helmet_crafted', item_level=100)
    s = session((helmet,), {100: (0,)})
    change = ItemCustomizationChange(0, 'mage_unique_helmet_skin_package_01', '', '', '', '', '')
    with pytest.raises(ValueError, match='not unlocked'):
        skin_unlock_items.validate_skin_requests(server(), s, (change,))
    priced = ItemCustomizationChange(0, 'all_helmet_fullmoon', '', '', '', '', '')
    assert skin_unlock_items.validate_skin_requests(server(), s, (priced,)) == {
        'all_helmet_fullmoon'}


def test_default_mode_does_not_restrict_skins():
    s = session(())
    change = ItemCustomizationChange(0, 'mage_unique_helmet_skin_package_01', '', '', '', '', '')
    assert skin_unlock_items.validate_skin_requests(server(), s, (change,)) == frozenset()


def test_buying_a_locked_skin_collects_it_and_announces_it(collected):
    data = FIXTURE['exchanges'][2]
    request = bytes.fromhex(data['request'])
    changes = decode_item_customization_changes(request)
    assert changes[0].apply_skin == CONSUMABLE_SKIN
    staff = ItemInfo(100, template_id='unique_mage_2h_staff2h_watergrave', item_level=100)
    staff.equipment_skin = 'mage_unique_2h_staff_watergrave'
    s = session((staff,), {100: (5, 6)})
    srv = server()
    srv._achievement_feed = Mock(return_value=())
    with patch.object(CharacterServer, '_request_account_save'), \
         patch.object(CharacterServer, '_send_world_loot_state_batch') as send:
        srv._on_char_op(s, request)
    assert CONSUMABLE_SKIN in s.gameplay_unlocked_skins
    assert s.gameplay_currency_state.andermant == WALLET.andermant - 799
    updates = [command.value for batch in decoded(send) for command in batch
               if command.command_id == ITEM_CUSTOMIZATION_UPDATE_COMMAND]
    assert updates == [ItemCustomizationUpdate(CONSUMABLE_SKIN)]


def test_skin_consumable_unlocks_its_skin_once():
    first = ItemInfo(200, template_id=CONSUMABLE)
    second = ItemInfo(201, template_id=CONSUMABLE)
    s = session((first, second))
    srv = server()
    srv._achievement_feed = Mock(return_value=())
    with patch.object(CharacterServer, '_request_account_save') as save, \
         patch.object(CharacterServer, '_send_world_loot_state_batch') as send:
        assert skin_unlock_items.handle_skin_consumable_use(srv, s, 200)
        assert CONSUMABLE_SKIN in s.gameplay_unlocked_skins
        assert [item.item_id for item in s.gameplay_inventory.items] == [201]
        srv._achievement_feed.assert_called_once_with(s, 'unlockskin', (), progress=1)
        save.assert_called_once()
        sent = [decode_server_command_batch(*call.args[1:3]) for call in send.call_args_list]
        assert [command.value for command in sent[-1]] == [
            ItemCustomizationUpdate(CONSUMABLE_SKIN)]
        # Already unlocked: refused, nothing consumed or sent.
        send.reset_mock()
        assert skin_unlock_items.handle_skin_consumable_use(srv, s, 201)
        assert [item.item_id for item in s.gameplay_inventory.items] == [201]
        send.assert_not_called()


def test_skin_consumable_for_another_class_is_not_consumed():
    item = ItemInfo(300, template_id='skin_dwarf_unique_2h_rifle_corruption_set_FX')
    s = session((item,))
    with patch.object(CharacterServer, '_send_world_loot_state_batch') as send:
        assert skin_unlock_items.handle_skin_consumable_use(server(), s, 300)
    assert [value.item_id for value in s.gameplay_inventory.items] == [300]
    assert not s.gameplay_unlocked_skins
    send.assert_not_called()


def test_other_items_fall_through():
    item = ItemInfo(400, template_id='mage_base_helmet_crafted')
    s = session((item,))
    assert not skin_unlock_items.handle_skin_consumable_use(server(), s, 400)

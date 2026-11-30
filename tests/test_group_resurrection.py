"""QuickResurrectGroupMember: Spiritstone revives a dead member of the group."""

from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from dso_server.protocol.inventory_codec import InventoryInfo, ItemInfo
from dso_server.protocol.respawn_protocol import (
    QUICK_RESURRECT_GROUP_MEMBER_COMMAND, decode_quick_resurrect_group_member,
)
from dso_server.services.character_server import CharacterServer
from dso_server.services.group_resurrection import resurrection_items
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.tests import test_player_respawn as respawn_tests
from dso_server.tests.test_pvp_matchmaking import _session

SPIRITSTONE = "misc_resurrect_partymember_01"


def request(actor_id):
    return (b"\x8b" + QUICK_RESURRECT_GROUP_MEMBER_COMMAND.to_bytes(2, "little")
            + int(actor_id).to_bytes(4, "little"))


class QuickResurrectProtocolTests(unittest.TestCase):
    def test_request_is_the_command_id_and_one_actor_id(self):
        self.assertEqual(QUICK_RESURRECT_GROUP_MEMBER_COMMAND, 0x0123)
        self.assertEqual(decode_quick_resurrect_group_member(request(0x10001)), 0x10001)
        for bad in (request(1)[:-1], request(1) + b"\x00", b"\x8b\x62\x00\x01\x00\x00\x00"):
            with self.assertRaises(ValueError):
                decode_quick_resurrect_group_member(bad)

    def test_the_spiritstone_restores_eighty_percent(self):
        self.assertEqual(resurrection_items(DEFAULT_STATIC_DB_PATH), {SPIRITSTONE: 0.8})


class QuickResurrectServiceTests(unittest.TestCase):
    def setUp(self):
        # Imported as a module so pytest does not collect its tests here too.
        base = respawn_tests.RespawnServiceTests(methodName="request")
        base.setUp()
        self.addCleanup(base.doCleanups)
        self.base = base
        self.server = base.server
        self.target = base.session
        # The shared respawn fixture predates the soul pool (Soulweaver).
        self.target.gameplay_combat_state.player_soul_resource = {
            1: [0.0, 0.0], 65537: [0.0, 0.0]}
        self.rescuer = r = _session(50002, 2, "Rescuer")
        r.gameplay_map = self.target.gameplay_map
        stones = ItemInfo(900, template_id=SPIRITSTONE, amount=3)
        r.gameplay_inventory = InventoryInfo(items=[stones], storage_slots={900: 0})
        r.gameplay_next_item_id = 1000
        r.gameplay_combat_state = SimpleNamespace(
            lock=RLock(), player_actor_id=1, player_health={1: [3000, 4200]})
        self.groups = {1: SimpleNamespace(group_id=5), 2: SimpleNamespace(group_id=5)}
        self.server.social_store = SimpleNamespace(group_for=lambda cid: self.groups.get(cid))
        self.server._active_gameplay_sessions = lambda **_: (self.rescuer, self.target)
        for name in ("_send_world_loot_state_batch", "_request_account_save"):
            patcher = patch.object(CharacterServer, name)
            self.base.mocks[name] = patcher.start()
            self.addCleanup(patcher.stop)

    def resurrect(self, actor_id=None):
        actor_id = self.target.gameplay_remote_actor_id if actor_id is None else actor_id
        self.server._on_char_op(self.rescuer, request(actor_id))

    def stones(self):
        items = self.rescuer.gameplay_inventory.items
        return sum(int(item.amount) for item in items if item.template_id == SPIRITSTONE)

    def test_revives_the_member_for_free_at_eighty_percent_and_uses_one_stone(self):
        t = self.target
        before = t.gameplay_last_move.relative_position
        self.resurrect()
        self.assertEqual(t.gameplay_combat_state.player_health[1][0], 3360)
        self.assertEqual(t.gameplay_inventory.health_points, 3360)
        self.assertEqual(t.gameplay_currency_state.currency_type, 1000)
        self.assertEqual(t.gameplay_last_move.relative_position, before)
        self.assertFalse(t.gameplay_death_pending)
        self.assertIn(0x6D, t.recorder.ids())
        self.assertEqual(self.stones(), 2)
        self.base.mocks["_send_world_loot_state_batch"].assert_called_once()
        # The member is alive now: a second request changes nothing.
        self.resurrect()
        self.assertEqual(self.stones(), 2)

    def test_without_a_stone_nothing_happens(self):
        self.rescuer.gameplay_inventory = InventoryInfo()
        self.resurrect()
        self.assertEqual(self.target.gameplay_combat_state.player_health[1][0], 0)
        self.assertNotIn(0x6D, self.target.recorder.ids())

    def test_other_group_unknown_actor_or_dead_rescuer_are_refused(self):
        self.groups[1] = SimpleNamespace(group_id=6)
        self.resurrect()
        self.groups[1] = SimpleNamespace(group_id=5)
        self.resurrect(actor_id=0x12345)
        self.rescuer.gameplay_combat_state.player_health[1][0] = 0
        self.resurrect()
        self.assertEqual(self.target.gameplay_combat_state.player_health[1][0], 0)
        self.assertEqual(self.stones(), 3)

    def test_another_instance_is_refused(self):
        self.rescuer.gameplay_map = "a0200_kingscity"
        self.resurrect()
        self.assertEqual(self.target.gameplay_combat_state.player_health[1][0], 0)
        self.assertEqual(self.stones(), 3)


if __name__ == "__main__":
    unittest.main()

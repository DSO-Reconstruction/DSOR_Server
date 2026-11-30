"""Quick resurrection of a dead group member with a Spiritstone.

Evidence (release261_222 client, ``dro_client64.exe``):

* ``QuickResurrectGroupMemberCommand`` (291, ``0x0123``) carries one remote
  actor id (``protocol/respawn_protocol.py``); the group frame fills it via
  ``Messaging::QuickResurrectGroupMember::SetTargetActorId``.
* ``misc_resurrect_partymember_01`` ("Spiritstone / Soulstone") is the only
  ``_Template_Item`` row with ``ItemCategory='ResurrectionItem'``; its effect
  is ``HealthRestoreInstant`` with ``StatusEffectValue0`` 80 (percent).

CONTRACT: a living player in a group may resurrect a dead member of the same
group standing in the same map instance. One resurrection item is consumed
from the rescuer's bags; the member revives on the spot, free of the respawn
price, with the item's share of maximum health, through the same revival path
as the death dialog's "same spot" option (``_perform_respawn``). Anything else
(no item, not grouped, other instance, target alive, rescuer dead) is
refused without consuming the item.
"""

from __future__ import annotations

from contextlib import closing
from functools import lru_cache
import sqlite3

from dso_server.protocol.gameplay_commands import LOCAL_PLAYER_ACTOR_ID
from dso_server.protocol.inventory_economy_protocol import InventoryMutationBuilder
from dso_server.protocol.player_init_protocol import (
    INVENTORY_INFO_COMMAND, ServerCommand, encode_server_command_batch,
)
from dso_server.protocol.respawn_protocol import (
    RespawnRequest, decode_quick_resurrect_group_member,
)
from dso_server.runtime import resident_content
from dso_server.services.base import CharacterService

RESURRECTION_ITEM_CATEGORY = "ResurrectionItem"


@lru_cache(maxsize=4)
def _resurrection_items(path: str) -> dict[str, float]:
    """template id -> share of maximum health restored (0..1)."""

    uri = resident_content.resolved(path).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as database:
        rows = database.execute(
            "SELECT Id, COALESCE(StatusEffectValue0, 0) FROM _Template_Item "
            "WHERE ItemCategory=?",
            (RESURRECTION_ITEM_CATEGORY,),
        ).fetchall()
    return {
        str(template): (float(percent) / 100.0 if float(percent) > 0 else 1.0)
        for template, percent in rows
    }


def resurrection_items(database_path) -> dict[str, float]:
    return _resurrection_items(str(database_path))


def _actor_health(session) -> int | None:
    combat = getattr(session, "gameplay_combat_state", None)
    if combat is None:
        return None
    actor_id = CharacterService._respawn_actor_id(session)
    with combat.lock:
        pool = combat.player_health.get(actor_id)
        return None if pool is None else int(pool[0])


def _group_id(server, character_id: int):
    store = getattr(server, "social_store", None)
    group = store.group_for(int(character_id)) if store is not None else None
    return None if group is None else int(group.group_id)


def find_dead_group_member(server, rescuer, target_actor_id: int):
    """The rescuer's dead group member with this remote actor id, or None."""

    character = getattr(rescuer, "gameplay_character", None)
    if character is None:
        return None
    group_id = _group_id(server, character.character_id)
    if group_id is None:
        return None
    instance = CharacterService._gameplay_instance_key(rescuer)
    for peer in server._active_gameplay_sessions():
        if peer is rescuer or getattr(peer, "gameplay_character", None) is None:
            continue
        if int(getattr(peer, "gameplay_remote_actor_id", 0) or 0) != int(target_actor_id):
            continue
        if CharacterService._gameplay_instance_key(peer) != instance:
            return None
        if _group_id(server, peer.gameplay_character.character_id) != group_id:
            return None
        health = _actor_health(peer)
        return peer if health is not None and health <= 0 else None
    return None


def handle_quick_resurrect_group_member(server, rescuer, payload: bytes) -> bool:
    """Resurrect a dead group member; True when the member was revived."""

    try:
        target_actor_id = decode_quick_resurrect_group_member(payload)
    except ValueError as exc:
        print(f"[resurrect] rejected QuickResurrectGroupMember: {exc}")
        return False
    rescuer_health = _actor_health(rescuer)
    if rescuer_health is None or rescuer_health <= 0:
        print("[resurrect] refused: the rescuer is not alive")
        return False
    target = find_dead_group_member(server, rescuer, target_actor_id)
    if target is None:
        print(f"[resurrect] refused: actor {target_actor_id} is not a dead group member here")
        return False
    items = resurrection_items(server.static_database_path)
    with rescuer.flow_lock:
        inventory = rescuer.gameplay_inventory
        item = next(
            (value for value in (inventory.items if inventory is not None else ())
             if str(value.template_id) in items),
            None,
        )
    if item is None:
        print("[resurrect] refused: no resurrection item in the bags")
        return False
    revived = CharacterService._perform_respawn(
        server, target, RespawnRequest(same_spot=True), free=True,
        health_fraction=items[str(item.template_id)],
    )
    if not revived:
        return False
    with rescuer.flow_lock:
        inventory = rescuer.gameplay_inventory
        if inventory is None or not any(
                int(value.item_id) == int(item.item_id) for value in inventory.items):
            return True
        builder = InventoryMutationBuilder(inventory, rescuer.gameplay_next_item_id)
        builder.consume(item.item_id, 1)
        mutation = builder.finish()
        rescuer.gameplay_inventory = mutation.inventory
        rescuer.gameplay_next_item_id = mutation.next_item_id
        packet, bits = encode_server_command_batch((
            ServerCommand(INVENTORY_INFO_COMMAND, mutation.delta, LOCAL_PLAYER_ACTOR_ID),
            ServerCommand(INVENTORY_INFO_COMMAND, mutation.final, LOCAL_PLAYER_ACTOR_ID),
        ), include_terminator=True)
    CharacterService._send_world_loot_state_batch(
        rescuer, packet, bits, label="resurrection-item-used")
    CharacterService._request_account_save(rescuer, "resurrection item used", flush=True)
    print(
        f"[resurrect] {rescuer.gameplay_character.name!r} revived "
        f"{target.gameplay_character.name!r} with {item.template_id!r}"
    )
    return True


__all__ = [
    "find_dead_group_member", "handle_quick_resurrect_group_member",
    "resurrection_items",
]

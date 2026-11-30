"""Retail skin unlocks: the collected set, live unlocks and skin consumables.

Evidence (release261_222 client, ``dro_client64.exe``):

* ``ItemCustomizationUpdateCommand`` (321) carries one ``Ptr<ItemCustomization>``:
  serializer ``0x140988e40`` / decoder ``0x1409823e4`` hand +0x20 to
  ``0x140a9ff60`` / ``0x140a9fda8``, which write a presence bool and the skin
  atom (``protocol/player_init_protocol.py`` ``ItemCustomizationUpdate``).
* ``ClientGameWorld::HandleItemCustomizationUpdateCommand`` (``0x1401d00a0``)
  adds the skin to the local player's customization set when it is missing
  and, for players above level 9, asks the UI for the skin-unlocked toast.
* ``_Template_Item`` rows with ``ItemCategory='SkinConsumable'`` (683 rows)
  name the skin they unlock in ``EquipmentSkinId``. The client's own
  ``skinAlreadyUnlocked`` text (gui.window) covers a skin that is already
  owned; the server then refuses without consuming the item.

``DSO_SKIN_UNLOCKS=collected`` turns on retail behaviour: the Customization
window lists only collected skins, a newly collected look arrives live, and
an apply request may name only an owned skin or a skin with an authored
Andermant price (``ApplyPriceRC``), which buys it. The default ``all`` keeps
every class skin free; skin consumables still add to the collection there,
so ``UnlockSkin`` achievements progress the same way in both modes.
"""

from __future__ import annotations

from contextlib import closing
import sqlite3
from typing import Iterable

from dso_server.gameplay.skin_collection import held_skins, load_skin_catalog
from dso_server.gameplay.skin_unlocks import (
    collected_skins_only, load_skin_unlock_customizations,
)
from dso_server.protocol.character_selection import CLASS_NAMES
from dso_server.protocol.gameplay_commands import LOCAL_PLAYER_ACTOR_ID
from dso_server.protocol.inventory_economy_protocol import InventoryMutationBuilder
from dso_server.protocol.item_customization_protocol import CUSTOMIZATION_SLOTS
from dso_server.protocol.player_init_protocol import (
    INVENTORY_INFO_COMMAND, ITEM_CUSTOMIZATION_UPDATE_COMMAND,
    ItemCustomization, ItemCustomizationUpdate, ServerCommand,
    encode_server_command_batch,
)
from dso_server.runtime import resident_content
from dso_server.services.base import CharacterService


def _class_name(session) -> str:
    character = getattr(session, "gameplay_character", None)
    if character is None:
        return ""
    return CLASS_NAMES.get(int(getattr(character, "class_id", 0)), "")


def owned_skins(server, session) -> frozenset[str]:
    """Persisted collection plus the looks of everything currently held.

    Call under the session's flow lock.
    """

    owned = set(getattr(session, "gameplay_unlocked_skins", None) or ())
    inventory = getattr(session, "gameplay_inventory", None)
    if inventory is not None:
        try:
            catalog = load_skin_catalog(server.static_database_path)
        except (OSError, sqlite3.Error):
            catalog = None
        if catalog is not None:
            owned |= held_skins(catalog, tuple(inventory.items), _class_name(session))
    return frozenset(str(skin) for skin in owned if str(skin))


def offered_customizations(
    server, session, class_name: str,
) -> tuple[ItemCustomization, ...]:
    """The Customization window's skin list for the configured mode."""

    owned = owned_skins(server, session) if collected_skins_only() else None
    return load_skin_unlock_customizations(
        server.static_database_path, class_name=class_name, owned=owned,
    )


def skin_unlock_commands(skins: Iterable[str]) -> tuple[ServerCommand, ...]:
    return tuple(
        ServerCommand(
            ITEM_CUSTOMIZATION_UPDATE_COMMAND,
            ItemCustomizationUpdate(str(skin)),
            LOCAL_PLAYER_ACTOR_ID,
        )
        for skin in sorted({str(skin) for skin in skins if str(skin)})
    )


def send_skin_unlocks(session, skins: Iterable[str], *, label: str) -> None:
    """Announce newly collected skins to an initialized client."""

    commands = skin_unlock_commands(skins)
    if not commands or not getattr(session, "gameplay_initialization_sent", False):
        return
    packet, bits = encode_server_command_batch(commands, include_terminator=True)
    CharacterService._send_world_loot_state_batch(session, packet, bits, label=label)


def _skin_rows(database_path, skin_ids: Iterable[str]) -> dict[str, sqlite3.Row]:
    ids = sorted({str(skin) for skin in skin_ids if str(skin)})
    if not ids:
        return {}
    uri = resident_content.resolved(database_path).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as database:
        database.row_factory = sqlite3.Row
        rows = database.execute(
            "SELECT Id, CharClass, Visible, ApplyPriceRC FROM _Template_EquipmentSkin "
            f"WHERE Id IN ({','.join('?' * len(ids))})",
            ids,
        ).fetchall()
    return {str(row["Id"]): row for row in rows}


def skin_consumable_target(database_path, template_id: str) -> str | None:
    """The skin a ``SkinConsumable`` template unlocks, or None."""

    uri = resident_content.resolved(database_path).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as database:
        row = database.execute(
            "SELECT ItemCategory, COALESCE(EquipmentSkinId, '') FROM _Template_Item "
            "WHERE Id=?",
            (str(template_id),),
        ).fetchone()
    if row is None or str(row[0]) != "SkinConsumable" or not str(row[1]):
        return None
    return str(row[1])


def _skin_fits_class(row, class_name: str) -> bool:
    classes = {
        token.strip().casefold()
        for token in str(row["CharClass"] or "").split(";") if token.strip()
    }
    return bool(class_name) and class_name.casefold() in classes


def validate_skin_requests(server, session, changes) -> frozenset[str]:
    """Enforce ownership for ``collected`` mode; return the skins being bought.

    Call under the session's flow lock, before pricing. An owned skin or the
    item's current look applies as before. A locked skin with an authored
    Andermant price is a purchase: ``apply_item_customizations`` charges that
    price and the caller adds the skin to the collection afterwards. Any other
    locked skin is refused. In ``all`` mode nothing is restricted.
    """

    if not collected_skins_only():
        return frozenset()
    requested = {str(change.apply_skin) for change in changes if change.apply_skin}
    if not requested:
        return frozenset()
    owned = owned_skins(server, session)
    inventory = session.gameplay_inventory
    current = set()
    for change in changes:
        slot = CUSTOMIZATION_SLOTS.get(int(change.slot_type))
        for item_id, slots in inventory.equipment_slots.items():
            if slot in slots:
                item = next(
                    (value for value in inventory.items if int(value.item_id) == int(item_id)),
                    None,
                )
                if item is not None and getattr(item, "equipment_skin", ""):
                    current.add(str(item.equipment_skin))
    locked = requested - owned - current
    if not locked:
        return frozenset()
    rows = _skin_rows(server.static_database_path, locked)
    purchases = set()
    for skin in locked:
        row = rows.get(skin)
        if row is None or not int(row["Visible"] or 0):
            raise ValueError(f"unknown skin {skin!r}")
        if int(row["ApplyPriceRC"] or 0) <= 0:
            raise ValueError(f"skin {skin!r} is not unlocked")
        purchases.add(skin)
    return frozenset(purchases)


def collect_skins(server, session, skins: Iterable[str], *, reason: str) -> frozenset[str]:
    """Add skins to the persisted collection; announce and count the new ones."""

    with session.flow_lock:
        current = set(getattr(session, "gameplay_unlocked_skins", None) or ())
        added = {str(skin) for skin in skins if str(skin)} - current
        if not added:
            return frozenset()
        session.gameplay_unlocked_skins = current | added
        total = len(current | added)
    send_skin_unlocks(session, added, label="skin-unlocked")
    feed = getattr(server, "_achievement_feed", None)
    changes = feed(session, "unlockskin", (), progress=total) if feed else None
    if not changes:
        CharacterService._request_account_save(session, reason, flush=True)
    return frozenset(added)


def handle_skin_consumable_use(server, session, item_id: int) -> bool:
    """Use one ``SkinConsumable``: unlock its skin and consume the item.

    Returns False when the item is not a skin consumable. An owned skin, or
    one for another class, is refused without consuming anything.
    """

    with session.flow_lock:
        inventory = session.gameplay_inventory
        item = next(
            (value for value in inventory.items if int(value.item_id) == int(item_id)),
            None,
        ) if inventory is not None else None
    if item is None:
        return False
    skin = skin_consumable_target(server.static_database_path, item.template_id)
    if skin is None:
        return False
    row = _skin_rows(server.static_database_path, (skin,)).get(skin)
    with session.flow_lock:
        class_name = _class_name(session)
        if row is None or not _skin_fits_class(row, class_name):
            print(f"[skins] refused {item.template_id!r}: skin {skin!r} is not for {class_name!r}")
            return True
        if skin in (getattr(session, "gameplay_unlocked_skins", None) or ()):
            print(f"[skins] refused {item.template_id!r}: {skin!r} is already unlocked")
            return True
        builder = InventoryMutationBuilder(session.gameplay_inventory, session.gameplay_next_item_id)
        builder.consume(item_id)
        mutation = builder.finish()
        session.gameplay_inventory = mutation.inventory
        session.gameplay_next_item_id = mutation.next_item_id
        packet, bits = encode_server_command_batch((
            ServerCommand(INVENTORY_INFO_COMMAND, mutation.delta, LOCAL_PLAYER_ACTOR_ID),
            ServerCommand(INVENTORY_INFO_COMMAND, mutation.final, LOCAL_PLAYER_ACTOR_ID),
        ), include_terminator=True)
    CharacterService._send_world_loot_state_batch(session, packet, bits, label="skin-consumable-used")
    collect_skins(server, session, (skin,), reason="skin consumable used")
    print(f"[skins] {item.template_id!r} unlocked {skin!r}")
    return True


__all__ = [
    "collect_skins", "handle_skin_consumable_use", "offered_customizations",
    "owned_skins", "send_skin_unlocks", "skin_consumable_target",
    "skin_unlock_commands", "validate_skin_requests",
]

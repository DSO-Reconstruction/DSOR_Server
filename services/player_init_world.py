"""Map load, command construction, and delivery for player initialization.

The phases here run after
:class:`~dso_server.services.player_init_state.PlayerInitializationState` is
committed to the session: the map and its encounter are loaded, the typed 0x85
batch is built and split, and the follow-up snapshots the client does not
request on its own are sent.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, replace
from typing import Any

from dso_server.runtime.context import *
from dso_server.runtime.transport import Session
from dso_server.services.player_init_state import PlayerInitializationState
from dso_server.protocol.reward_protocol import (
    daily_login_offers,
    resolve_inventory_extension_offer,
    resolve_bank_extension_offer,
)
from dso_server.protocol.membership_protocol import membership_updates
from dso_server.protocol.player_init_protocol import (
    ACTORS_ENTER_VICINITY_COMMAND,
    NEW_NPC_COMMAND,
    OBSTACLE_UPDATE_COMMAND,
    QuickSlotsInfo,
    SeasonPassRewardsInfoResult,
    SpecialOffer,
    TIMED_CHALLENGES_INFO_COMMAND,
    VARIATION_INFO_COMMAND,
)
from dso_server.protocol.gameplay_protocol import (
    ActorsEnterVicinity,
    ActorsEnterVicinityBatch,
    encode_actors_enter_vicinity_batch,
)
from dso_server.protocol.skill_book_protocol import skill_book_snapshot
from dso_server.services.skin_unlock_items import offered_customizations
from dso_server.gameplay import pvp_arena_rules
from dso_server.gameplay.stickerbook_state import stickerbook_info_entries
from dso_server.gameplay.local_map_state import (
    CRAFTING_DUNGEON_LEADER_PRESENT_FLAG,
    CRAFTING_DUNGEON_MAP_ID,
    load_local_map_exits,
    select_doe_random_portal_target,
    strip_doe_portal_unlock_flags,
)
from dso_server.gameplay.map_event_state import (
    SARGON_SHADOWFORT_MAP_ID,
    anniversary_arena_gate_flag,
    is_anniversary_challenge_exit,
    map_key,
    sargon_shadowfort_seed_flags,
)
from dso_server.gameplay.dragan_state import (
    dragan_rare_boss_spawn_flag,
    dragan_secret_portal_target_flag,
)


def _crafting_dungeon_leader_present_from_roll(roll: int) -> bool:
    """Map one uniformly distributed byte to the dungeon's exact 50/50 roll."""

    return (int(roll) & 0xFF) < 128


def _hide_unselected_circus_gates(
        static_database_path, gameplay_map, map_commands, exit_info):
    """Do not instantiate every level-gated Circus exit on the client."""

    if map_key(gameplay_map) != "e_bos_arena_01":
        return map_commands, exit_info
    # EventSet row ids are normalized by load_local_map_exits from the raw
    # InteractExit SQLite rowids to the authored EventSets.Id values.
    gate_rows = frozenset(range(638, 645))
    filtered_commands = []
    for command in map_commands:
        if getattr(command, "command_id", None) != VARIATION_INFO_COMMAND:
            filtered_commands.append(command)
            continue
        value = getattr(command, "value", None)
        entries = tuple(getattr(value, "entries", ()))
        kept = tuple(
            entry for entry in entries
            if int(getattr(entry, "event_set_row", -1)) not in gate_rows
        )
        if kept:
            filtered_commands.append(replace(
                command, value=replace(value, entries=kept),
            ))
    gate_guids = frozenset(
        bytes(definition.instance_guid)
        for definition in load_local_map_exits(
            static_database_path, gameplay_map,
            include_inactive_event_sets=True,
        )
        if int(definition.event_set_row) in gate_rows
    )
    exits = tuple(
        entry for entry in getattr(exit_info, "exits", ())
        if bytes(entry.instance_guid) not in gate_guids
    )
    if hasattr(exit_info, "exits"):
        exit_info = replace(exit_info, exits=exits)
    return tuple(filtered_commands), exit_info


def _hide_anniversary_challenge_gates(
        static_database_path, gameplay_map, map_commands, exit_info, *,
        unlocked: bool):
    """Keep the authored Challenge Arena exits out of the scene until earned.

    The exits have State='active' in each map DB. Their EventSet ids and
    ExitURL vary by arena/difficulty, so match the authored exit scene id.
    """

    if anniversary_arena_gate_flag(gameplay_map) is None or unlocked:
        return map_commands, exit_info
    gates = tuple(
        definition for definition in load_local_map_exits(
            static_database_path, gameplay_map,
            include_inactive_event_sets=True,
        )
        if is_anniversary_challenge_exit(definition.exit_id)
    )
    gate_guids = frozenset(bytes(item.instance_guid) for item in gates)
    gate_rows = frozenset(item.event_set_row for item in gates)
    filtered_commands = []
    for command in map_commands:
        if getattr(command, "command_id", None) != VARIATION_INFO_COMMAND:
            filtered_commands.append(command)
            continue
        value = getattr(command, "value", None)
        entries = tuple(getattr(value, "entries", ()))
        kept = tuple(
            entry for entry in entries
            if bytes(getattr(entry, "instance_guid", b"")) not in gate_guids
            and int(getattr(entry, "event_set_row", -1)) not in gate_rows
        )
        if kept:
            filtered_commands.append(replace(
                command, value=replace(value, entries=kept),
            ))
    exits = tuple(
        entry for entry in getattr(exit_info, "exits", ())
        if bytes(entry.instance_guid) not in gate_guids
    )
    if hasattr(exit_info, "exits"):
        exit_info = replace(exit_info, exits=exits)
    return tuple(filtered_commands), exit_info


def _hide_sargon_shadowfort_boss_gate(
        static_database_path, gameplay_map, map_commands, exit_info):
    """Omit the locked Throne Room exits from the initial scene snapshot."""

    if map_key(gameplay_map) != SARGON_SHADOWFORT_MAP_ID:
        return map_commands, exit_info
    boss_exits = tuple(
        definition for definition in load_local_map_exits(
            static_database_path,
            gameplay_map,
            include_inactive_event_sets=True,
        )
        if str(definition.destination_map_id).casefold().startswith(
            "pw211_sargon_boss"
        )
    )
    gate_guids = frozenset(
        bytes(definition.instance_guid) for definition in boss_exits
    )
    if not gate_guids:
        return map_commands, exit_info
    filtered_commands = []
    for command in map_commands:
        if getattr(command, "command_id", None) != VARIATION_INFO_COMMAND:
            filtered_commands.append(command)
            continue
        value = getattr(command, "value", None)
        entries = tuple(getattr(value, "entries", ()))
        kept = tuple(
            entry for entry in entries
            if bytes(getattr(entry, "instance_guid", b"")) not in gate_guids
        )
        if kept:
            filtered_commands.append(replace(
                command, value=replace(value, entries=kept),
            ))
    exits = tuple(
        replace(entry, field_10=0)
        if bytes(getattr(entry, "instance_guid", b"")) in gate_guids
        else entry
        for entry in getattr(exit_info, "exits", ())
    )
    if hasattr(exit_info, "exits"):
        exit_info = replace(exit_info, exits=exits)
    return tuple(filtered_commands), exit_info


@dataclass
class PlayerInitializationWorld:
    """Map content and combat state loaded for one initialization."""

    map_commands: Any
    exit_info: Any
    crafting_props: Any
    monster_encounter: Any
    skill_book_ids: tuple
    combat_state: Any


class PlayerInitializationWorldService:
    """Load the map, build the initialization batch, and deliver it."""

    def _load_initialization_world(
            self, s: Session,
            state: PlayerInitializationState) -> PlayerInitializationWorld:
        """Load map content, join or create the shared encounter state."""

        character = state.character
        gameplay_map = state.gameplay_map
        map_access = state.map_access
        doe_random_portal_target = (
            select_doe_random_portal_target(
                CharacterService._gameplay_instance_key(s)
            )
            if map_key(gameplay_map) == "e_doe_map_01" else None
        )
        # PropInfo is keyed to the concrete player actor for this map session,
        # even on hub maps that do not create a combat encounter.
        CharacterService._session_remote_actor_id(self, s)
        # Before anything reads the quest log (reveal flags, spawns, the
        # client's QuestLogInfo): event quests out of season are set aside.
        try:
            CharacterService._quest_park_out_of_season(self, s)
        except Exception as exc:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] parking out-of-season quests "
                f"failed: {type(exc).__name__}: {exc}"
            )
        active_event_flags = frozenset({
            *CharacterService._event_catalog(
                self
            ).active_event_flags(),
            *map_access.event_set_flags,
        })
        rare_boss_spawn_flag = dragan_rare_boss_spawn_flag(
            gameplay_map,
            CharacterService._gameplay_instance_key(s),
        )
        secret_portal_flag = dragan_secret_portal_target_flag(
            gameplay_map,
            CharacterService._gameplay_instance_key(s),
        )
        instance_dragon_flags = frozenset(
            flag for flag in (rare_boss_spawn_flag, secret_portal_flag) if flag
        )
        if instance_dragon_flags:
            active_event_flags |= instance_dragon_flags
        if str(gameplay_map).casefold() == CRAFTING_DUNGEON_MAP_ID:
            # Each solo dungeon instance gets one stable 50/50 leader roll.
            # Hashing the private instance id keeps late/reconnecting members
            # on the same outcome without sharing a cached map-wide decision.
            instance_id = str(getattr(s, "gameplay_instance_id", "") or "")
            if not instance_id:
                instance_id = str(
                    getattr(character, "character_id", 0)
                ) + ":" + str(getattr(s, "gameplay_map_access_id", ""))
            leader_roll = hashlib.sha256(
                instance_id.encode("utf-8")
            ).digest()[0]
            if _crafting_dungeon_leader_present_from_roll(leader_roll):
                active_event_flags |= frozenset({
                    CRAFTING_DUNGEON_LEADER_PRESENT_FLAG,
                })
        try:
            active_event_flags |= frozenset(
                CharacterService._quest_reveal_flags(self, s, gameplay_map)
            )
        except Exception:
            pass
        active_event_flags = sargon_shadowfort_seed_flags(
            gameplay_map, active_event_flags,
        )
        active_event_flags = strip_doe_portal_unlock_flags(
            gameplay_map, active_event_flags,
        )
        anniversary_gate_event = anniversary_arena_gate_flag(gameplay_map)
        if anniversary_gate_event is not None:
            # The challenge portals are wave-completion exits, even when the
            # completed quest can restore other quest-gated scene exits.
            active_event_flags -= frozenset({anniversary_gate_event})
        if (map_key(gameplay_map) == "a0200_kingscity"
                and "new_year_event_01" not in active_event_flags):
            # The Rocketmen portal uses a client-only map event with no end
            # signal. A quest reveal can carry that local flag across entry;
            # never seed it unless the owning global event is active.
            active_event_flags -= frozenset({"a0200_new_year_event_exit"})
        if str(gameplay_map).casefold().startswith("e_fullmoon_varholm_dun"):
            # The Bloodmoon portal is opened by a Vargulf kill in this map
            # run. Never seed it from global event flags or durable quest/map
            # discovery while constructing a fresh player's scene.
            active_event_flags -= frozenset({
                "e_ful_02_bloodmoon_portal",
                "e_ful_02_bloodmoon_portal_sequence",
            })
        map_commands, exit_info = load_local_map_initialization(
            self.static_database_path,
            gameplay_map,
            active_event_flags=active_event_flags,
            # Register every map NPC before a map-local EventUpdate can
            # activate its scene set. The client owns event visibility; if a
            # gated NPC is first announced after that update, the client has
            # already reserved the row's actor id and rejects our NewNPC.
            include_inactive_event_sets=True,
            selected_map_difficulty=map_access.map_difficulty,
            selected_map_access_id=map_access.request_map_id,
            selected_doe_portal_target=doe_random_portal_target,
        )
        map_commands, exit_info = _hide_unselected_circus_gates(
            self.static_database_path, gameplay_map, map_commands, exit_info,
        )
        # The first scene snapshot is built before this character attaches to
        # the shared arena runtime, so its completion gate is always closed.
        # A completed late-join snapshot is rebuilt below from runtime state.
        map_commands, exit_info = _hide_anniversary_challenge_gates(
            self.static_database_path, gameplay_map, map_commands, exit_info,
            unlocked=False,
        )
        # Quest state is restored by this phase. Rebuild the authoritative
        # exits from the same reveal flags as the scene snapshot, rather than
        # retaining the earlier snapshot built before quest restoration.
        revealed_exits = tuple(
            definition
            for definition in load_local_map_exits(
                self.static_database_path, gameplay_map,
                active_event_flags=active_event_flags,
                selected_doe_portal_target=doe_random_portal_target,
            )
            if definition.active and definition.destination_map_id
        )
        with s.flow_lock:
            s.gameplay_map_exits = tuple(filter_parallel_world_exits_for_access(
                self.static_database_path, gameplay_map, revealed_exits,
                selected_map_access_id=map_access.request_map_id,
                selected_map_difficulty=map_access.map_difficulty,
            ))
            if map_key(gameplay_map) == "e_bos_arena_01":
                s.gameplay_map_exits = tuple(
                    definition for definition in s.gameplay_map_exits
                    if not 638 <= int(definition.event_set_row) <= 644
                )
            if anniversary_gate_event is not None:
                s.gameplay_map_exits = tuple(
                    definition for definition in s.gameplay_map_exits
                    if not is_anniversary_challenge_exit(definition.exit_id)
                )
        native_exit_commands = tuple(
            command for command in map_commands
            if command.command_id == VARIATION_INFO_COMMAND
        )
        if native_exit_commands:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] explicit native exit creation on "
                f"{gameplay_map}: access={map_access.request_map_id!r}, "
                f"entities={sum(len(c.value.entries) for c in native_exit_commands)}"
            )
        monster_encounter = load_local_monster_encounter(
            self.static_database_path,
            gameplay_map,
            monster_level=map_access.monster_level,
            scaling_difficulty=map_access.monster_scaling_difficulty,
            player_position=state.spawn_position,
            active_event_flags=active_event_flags,
        )
        if monster_encounter is None:
            # Some maps spawn every monster from a map-local event (arena
            # waves, boss phases). They still need a combat world to spawn
            # into once the event fires.
            monster_encounter = (
                CharacterService._map_event_encounter_fallback(
                    self.static_database_path, gameplay_map,
                    scaling_difficulty=map_access.monster_scaling_difficulty,
                )
            )
        if monster_encounter is None and CharacterService._entering_battleground(
            self, s, gameplay_map
        ):
            # A battleground spawns no monsters, and "no monsters" otherwise
            # means "no combat state", which leaves the players unregistered
            # and every cast rejected. The arena needs the combat world even
            # though nothing in it is a monster.
            monster_encounter = load_local_player_only_encounter(
                self.static_database_path, gameplay_map
            )
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] {gameplay_map} is a battleground "
                "with no monster population; using a player-only combat "
                "encounter"
            )
        if monster_encounter is None and bool(
            getattr(character, "admin_privileges", False)
        ):
            # Hubs normally have no combat world, so the client rejects
            # skill casts there. Give GM characters an empty player-only
            # combat state while keeping city monster spawns disabled.
            try:
                ruleset = self.static_database.gameplay_map_ruleset(gameplay_map)
            except (AttributeError, KeyError, OSError, ValueError):
                ruleset = 5 if gameplay_map in {"a0200_kingscity", "b1200_hub"} else 1
            if int(ruleset) == 5:
                monster_encounter = load_local_player_only_encounter(
                    self.static_database_path, gameplay_map
                )
        if monster_encounter is None:
            # A saved Shadow Soul must be recreated after every map handoff.
            # Peaceful maps usually have no combat encounter, which would
            # otherwise make the restore path skip the companion entirely.
            active_mercenary = str(
                getattr(state.persisted_state, "active_mercenary", "") or ""
            ).strip()
            definition = (
                load_sticker_definition(
                    self.static_database_path, active_mercenary
                )
                if active_mercenary else None
            )
            if definition is not None and definition.kind == "mercenary":
                monster_encounter = load_local_player_only_encounter(
                    self.static_database_path, gameplay_map
                )
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] {gameplay_map} has no "
                    "monster encounter; using a player-only encounter to "
                    "restore the active Shadow Soul"
                )
        skill_book_ids = tuple(
            self.static_database.player_skill_manager_indices(
                character.class_id
            )
        )
        combat_state = None
        if monster_encounter is not None:
            server_player_actor_id = (
                CharacterService._session_remote_actor_id(self, s)
            )
            match_registry = getattr(self, "_pvp_matchmaking", None)
            match = (
                match_registry.match_for_character(
                    int(character.character_id)
                )
                if match_registry is not None
                and CharacterService._entering_battleground(
                    self, s, gameplay_map
                )
                else None
            )

            if match is not None:
                # Match entrants may both be inside world initialization at
                # once, so neither is discoverable through the ready-peer
                # presence list yet. Publish one combat state on the roster
                # under its lock and have both sessions register in that state.
                with match.lock:
                    combat_state = match.gameplay_combat_state
                if combat_state is None:
                    candidate = LocalCombatState(
                        monster_encounter,
                        player_actor_id=server_player_actor_id,
                        player_health=state.maximum_health,
                        player_current_health=max(
                            1, int(round(state.inventory.health_points))
                        ),
                        player_health_regeneration_fraction=(
                            state.health_regeneration_fraction
                        ),
                        player_health_regeneration_absolute=(
                            state.health_regeneration_absolute
                        ),
                        player_health_regeneration_interval=(
                            state.health_regeneration_interval
                        ),
                        player_maximum_resource=state.maximum_resource,
                        player_current_resource=float(
                            state.inventory.secondary_resource
                        ),
                        player_resource_regeneration_fraction=(
                            state.resource_regeneration_fraction
                        ),
                        player_resource_regeneration_absolute=(
                            state.resource_regeneration_absolute
                        ),
                        player_resource_regeneration_interval=(
                            state.resource_regeneration_interval
                        ),
                        player_resource_regeneration_delay=(
                            state.resource_regeneration_delay
                        ),
                        player_maximum_soul_resource=(
                            state.maximum_soul_resource
                        ),
                        player_current_soul_resource=float(
                            state.inventory.tertiary_resource
                        ),
                        initially_active=False,
                    )
                    with match.lock:
                        if match.gameplay_combat_state is None:
                            match.gameplay_combat_state = candidate
                        combat_state = match.gameplay_combat_state

            def shared_combat_state():
                return next(
                    (
                        peer.gameplay_combat_state
                        for peer in self._active_gameplay_sessions(
                            map_id=gameplay_map,
                            excluding=s,
                            instance_of=s,
                        )
                        if (
                            peer.gameplay_combat_state is not None
                            and peer.gameplay_monster_encounter is not None
                        )
                    ),
                    None,
                )

            if combat_state is None:
                with self.gameplay_world_lock:
                    combat_state = shared_combat_state()
            if combat_state is None:
                candidate = LocalCombatState(
                    monster_encounter,
                    player_actor_id=server_player_actor_id,
                    player_health=state.maximum_health,
                    player_current_health=max(
                        1, int(round(state.inventory.health_points))
                    ),
                    player_health_regeneration_fraction=(
                        state.health_regeneration_fraction
                    ),
                    player_health_regeneration_absolute=(
                        state.health_regeneration_absolute
                    ),
                    player_health_regeneration_interval=(
                        state.health_regeneration_interval
                    ),
                    player_maximum_resource=state.maximum_resource,
                    player_current_resource=float(
                        state.inventory.secondary_resource
                    ),
                    player_resource_regeneration_fraction=(
                        state.resource_regeneration_fraction
                    ),
                    player_resource_regeneration_absolute=(
                        state.resource_regeneration_absolute
                    ),
                    player_resource_regeneration_interval=(
                        state.resource_regeneration_interval
                    ),
                    player_resource_regeneration_delay=(
                        state.resource_regeneration_delay
                    ),
                    player_maximum_soul_resource=(
                        state.maximum_soul_resource
                    ),
                    player_current_soul_resource=float(
                        state.inventory.tertiary_resource
                    ),
                    initially_active=False,
                )
                # Construction performs database/cache work outside the world
                # registry lock. A second entrant may have published a shared
                # state meanwhile, so select it under one short recheck.
                with self.gameplay_world_lock:
                    combat_state = shared_combat_state() or candidate
            monster_encounter = combat_state.encounter
            with combat_state.lock:
                combat_state.register_player(
                    server_player_actor_id,
                    state.maximum_health,
                    current_health=max(
                        1, int(round(state.inventory.health_points))
                    ),
                    regeneration_fraction=(
                        state.health_regeneration_fraction
                    ),
                    regeneration_absolute=(
                        state.health_regeneration_absolute
                    ),
                    regeneration_interval=(
                        state.health_regeneration_interval
                    ),
                    maximum_resource=state.maximum_resource,
                    current_resource=float(
                        state.inventory.secondary_resource
                    ),
                    resource_regeneration_fraction=(
                        state.resource_regeneration_fraction
                    ),
                    resource_regeneration_absolute=(
                        state.resource_regeneration_absolute
                    ),
                    resource_regeneration_interval=(
                        state.resource_regeneration_interval
                    ),
                    resource_regeneration_delay=(
                        state.resource_regeneration_delay
                    ),
                    maximum_soul_resource=state.maximum_soul_resource,
                    current_soul_resource=float(
                        state.inventory.tertiary_resource
                    ),
                )
        with self.gameplay_world_lock:
            peers_present = bool(self._active_gameplay_sessions(
                map_id=gameplay_map, excluding=s, instance_of=s,
            ))
        map_event_runtime = CharacterService._attach_map_event_runtime(
            self, s,
            map_id=gameplay_map,
            initial_flags=active_event_flags,
            monster_level=map_access.monster_level,
            scaling_difficulty=map_access.monster_scaling_difficulty,
            map_difficulty=map_access.map_difficulty,
            # Match entrants initialize concurrently, before either is a
            # presence-ready peer. Their instance key is the match's own
            # (pvp-match-<id>), so they always join one runtime -- like the
            # match's shared combat state -- instead of each starting one.
            fresh_instance=not peers_present and not (
                CharacterService._entering_battleground(self, s, gameplay_map)
            ),
        )
        CharacterService._quest_prepare_map(self, s)
        crafting_props = CharacterService._map_event_prop_info(s)
        if crafting_props is None:
            crafting_props = load_local_crafting_props(
                self.static_database_path,
                gameplay_map,
            )
        if map_event_runtime is not None and map_event_runtime.running:
            # A late joiner sees the exits, props and NPCs the instance's
            # events already revealed.
            with map_event_runtime.lock:
                runtime_flags = map_event_runtime.active_flags()
            if (
                str(gameplay_map).casefold().startswith(
                    "e_fullmoon_varholm_dun"
                )
                and not CharacterService._varholm_bloodmoon_portal_unlocked(
                    self, s,
                )
            ):
                # Do not inherit another character's shared Vargulf unlock
                # when rebuilding this late joiner's scene snapshot.
                runtime_flags -= frozenset({
                    "e_ful_02_bloodmoon_portal",
                    "e_ful_02_bloodmoon_portal_sequence",
                })
            try:
                reveal_flags = frozenset(
                    CharacterService._quest_reveal_flags(self, s, gameplay_map)
                )
            except Exception:
                reveal_flags = frozenset()
            reveal_flags = sargon_shadowfort_seed_flags(
                gameplay_map, reveal_flags,
            )
            late_join_flags = active_event_flags | runtime_flags | reveal_flags
            anniversary_gate_unlocked = False
            anniversary_gate_event = anniversary_arena_gate_flag(gameplay_map)
            if anniversary_gate_event is not None:
                with map_event_runtime.lock:
                    waves_completed = bool(
                        map_event_runtime.anniversary_arena_waves_completed
                    )
                _accepted, solved, _tasks = (
                    CharacterService._quest_signal_facts(self, s)
                )
                if (
                    not waves_completed
                    or "e-anniversary-boss-arena-01-n" not in solved
                ):
                    late_join_flags -= frozenset({anniversary_gate_event})
                else:
                    late_join_flags |= frozenset({anniversary_gate_event})
                    anniversary_gate_unlocked = True
            map_commands, exit_info = load_local_map_initialization(
                self.static_database_path,
                gameplay_map,
                active_event_flags=late_join_flags,
                include_inactive_event_sets=True,
                selected_map_difficulty=map_access.map_difficulty,
                selected_map_access_id=map_access.request_map_id,
                selected_doe_portal_target=(
                    map_event_runtime.doe_random_exit_target
                    if map_event_runtime is not None
                    else doe_random_portal_target
                ),
            )
            map_commands, exit_info = _hide_unselected_circus_gates(
                self.static_database_path, gameplay_map,
                map_commands, exit_info,
            )
            map_commands, exit_info = _hide_anniversary_challenge_gates(
                self.static_database_path, gameplay_map, map_commands,
                exit_info,
                unlocked=anniversary_gate_unlocked,
            )
            with s.flow_lock:
                late_join_exits = tuple(
                    definition
                    for definition in load_local_map_exits(
                        self.static_database_path,
                        gameplay_map,
                        active_event_flags=late_join_flags,
                        selected_doe_portal_target=(
                            map_event_runtime.doe_random_exit_target
                            if map_event_runtime is not None
                            else doe_random_portal_target
                        ),
                    )
                    if definition.active and definition.destination_map_id
                )
                s.gameplay_map_exits = tuple(
                    definition
                    for definition in filter_parallel_world_exits_for_access(
                        self.static_database_path,
                        gameplay_map,
                        late_join_exits,
                        selected_map_access_id=map_access.request_map_id,
                    )
                    if not (
                        map_key(gameplay_map) == "e_bos_arena_01"
                        and 638 <= int(definition.event_set_row) <= 644
                    )
                    and not (
                        anniversary_gate_event is not None
                        and not anniversary_gate_unlocked
                        and is_anniversary_challenge_exit(definition.exit_id)
                    )
                )
        if map_key(gameplay_map) == SARGON_SHADOWFORT_MAP_ID:
            sentinel_defeated = False
            if map_event_runtime is not None:
                with map_event_runtime.lock:
                    sentinel_defeated = bool(
                        map_event_runtime.sargon_shadowfort_sentinel_defeated
                    )
            if not sentinel_defeated:
                map_commands, exit_info = _hide_sargon_shadowfort_boss_gate(
                    self.static_database_path,
                    gameplay_map,
                    map_commands,
                    exit_info,
                )
                with s.flow_lock:
                    s.gameplay_map_exits = tuple(
                        definition
                        for definition in s.gameplay_map_exits
                        if not str(
                            definition.destination_map_id
                        ).casefold().startswith("pw211_sargon_boss")
                    )
        with s.flow_lock:
            old_chase_timer = s.gameplay_chase_timer
            old_projectile_timers = tuple(
                s.gameplay_projectile_timers.values()
            )
            # Track which event NPCs were sent in this map's initialization.
            try:
                from dso_server.protocol.player_init_protocol import (
                    NEW_NPC_COMMAND as _INIT_NEW_NPC,
                )
                s.gameplay_announced_npc_actor_ids = {
                    int(command.value.actor_id)
                    for command in map_commands
                    if getattr(command, "command_id", None) == _INIT_NEW_NPC
                }
            except Exception:
                s.gameplay_announced_npc_actor_ids = set()
            s.gameplay_projectile_timers.clear()
            tracked_programs = getattr(s, "gameplay_item_set_programs", None) or {}
            if tracked_programs and not pvp_arena_rules.arena_active(
                getattr(s, "gameplay_map", "")
            ):
                s.gameplay_runtime_status_effects = {
                    instance_id: value
                    for instance_id, value
                    in s.gameplay_runtime_status_effects.items()
                    if instance_id in tracked_programs
                }
            else:
                s.gameplay_runtime_status_effects.clear()
            s.gameplay_victim_status_effect_instances.clear()
            s.gameplay_effect_cast_applications = {}
            s.gameplay_chase_generation += 1
            s.gameplay_chase_timer = None
            s.gameplay_chase_last_at = None
            s.gameplay_chase_server_tick = server_clock_tick()
            s.gameplay_monster_encounter = monster_encounter
            previous_combat_state = s.gameplay_combat_state
            s.gameplay_combat_state = combat_state
            # A session can survive map transfers. Never validate the first
            # move on a new map against its previous map's coordinates.
            s.gameplay_last_move = None
            s.gameplay_move_budget = 0.0
            s.gameplay_movement_allowance = None
            s.gameplay_move_correction_at = 0.0
            s.gameplay_skill_book_ids = frozenset(skill_book_ids)
            s.gameplay_vicinity_announced = False
            s.gameplay_announced_monster_actor_ids.clear()
            s.gameplay_requested_actor_ids.clear()
            s.gameplay_monsters_spawned = False
            s.gameplay_spawned_monster_actor_ids.clear()
            s.gameplay_new_monster_sent_actor_ids.clear()
            s.gameplay_delivered_monster_positions.clear()
            s.gameplay_no_target_cast_streak = 0
            s.gameplay_last_monster_resync_at = 0.0
            s.gameplay_tower_beam_started_at = {}
            s.gameplay_summon_actor_ids.clear()
            s.gameplay_remote_visual_status_effects.clear()
        # Re-initializing on the same map instance keeps the client's table;
        # a transfer on one connection must not carry it to the next map.
        if previous_combat_state is not combat_state:
            CharacterService._discard_client_location_effects(s)
        if old_chase_timer is not None:
            old_chase_timer.cancel()
        for projectile_timer in old_projectile_timers:
            projectile_timer.cancel()
        if map_event_runtime is not None and combat_state is not None:
            # Trigger volumes can fire while this first initialization is
            # constructing the combat state. If an event is already running,
            # materialize its gated actors now; the normal post-PlayerReady
            # pass below announces them after the initialization stream.
            with map_event_runtime.lock:
                running_event_sets = frozenset(
                    map_event_runtime.enabled_event_sets
                )
            CharacterService._spawn_event_monsters(
                self, map_event_runtime, (s,), running_event_sets
            )
        return PlayerInitializationWorld(
            map_commands=map_commands,
            exit_info=exit_info,
            crafting_props=crafting_props,
            monster_encounter=monster_encounter,
            skill_book_ids=skill_book_ids,
            combat_state=combat_state,
        )

    def _build_initialization_commands(
            self, s: Session, state: PlayerInitializationState,
            world: PlayerInitializationWorld) -> tuple:
        """Construct the client-supported command list and pin QuickSlots."""

        character = state.character
        persisted_state = state.persisted_state
        now = datetime.now(timezone.utc)
        claims = (
            dict(persisted_state.timed_offer_purchases)
            if persisted_state is not None
            else {}
        )
        daily_day = pending_daily_login_day(claims, today=now.date())
        class_name = CLASS_NAMES[int(character.class_id)].lower()
        pending_booking_notifications = []
        for claim_key, purchased_class_id in claims.items():
            parsed_booking = parse_ocp_booking_pending_key(claim_key)
            if parsed_booking is None:
                continue
            booking_guid, booking_offer_id = parsed_booking
            try:
                booking_reward = resolve_ocp_booking_reward(
                    booking_offer_id,
                    'external',
                    class_id=max(0, int(purchased_class_id) - 1),
                    allow_legacy=True,
                )
            except ValueError as exc:
                print(
                    f'[{GAMEPLAY_SERVICE_NAME}] ignoring invalid pending '
                    f'OCP booking {claim_key!r}: {exc}'
                )
                continue
            pending_booking_notifications.append(
                make_notification_entry(
                    ocp_booking_notification_kind(booking_reward),
                    booking_guid,
                    OCP_BOOKING_NOTIFICATION_VALUES,
                    ocp_booking_notification_payload(
                        booking_reward, booking_guid
                    ),
                )
            )
        notifications = tuple(pending_booking_notifications)
        if DAILY_LOGIN_REWARDS_ENABLED and daily_day is not None:
            notifications += (
                make_notification_entry(
                    6,
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        "dso-local-daily-login:"
                        + str(getattr(character, "character_id", 0))
                        + ":"
                        + now.date().isoformat(),
                    ).bytes,
                    (
                        0x0DB05EC2,
                        server_time() & 0xFFFFFFFF,
                        server_time() & 0xFFFFFFFF,
                    ),
                    {
                        "reward": daily_login_reward_group(
                            class_name, daily_day
                        ),
                        "dailyLoginCount": daily_day,
                        "rewardIndex": daily_day - 1,
                        "premiumReward": premium_daily_login_reward_group(
                            class_name, daily_day
                        ),
                    },
                ),
            )
        # Announce the active events.json entries once per login session.
        # They ride in the same NotificationCommand as the daily login popup;
        # see docs/EVENT_NOTIFICATIONS.md for the client contract.
        notifications += (
            CharacterService._event_notification_entries_for_session(
                self, s, character, now=now
            )
        )
        activity_days = []
        for key, sequence in sorted(claims.items()):
            if not key.startswith("activity-signin:"):
                continue
            try:
                calendar_date = datetime.strptime(
                    key.removeprefix("activity-signin:"), "%Y-%m-%d"
                ).date()
            except ValueError:
                continue
            activity_days.append(
                ActivitySigninDay(
                    (
                        calendar_date.year * 10000
                        + calendar_date.month * 100
                        + calendar_date.day,
                        0,
                        0xFFFFFFFF,
                        int(sequence),
                    )
                )
            )
        (
            event_update,
            event_progress_info,
            event_participation_info,
        ) = CharacterService._event_initialization_state(
            self,
            s,
            character,
            map_id=state.gameplay_map,
            map_access_group_id=state.map_access.access_group_id,
        )
        self._season_pass_daily_login(s)
        season_pass_state = CharacterService._season_pass_document(s)
        route_quick_slots = getattr(character, "route_quick_slots", None)
        if isinstance(s.gameplay_quick_slots, QuickSlotsInfo):
            quick_slots_info = copy.deepcopy(s.gameplay_quick_slots)
        elif isinstance(route_quick_slots, QuickSlotsInfo):
            quick_slots_info = copy.deepcopy(route_quick_slots)
        elif persisted_state is not None:
            quick_slots_info = copy.deepcopy(persisted_state.quick_slots)
        else:
            quick_slots_info = None
        commands = list(build_local_player_init_commands(
            state.new_player,
            state.inventory,
            CharacterService._quest_decorate_map_commands(
                self, s, world.map_commands,
            ),
            exit_info=world.exit_info,
            actor_id=LOCAL_PLAYER_ACTOR_ID,
            quest_log=CharacterService._quest_log_info(self, s),
            chapter_progress=CharacterService._quest_chapter_progress(self, s),
            timed_challenges=CharacterService._daily_challenge_initialization_info(self, s),
            item_customizations=offered_customizations(
                self, s, class_name,
            ),
            special_offer=(
                daily_login_offers(
                    self.static_database_path,
                    class_name,
                    storage_upgrade=getattr(state.inventory, "storage_upgrade", 1),
                    bank_storage_upgrade=getattr(state.inventory, "bank_storage_upgrade", 3),
                )
                if DAILY_LOGIN_REWARDS_ENABLED
                else SpecialOffer(
                    resolve_inventory_extension_offer(
                        self.static_database_path,
                        getattr(state.inventory, "storage_upgrade", 1),
                    ),
                    resolve_bank_extension_offer(
                        self.static_database_path,
                        getattr(state.inventory, "bank_storage_upgrade", 3),
                    ),
                    None,
                    False,
                    "0000-00-00 00:00:00",
                    (),
                    (),
                    (),
                    (),
                )
            ),
            skill_book_ids=world.skill_book_ids,
            skill_book=skill_book_snapshot(self.static_database_path,
                                          character.class_id, character.level),
            quickbar_skill_slots=self.static_database.quickbar_skill_slots(
                character.class_id,
                character.level,
                getattr(character, 'quickbar_skill_slots', None),
            ),
            quickbar_stickerbook_ids=(
                BLACK_BEAR_MOUNT.stickerbook_resource_id,
            )
            if (
                BLACK_BEAR_MOUNT.stickerbook_resource_id
                in s.gameplay_stickerbook_entries
            )
            else (),
            quick_slots_info=quick_slots_info,
            stickerbook_entries=stickerbook_info_entries(
                s.gameplay_stickerbook_entries,
                tuple(getattr(s, "gameplay_stickerbook_favorite_slots", ())),
            ),
            recipe_book=RecipeBookInfo(tuple(
                RecipeBookEntry(resource_id, resource_id)
                for resource_id in s.gameplay_recipe_book_resources
            )),
            # Replay earned progress and the original completion stamps.
            achievements=CharacterService._achievement_init_info(self, s),
            persistent_status_effects=(
                tuple(
                    state.persistent_status_effects[key]
                    for key in sorted(
                        state.persistent_status_effects
                    )
                )
                + tuple(
                    s.gameplay_item_set_effects[key]
                    for key in sorted(s.gameplay_item_set_effects)
                )
                + tuple(
                    s.gameplay_socket_effects[key]
                    for key in sorted(s.gameplay_socket_effects)
                )
            ),
            talent_categories=CharacterService._client_talent_selection_info(
                s, TalentSelectionInfo(
                    0, pvp_arena_rules.filter_talent_categories(
                        tuple(state.talent_categories),
                        pvp_arena_rules.arena_active(state.gameplay_map),
                    ),
                ),
                self.static_database_path,
            ).categories,
            talent_category_points=state.talent_category_points,
            unlocked_skill_presets=state.unlocked_skill_presets,
            prop_info=world.crafting_props,
            notifications=notifications,
            activity_signin_calendar=ActivitySigninCalendar(
                tuple(activity_days[-32:])
            ),
            membership_update=membership_updates(
                state.membership_type,
                state.membership_expires_at,
                state.membership_active,
                state.membership_premium_expires_at,
            ),
            event_update=event_update,
            event_progress_info=event_progress_info,
            event_participation_info=event_participation_info,
            season_pass_info=SeasonPassRewardsInfoResult(
                int(season_pass_state["level"]),
                int(season_pass_state["experience"]),
                tuple(season_pass_state["pass_types"]),
                tuple(season_pass_state["claimed_awards"]),
            ),
            # Persisted incubations (services/seasonal_activities.py); also
            # records a 2026 recall returner from the previous save stamp.
            hatch_eggs_info=CharacterService._seasonal_initialization(
                self, s, persisted_state,
            ),
        ))
        # Restore obstacle collision before PlayerReady, alongside the quest
        # EventUpdate. Scene visibility alone does not open physical gates.
        obstacles = CharacterService._quest_obstacle_update(
            self, s, state.gameplay_map,
        )
        if obstacles.obstacles:
            commands = [
                ServerCommand(OBSTACLE_UPDATE_COMMAND, obstacles, LOCAL_PLAYER_ACTOR_ID)
                if command.command_id == OBSTACLE_UPDATE_COMMAND else command
                for command in commands
            ]
        with s.flow_lock:
            spender_state = s.gameplay_daily_challenges
            spender_progress = int(
                getattr(spender_state, "spender_progress", 0)
            )
        if spender_progress:
            timed_index = next(
                (index for index, command in enumerate(commands)
                 if command.command_id == TIMED_CHALLENGES_INFO_COMMAND),
                None,
            )
            if timed_index is not None:
                commands.insert(timed_index + 1, ServerCommand(
                    UPDATE_PROGRESS_TIER_SPENDER_CHALLENGES_COMMAND,
                    UpdateProgressTierSpenderChallenges(spender_progress),
                    0,
                ))
        # The generic initialization builder defaults to one bar. Restore the
        # character's purchased unlock count whenever they enter a map.
        saved_quickbar_info = getattr(
            s, "gameplay_quickbar_info", QuickbarInfo(1, 0)
        )
        commands = [
            replace(command, value=saved_quickbar_info)
            if command.command_id == QUICKBAR_INFO_COMMAND else command
            for command in commands
        ]
        quick_slots_snapshot = next(
            (
                command.value
                for command in commands
                if command.command_id == QUICK_SLOTS_INFO_COMMAND
            ),
            None,
        )
        if not isinstance(quick_slots_snapshot, QuickSlotsInfo):
            raise ValueError(
                "local initialization did not construct QuickSlotsInfo"
            )
        with s.flow_lock:
            s.gameplay_quick_slots = copy.deepcopy(quick_slots_snapshot)
            # Ignore the client's stale empty mount-slot echo while its map
            # UI is still loading. The first real user edit can clear it once
            # this short handoff window expires.
            s.gameplay_quick_slots_init_echo_until = time.monotonic() + 15.0
        return local_client_player_init_commands(commands)

    def _send_initialization_commands(
            self, s: Session, commands: tuple) -> bytes:
        """Encode and split the typed 0x85 initialization batch."""

        # Register map NPC actors in their own reliable-ordered frame before
        # the 0x85 batch creates them. Runtime and quest NPC spawns use this
        # same 0x84 -> NewNPC ordering; embedding ActorsEnterVicinity inside
        # player initialization can leave scene NPCs visible but unselectable.
        npc_actor_ids = tuple(
            int(command.value.actor_id)
            for command in commands
            if command.command_id == NEW_NPC_COMMAND
        )
        if npc_actor_ids:
            packet, _packet_bits = encode_actors_enter_vicinity_batch(
                ActorsEnterVicinityBatch(
                    ActorsEnterVicinity(npc_actor_ids),
                    actor_id=0,
                    commands=(),
                )
            )
            s.send_reliable_ordered(
                packet,
                track=True,
                label="local-initialization-npc-actor-vicinity",
            )
            commands = tuple(
                command for command in commands
                if command.command_id != ACTORS_ENTER_VICINITY_COMMAND
            )
        initialization, initialization_bits = encode_player_init_prefix(
            commands, include_terminator=True
        )
        s.send_reliable_ordered_split(
            initialization,
            total_bit_length=initialization_bits,
            track=True,
            label_prefix='local-player-initialization-split',
        )
        return initialization

    def _send_initialization_followups(
            self, s: Session, state: PlayerInitializationState) -> None:
        """Send the snapshots this client does not request after a handoff."""

        # The initial StickerbookInfo precedes PlayerReady. On a cold login,
        # the native RebuildStickerbookUI handler (0x1401a17ce) ignores that
        # event while the collection widget is absent; its later Load builds
        # the default catalog. Publish the owned entries again after readiness
        # using the same UI refresh operation as a favorite change.
        with s.flow_lock:
            favorite_slots = tuple(
                getattr(s, "gameplay_stickerbook_favorite_slots", ())
            )
            stickerbook_owned = dict(s.gameplay_stickerbook_entries)
            stickerbook_entries = stickerbook_info_entries(
                stickerbook_owned,
                favorite_slots,
            )
            quick_slots = copy.deepcopy(s.gameplay_quick_slots)
        # InventoryInfo arrives inside the split PlayerReady initialization
        # while the client is rebuilding its inventory widgets. Reapply the
        # complete allocation map after readiness so equipment-only entries
        # such as the two essence slots are rendered from the live GameItems.
        # Keep ItemInfo out of this refresh: the client already owns those
        # objects, and re-adding them can rebuild neighboring equipment twice.
        followup_commands = [ServerCommand(
            INVENTORY_INFO_COMMAND,
            equipment_allocation_snapshot(state.inventory),
            LOCAL_PLAYER_ACTOR_ID,
        )]
        if isinstance(quick_slots, QuickSlotsInfo):
            # The client can discard the quickbar snapshot sent inside the
            # initial map batch while it is rebuilding its UI. Reapply the
            # server's persisted bars after PlayerReady so shortcuts (notably
            # the mount bound to O) survive map handoffs.
            followup_commands.append(ServerCommand(
                QUICK_SLOTS_INFO_COMMAND,
                quick_slots,
                LOCAL_PLAYER_ACTOR_ID,
            ))
        followup_commands.append(ServerCommand(
            STICKERBOOK_INFO_COMMAND,
            StickerbookInfo(2, stickerbook_entries),
            LOCAL_PLAYER_ACTOR_ID,
        ))
        followup_commands.extend(
            ServerCommand(
                STICKERBOOK_ITEM_INFO_COMMAND,
                StickerbookItemInfo(
                    2,
                    replace(
                        stickerbook_owned[resource_id],
                        field_18=position + 1,
                    ),
                ),
                LOCAL_PLAYER_ACTOR_ID,
            )
            for position, resource_id in enumerate(favorite_slots)
            if resource_id in stickerbook_owned
        )
        CharacterService._send_stickerbook_commands(
            s,
            tuple(followup_commands),
            label="restore-player-ui-state",
        )
        # Persisted egg incubations (services/seasonal_activities.py); the
        # init batch omits UserHatchEggsInfo for this client build.
        CharacterService._seasonal_send_initial_hatch_info(self, s)

        # Global PvP mode belongs to the character, not the socket.  The
        # value was already restored from AccountState, but without this
        # response the freshly loaded client UI silently reset to disabled.
        if s.gameplay_pvp_enabled:
            pvp_packet = encode_pvp_flag_response(
                PVPFlag(
                    True,
                    (server_time() // 40) & 0xFFFFFFFF,
                ),
                actor_id=LOCAL_PLAYER_ACTOR_ID,
            )
            s.send_reliable_ordered(
                pvp_packet,
                track=True,
                label="restore-pvp-flag",
            )

        # Ensure the client's GamePlayer +0x5e4 mirrors the restored career honor points.
        honor = int(getattr(s, "gameplay_honor_points", 0) or 0)
        s.send_reliable_ordered(
            encode_honor_points_changed(
                HonorPointsChanged(honor, LOCAL_PLAYER_ACTOR_ID)
            ),
            track=True,
            label="sync-initial-honor-points",
        )

        # Social membership is durable server state. The client does not
        # reliably request GroupStatus after a relog/map handoff, so without
        # these snapshots it can look groupless while the server correctly
        # rejects invitations as already grouped.
        character_id = getattr(state.character, "character_id", None)
        social_snapshots = []
        if (
            character_id is not None
            and self.social_store.guild_for(character_id) is not None
        ):
            social_snapshots.append(
                (
                    encode_guild_status(
                        self._guild_status_for(character_id)
                    ),
                    "initial-guild-status",
                )
            )
        elif (
            character_id is not None
            and self.social_store.ignored_for(character_id)
        ):
            # The guild snapshot above already carries IgnoredStatus; a
            # guildless character with ignores gets the list on its own.
            social_snapshots.append(
                (
                    CharacterService._ignored_status_packet(self, character_id),
                    "initial-ignored-status",
                )
            )
        if (
            character_id is not None
            and self.social_store.group_for(character_id) is not None
        ):
            social_snapshots.append(
                (
                    encode_group_status(
                        self._group_status_for(character_id)
                    ),
                    "initial-group-status",
                )
            )
        for social_packet, social_label in social_snapshots:
            s.send_reliable_ordered(
                social_packet,
                track=True,
                label=social_label,
            )
        # A complete TalentSelectionInfo snapshot restores every saved tree,
        # but this older client still initializes the skill-layout selector
        # to layout zero. Re-emit the same branch-3 activation used after a
        # live 0x0119 switch so a nonzero last-active layout remains selected
        # after relogging.
        if state.active_skill_preselection:
            activation, activation_bits = encode_server_command_batch(
                (
                    ServerCommand(
                        TALENT_SELECTION_INFO_COMMAND,
                        CharacterService._client_talent_selection_info(
                            s,
                            TalentSelectionInfo(
                                3,
                                preselection=state.active_skill_preselection,
                                selections=state.active_skill_selections,
                            ),
                            self.static_database_path,
                        ),
                        0,
                    ),
                ),
                include_terminator=True,
            )
            if activation_bits != len(activation) * 8:
                raise ValueError(
                    "skill-layout activation must be byte aligned"
                )
            s.send_reliable_ordered(
                activation,
                track=True,
                label="restore-active-skill-talent-preset",
            )

        with s.flow_lock:
            active_mercenary = str(s.gameplay_active_mercenary or "")
            restore_mercenary = bool(
                active_mercenary and s.gameplay_mercenary_restore_pending
            )
            if restore_mercenary and s.gameplay_combat_state is not None:
                s.gameplay_mercenary_restore_pending = False
            else:
                restore_mercenary = False
        if restore_mercenary:
            definition = load_sticker_definition(
                self.static_database_path, active_mercenary
            )
            if definition is not None and definition.kind == "mercenary":
                CharacterService._activate_mercenary(
                    self, s, definition, source="map transition restore"
                )
        # A PvP arena entry switched the pet off.  Leaving it is a normal map
        # load, so put it back; the mount crosses the transfer as a ride.
        CharacterService._restore_active_pet(self, s)

    @staticmethod
    def _log_initialization_summary(
            s: Session, state: PlayerInitializationState,
            world: PlayerInitializationWorld, commands: tuple,
            initialization: bytes) -> None:
        """Report what the finished initialization batch carried."""

        monster_encounter = world.monster_encounter
        monster_population = (
            "0"
            if monster_encounter is None
            else (
                f"{len(monster_encounter.actor_ids)} "
                f"(fixed={monster_encounter.fixed_monster_count}, "
                f"spawn_area={monster_encounter.spawn_area_monster_count}, "
                f"density_target="
                f"{monster_encounter.spawn_area_target_count})"
            )
        )
        map_access = state.map_access
        timed_challenges = next(
            (command.value for command in commands
             if command.command_id == 0x0083),
            None,
        )
        timed_challenge_counts = (
            "missing"
            if timed_challenges is None
            else (
                f"daily={len(timed_challenges.daily)}, "
                f"bonus={len(timed_challenges.weekly)}, "
                f"spender={len(timed_challenges.monthly)}"
            )
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] sent complete typed 0x85 player "
            f"initialization ({len(commands)} client-supported commands, "
            f"{len(initialization)} bytes, timed-challenges: "
            f"{timed_challenge_counts}), including InventoryInfo, "
            f"QuickSlots, QuickbarInfo, map entities and PlayerReady "
            f"for actor {LOCAL_PLAYER_ACTOR_ID} "
            f"(template row {state.template_row_index}, "
            f"spawn={state.spawn_position}, "
            f"unlocked_maps={len(state.unlocked_travel_maps)}, "
            f"stickerbook={len(s.gameplay_stickerbook_entries)}, "
            f"difficulty={map_access.map_difficulty}/"
            f"{map_access.scaling_difficulty}, "
            f"monster_level={map_access.monster_level}, "
            f"monsters={monster_population})"
        )

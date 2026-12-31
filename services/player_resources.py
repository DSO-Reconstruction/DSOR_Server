"""Authoritative player health/resource reconciliation and regeneration."""

from __future__ import annotations

import os
import sqlite3
import random
import time
from functools import lru_cache

from dso_server.runtime.context import *
from dso_server.runtime.transport import Session
from dso_server.gameplay.status_modifier_runtime import (
    evaluate_active_status_modifiers, load_status_modifier_catalog,
    snapshot_player_modifier_sources,
)


NECRO_SOUL_ENERGY_PER_NEARBY_MOB_DEATH = 3


def _reconciled_pool_value(
        previous_current: float, previous_maximum: float,
        new_maximum: float, *, minimum: float) -> float:
    """Preserve fullness across a max change; never turn a bonus into healing."""

    bounded_maximum = max(float(minimum), float(new_maximum))
    old_maximum = max(float(minimum), float(previous_maximum))
    old_current = max(float(minimum), float(previous_current))
    if old_current >= old_maximum:
        return bounded_maximum
    return min(bounded_maximum, old_current)


@lru_cache(maxsize=8)
def _resource_bound_effect_ids(database_path: str) -> frozenset[int]:
    """Effects a skill starts with ``OFF:noskillresource``.

    CONTRACT: they end once their holder's skill resource is spent.
    EVIDENCE (data): IronDwarf's skill_irondwarf_transform (and the CNY 2026
    set's set_cny2026_dwarf_iron_trans) is ``D:600 ... OFF:noskillresource``;
    its StartModifiers fill the steam (CurrSkillResource 1.0) and drain it
    (SkillResourceRegeneration -5 against the dwarf's +3), so the
    transformation lasts as long as its steam.
    FAILURE: without it the transformation stayed 600 s, the steam at 0 and
    draining: "steam does not regenerate" after an Iron Dwarf.
    UNVERIFIED: the retail client's OFF trigger was not traced; read from the
    column's own name and the drain it pairs with.
    """

    ids = set()
    try:
        with sqlite3.connect(
            f"file:{Path(database_path).as_posix()}?mode=ro", uri=True
        ) as database:
            rows = database.execute(
                "SELECT UserStatusEffects FROM _Template_Skill "
                "WHERE UserStatusEffects LIKE '%noskillresource%'"
            ).fetchall()
            for (column,) in rows:
                for raw in str(column or "").split(";"):
                    parts = [part.strip() for part in raw.split(",")]
                    if not any(
                        part.casefold() == "off:noskillresource"
                        for part in parts[1:]
                    ):
                        continue
                    row = database.execute(
                        "SELECT rowid - 1 FROM _Template_StatusEffect "
                        "WHERE Id=? LIMIT 1",
                        (parts[0],),
                    ).fetchone()
                    if row is not None:
                        ids.add(int(row[0]))
    except (OSError, sqlite3.Error):
        return frozenset()
    return frozenset(ids)


SKILL_START_EXCEPT = "skillstartexcept"


@lru_cache(maxsize=8)
def _skill_start_released_effects(
        database_path: str) -> tuple[dict[int, frozenset[str]], dict[int, str]]:
    """Effects a skill starts with ``OFF:SkillStartExcept<skill>``.

    Returns {effect id: the skill ids (casefolded) that keep it} and
    {skill index: its skill id}.
    CONTRACT: the effect ends when its holder starts any other skill.
    EVIDENCE (data): Rage Attack (``angrystrike``) starts Fanaticism
    (skill_angrystrike_buff_frenzy_attackspeed / _movementspeed, 5 stacks a
    status, D:5) with ``OFF:SkillStartExceptAngryStrike``; the retail client
    (release261_1024, user's recording 2026-11-04) drops both icons the frame
    Smash is pressed, at 10 stacks and at 1.
    FAILURE: without it Fanaticism's +105% attack speed carried into every
    other skill for its whole duration.
    """

    released: dict[int, set[str]] = {}
    skills: dict[int, str] = {}
    try:
        with sqlite3.connect(
            f"file:{Path(database_path).as_posix()}?mode=ro", uri=True
        ) as database:
            rows = database.execute(
                "SELECT UserStatusEffects FROM _Template_Skill "
                "WHERE UserStatusEffects LIKE '%OFF:SkillStartExcept%'"
            ).fetchall()
            for (column,) in rows:
                for raw in str(column or "").split(";"):
                    parts = [part.strip() for part in raw.split(",")]
                    keeps = {
                        part.partition(":")[2].strip().casefold()[
                            len(SKILL_START_EXCEPT):
                        ]
                        for part in parts[1:]
                        if part.partition(":")[0].strip().casefold() == "off"
                        and part.partition(":")[2].strip().casefold()
                        .startswith(SKILL_START_EXCEPT)
                    }
                    if not keeps:
                        continue
                    row = database.execute(
                        "SELECT rowid - 1 FROM _Template_StatusEffect "
                        "WHERE Id=? LIMIT 1",
                        (parts[0],),
                    ).fetchone()
                    if row is not None:
                        released.setdefault(int(row[0]), set()).update(keeps)
            if released:
                skills = {
                    int(index): str(skill_id or "").casefold()
                    for index, skill_id in database.execute(
                        "SELECT rowid - 1, Id FROM _Template_Skill"
                    )
                }
    except (OSError, sqlite3.Error):
        return {}, {}
    return (
        {effect: frozenset(keeps) for effect, keeps in released.items()},
        skills,
    )


@lru_cache(maxsize=128)
def _status_effect_wire_id(database_path: str, resource_id: str) -> int | None:
    """Resolve one static status resource to its zero-based client id."""

    try:
        with sqlite3.connect(
            f"file:{Path(database_path).as_posix()}?mode=ro", uri=True
        ) as database:
            row = database.execute(
                "SELECT rowid - 1 FROM _Template_StatusEffect WHERE Id=?",
                (str(resource_id),),
            ).fetchone()
    except (OSError, sqlite3.Error):
        return None
    return int(row[0]) if row is not None else None


class PlayerResourceService:
    """Own live vitality limits, skill payments, and resource regeneration."""

    @staticmethod
    def _apply_soul_affinity_overflow(
            s: Session, combat, *, stacks: int, server_tick: int,
            label: str) -> None:
        """Convert capped Soul Energy into its authored five-second buff."""

        count = min(50, max(0, int(stacks)))
        if count <= 0 or combat is None:
            return
        try:
            database_path = str(combat.encounter.static_database_path)
            with sqlite3.connect(
                f"file:{Path(database_path).as_posix()}?mode=ro", uri=True
            ) as database:
                definitions = LocalCombatState._load_victim_status_effects(
                    database, "necro_soul_affinity,C:1,D:5,DP:5"
                )
        except (AttributeError, OSError, sqlite3.Error, ValueError):
            return
        if definitions:
            effect_id = int(definitions[0].effect_id)
            with s.flow_lock:
                current_stacks = max(
                    (
                        int(entry.stack_index) + 1
                        for entry, expires_at
                        in s.gameplay_runtime_status_effects.values()
                        if int(entry.effect_id) == effect_id
                        and (
                            expires_at is None
                            or float(expires_at) > time.perf_counter()
                        )
                    ),
                    default=0,
                )
            CharacterService._send_player_skill_status_effects(
                s,
                (definitions[0],) * count,
                server_tick=int(server_tick),
                label=label,
            )
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] Soul Affinity overflow: "
                f"+{count} stack(s), "
                f"{min(50, current_stacks + count)}/50"
            )

    @staticmethod
    def _apply_player_soul_energy_gain(
            s: Session, amount: float, *, label: str,
            server_tick: int | None = None) -> float:
        """Commit one server-authored gain to this Soulweaver's Soul pool."""

        amount = max(0.0, float(amount))
        if amount <= 1e-6:
            return 0.0
        with s.flow_lock:
            combat = s.gameplay_combat_state
            character = s.gameplay_character
            inventory = s.gameplay_inventory
            if (
                combat is None or character is None or inventory is None
                or int(character.class_id) != 4
            ):
                return 0.0
            actor_id = int(
                s.gameplay_remote_actor_id
                or CharacterService._remote_actor_id(character.character_id)
            )
            tick = int(
                s.gameplay_chase_server_tick
                if server_tick is None else server_tick
            )
        with combat.lock:
            pool = combat.player_soul_resource.get(actor_id)
            if pool is None:
                return 0.0
            before = float(pool[0])
            current, _maximum, overflow = (
                combat.apply_player_soul_resource_delta(actor_id, amount)
            )
            health = combat.player_health.get(actor_id, [0])[0]
            resource = combat.player_resource.get(actor_id, [0.0])[0]
        with s.flow_lock:
            if (
                s.gameplay_combat_state is not combat
                or s.gameplay_inventory is not inventory
            ):
                return 0.0
            inventory.tertiary_resource = float(current)
        s.send_reliable_ordered(
            encode_actor_stats_update_batch(
                ActorStatsUpdate(int(health), float(resource), float(current)),
                actor_id=LOCAL_PLAYER_ACTOR_ID,
            ),
            track=True,
            label=label,
        )
        if overflow > 1e-6:
            CharacterService._apply_soul_affinity_overflow(
                s, combat, stacks=int(round(overflow)), server_tick=tick,
                label=f"{label}-soul-affinity",
            )
        CharacterService._request_account_save(s, "Soul Energy changed")
        return max(0.0, current - before) + overflow

    @staticmethod
    def _award_necro_soul_energy_from_enemy_deaths(
            s: Session, monsters) -> int:
        """Grant base Soul Energy for each nearby enemy death."""

        monsters = tuple(monsters)
        if not monsters:
            return 0
        # Normal gameplay kills have a world-loot allocator. Those deaths
        # create native Soul Spheres in the loot generation path; collecting
        # the sphere applies ``necro_soul_globe_pickup``. Keep a direct gain
        # only for minimal hosts that do not publish world loot.
        with s.flow_lock:
            if s.gameplay_world_loot_allocator is not None:
                return 0
        return PlayerResourceService._award_necro_soul_energy_from_death_positions(
            s,
            tuple(
                getattr(monster, "position", None)
                for monster in monsters
            ),
        )

    @staticmethod
    def _award_necro_soul_energy_from_enemy_player_death(
            s: Session, position) -> int:
        """PvP enemy kills give the base nearby-death Soul Energy only."""

        return PlayerResourceService._award_necro_soul_energy_from_death_positions(
            s, (position,), allow_match=True, energy_per_death=1,
        )

    @staticmethod
    def _award_necro_soul_energy_from_mark_applications(
            s: Session, resolutions) -> int:
        """Roll Wraith Master's 15% +5 Soul proc on direct mark hits."""

        mark_ids = {
            "necro_mortismark",
            "necro_mortismark_ce2026",
            "necro_mortismark_apply",
            "necro_mortismark_physical_apply",
            "necro_mortismark_apply_ce2026",
            "necro_mortismark_physical_apply_ce2026",
        }
        with s.flow_lock:
            combat = s.gameplay_combat_state
            character = s.gameplay_character
            if (
                combat is None or character is None
                or int(character.class_id) != 4
                or s.gameplay_match is not None
            ):
                return 0
            actor_id = int(
                s.gameplay_remote_actor_id
                or CharacterService._remote_actor_id(character.character_id)
            )
            database_path = str(combat.encounter.static_database_path)
        if not PlayerResourceService._active_necro_talent_stack(
            s, database_path, "necro_talent_wraith_master"
        ):
            return 0
        marked_hits = 0
        for resolution in tuple(resolutions):
            source_actor_id = int(
                getattr(resolution, "source_actor_id", None)
                or getattr(resolution, "attacker_actor_id", -1)
            )
            if source_actor_id not in {
                actor_id, LOCAL_PLAYER_ACTOR_ID,
            }:
                continue
            if any(
                str(getattr(effect, "resource_id", "")).casefold()
                in mark_ids
                for effect in getattr(
                    resolution, "victim_status_effects", ()
                )
            ):
                marked_hits += 1
        procs = sum(1 for _ in range(marked_hits) if random.random() < 0.15)
        if procs:
            CharacterService._apply_player_soul_energy_gain(
                s, float(procs * 5),
                label="necro-wraith-master-mark-soul",
            )
        return procs

    @staticmethod
    def _award_necro_soul_energy_from_death_positions(
            s: Session, positions, *, allow_match: bool = False,
            energy_per_death: int = NECRO_SOUL_ENERGY_PER_NEARBY_MOB_DEATH) -> int:
        energy = PlayerResourceService._necro_soul_energy_globe_count(
            s, positions, allow_match=allow_match,
            energy_per_death=energy_per_death,
        )
        if energy:
            CharacterService._apply_player_soul_energy_gain(
                s, float(energy), label="necro-nearby-enemy-death-soul",
            )
        return energy

    @staticmethod
    def _necro_soul_energy_globe_count(
            s: Session, positions, *, allow_match: bool = False,
            energy_per_death: int = NECRO_SOUL_ENERGY_PER_NEARBY_MOB_DEATH) -> int:
        """Count Soul Spheres from nearby eligible deaths."""

        positions = tuple(positions)
        if not positions:
            return 0
        with s.flow_lock:
            combat = s.gameplay_combat_state
            character = s.gameplay_character
            move = s.gameplay_last_move
            if (
                combat is None or character is None or move is None
                or int(character.class_id) != 4
                or (s.gameplay_match is not None and not allow_match)
            ):
                return 0
            player_position = combat.encounter.coordinate_frame.wire_to_world(
                move.relative_position
            )
            actor_id = int(
                s.gameplay_remote_actor_id
                or CharacterService._remote_actor_id(character.character_id)
            )
            database_path = str(combat.encounter.static_database_path)
        with combat.lock:
            active_archer = any(
                int(getattr(summon, "owner_actor_id", -1)) == actor_id
                and str(getattr(
                    getattr(summon, "definition", None),
                    "monster_template_id", "",
                )).casefold() == "minion_necro_skeleton_archer"
                and combat.player_summon_health.get(
                    int(summon.actor_id), [0]
                )[0] > 0
                for summon in combat.player_summons.values()
            )
        # The shipped Skeleton Archer attack range is 15 units; use it as the
        # authored proximity band for the Soul Energy “nearby death” trigger.
        nearby_positions = []
        for position in positions:
            if position is None or len(position) < 3:
                continue
            if LocalCombatState._distance(
                tuple(position), tuple(player_position)
            ) <= 15.0:
                nearby_positions.append(position)
        if not nearby_positions:
            return 0
        master_enabled = PlayerResourceService._active_necro_talent_stack(
            s, database_path, "necro_talent_wraith_master"
        )
        master_level = PlayerResourceService._active_necro_talent_stack(
            s, database_path, "necro_talent_wraith_master_lvl"
        )
        master_rank = max(1, master_level) if master_enabled else 0
        archer_node = PlayerResourceService._active_necro_talent_stack(
            s, database_path, "necro_talent_skill_cat_01_03"
        )
        if s.gameplay_match is not None:
            # Necro skill-tree talents and class masteries carrying
            # DisabledMatchPvP are inert in arenas; player kills still grant
            # the base point shown by the class resource tooltip.
            master_rank = 0
            archer_node = 0
        energy = len(nearby_positions) * max(0, int(energy_per_death))
        for _position in nearby_positions:
            if active_archer and archer_node and random.random() < 0.20:
                energy += 2
            if master_rank and random.random() < min(
                0.50, 0.10 + 0.10 * (master_rank - 1)
            ):
                # Each successful proc grants 2 extra Soul Energy.
                energy += 2
        return energy

    @staticmethod
    def _active_necro_talent_stack(
            s: Session, database_path: str, resource_id: str) -> int:
        effect_id = _status_effect_wire_id(
            str(database_path), str(resource_id)
        )
        if effect_id is None:
            return 0
        now = time.perf_counter()
        with s.flow_lock:
            entries = list(s.gameplay_persistent_status_effects.values())
            entries.extend(
                entry for entry, expiry
                in s.gameplay_runtime_status_effects.values()
                if expiry is None or float(expiry) >= now
            )
        return max(
            (
                max(1, int(getattr(entry, "stack_index", 0)) + 1)
                for entry in entries
                if int(getattr(entry, "effect_id", -1)) == int(effect_id)
            ),
            default=0,
        )

    @staticmethod
    def _end_player_runtime_effects(s: Session, matches, *, label: str) -> bool:
        """End the player's own running effects that ``matches`` selects.

        Each one is dropped with its timers, removed on the client with the
        retail no-details cleanup (also relayed to the viewers) and the vitals
        it changed are reconciled. Returns whether any ended.
        """

        from dso_server.services.item_set_programs import stop_item_set_effects
        tracked = getattr(s, "gameplay_item_set_programs", {})
        set_ids = {entry.effect_id for instance_id, (entry, _expiry)
                   in tuple(s.gameplay_runtime_status_effects.items())
                   if instance_id in tracked and matches(entry)}
        if set_ids:
            stop_item_set_effects(s, set_ids, server_tick=s.gameplay_chase_server_tick)
        timers = []
        removed = []
        with s.flow_lock:
            now = time.perf_counter()
            for instance_id, (entry, expires_at) in tuple(
                s.gameplay_runtime_status_effects.items()
            ):
                if expires_at is not None and expires_at <= now:
                    continue
                if not matches(entry):
                    continue
                s.gameplay_runtime_status_effects.pop(instance_id, None)
                for prefix in ("player-status-tick", "runtime-effect-expire"):
                    timer = s.gameplay_projectile_timers.pop(
                        (prefix, int(instance_id)), None
                    )
                    if timer is not None:
                        timers.append(timer)
                removed.append(entry)
            server_tick = int(s.gameplay_chase_server_tick) & 0xFFFFFFFF
            if removed:
                s.gameplay_disabled_feature_cache = None
        for timer in timers:
            timer.cancel()
        if not removed:
            return bool(set_ids)
        value = StatusEffect(False, tuple(
            CharacterService._consumable_cleanup_entry(
                entry, server_tick=server_tick
            )
            for entry in removed
        ))
        s.send_reliable_ordered(
            encode_status_effect_batch(value, actor_id=LOCAL_PLAYER_ACTOR_ID),
            track=True,
            label=label,
        )
        if s.gameplay_presence_callback is not None:
            s.gameplay_presence_callback(s, ("status_effects", (value,)))
        CharacterService._refresh_player_combat_vitals(
            s, inventory_changed=False
        )
        return True

    @staticmethod
    def _end_resource_bound_effects(s: Session) -> bool:
        """End the effects that last only while the skill resource does."""

        combat = s.gameplay_combat_state
        path = (
            combat.encounter.static_database_path
            if combat is not None else DEFAULT_STATIC_DB_PATH
        )
        ids = _resource_bound_effect_ids(str(path))
        if not ids:
            return False
        return CharacterService._end_player_runtime_effects(
            s,
            lambda entry: int(entry.effect_id) in ids,
            label="player-resource-exhausted",
        )

    @staticmethod
    def _end_skill_start_released_effects(s: Session, skill_index: int) -> bool:
        """End the effects another skill's start switches off."""

        combat = s.gameplay_combat_state
        path = (
            combat.encounter.static_database_path
            if combat is not None else DEFAULT_STATIC_DB_PATH
        )
        released, skills = _skill_start_released_effects(str(path))
        if not released:
            return False
        skill_id = skills.get(int(skill_index), "")
        ending = {
            effect for effect, keeps in released.items()
            if skill_id not in keeps
        }
        if not ending:
            return False
        return CharacterService._end_player_runtime_effects(
            s,
            lambda entry: int(entry.effect_id) in ending,
            label="player-skill-start-off",
        )

    @staticmethod
    def _refresh_player_combat_vitals(
            s: Session, *, inventory_changed: bool = True) -> None:
        """Refresh maxima/recovery and clamp both live pools."""

        combat = s.gameplay_combat_state
        character = s.gameplay_character
        inventory = s.gameplay_inventory
        if character is None or inventory is None:
            return
        character_id = int(getattr(character, "character_id", 0))
        if combat is None and character_id <= 0:
            # An actor-less inventory snapshot is not a live player and has
            # no valid ActorStatsUpdate target (used by offline tooling).
            return
        if inventory_changed:
            invalidate_player_combat_stats(s, inventory_changed=True)
        stats = calculate_player_combat_stats(
            combat.encounter.static_database_path
            if combat is not None else DEFAULT_STATIC_DB_PATH,
            cache_owner=s,
            class_name=CLASS_NAMES.get(int(character.class_id), "mage"),
            level=max(1, int(getattr(character, "level", 1))),
            inventory=inventory,
            modifier_sources=CharacterService._active_skill_modifier_sources(s),
        )
        CharacterService._refresh_admin_speed(s, stats=stats)
        actor_id = (
            s.gameplay_remote_actor_id
            or (
                CharacterService._remote_actor_id(character_id)
                if character_id > 0
                else (
                    combat.player_actor_id
                    if combat is not None else LOCAL_PLAYER_ACTOR_ID
                )
            )
        )
        if combat is None:
            previous_current = max(1, int(round(inventory.health_points)))
            previous_resource = max(
                0.0, float(inventory.secondary_resource)
            )
            current = min(
                int(stats.maximum_health),
                previous_current,
            )
            current_resource = min(
                float(stats.maximum_resource),
                previous_resource,
            )
            previous_soul = max(0.0, float(inventory.tertiary_resource))
            current_soul = min(
                float(stats.maximum_soul_resource), previous_soul
            )
            publish = (
                int(current) != previous_current
                or abs(float(current_resource) - previous_resource) > 1e-6
                or abs(current_soul - previous_soul) > 1e-6
            )
        else:
            with combat.lock:
                old_health = combat.player_health.get(
                    int(actor_id),
                    [int(stats.maximum_health), int(stats.maximum_health)],
                )
                old_resource = combat.player_resource.get(
                    int(actor_id),
                    [float(stats.maximum_resource)] * 2,
                )
                old_soul = combat.player_soul_resource.get(
                    int(actor_id),
                    [float(stats.maximum_soul_resource),
                     float(stats.maximum_soul_resource)],
                )
                previous = (
                    int(old_health[0]),
                    int(old_health[1]),
                    float(old_resource[0]),
                    float(old_resource[1]),
                    float(old_soul[0]),
                    float(old_soul[1]),
                )
                reconciled_health = _reconciled_pool_value(
                    previous[0],
                    previous[1],
                    stats.maximum_health,
                    minimum=0.0,
                )
                reconciled_resource = _reconciled_pool_value(
                    previous[2],
                    previous[3],
                    stats.maximum_resource,
                    minimum=0.0,
                )
                reconciled_soul = min(
                    float(stats.maximum_soul_resource),
                    max(0.0, previous[4]),
                )
                combat.register_player(
                    actor_id,
                    stats.maximum_health,
                    current_health=reconciled_health,
                    regeneration_fraction=stats.health_regeneration_fraction,
                    regeneration_absolute=stats.health_regeneration_absolute,
                    regeneration_interval=stats.health_regeneration_interval,
                    maximum_resource=stats.maximum_resource,
                    current_resource=reconciled_resource,
                    resource_regeneration_fraction=(
                        stats.resource_regeneration_fraction
                    ),
                    resource_regeneration_absolute=(
                        stats.resource_regeneration_absolute
                    ),
                    resource_regeneration_interval=(
                        stats.resource_regeneration_interval
                    ),
                    resource_regeneration_delay=(
                        stats.resource_regeneration_delay
                    ),
                    maximum_soul_resource=stats.maximum_soul_resource,
                    current_soul_resource=reconciled_soul,
                )
                current, maximum = combat.player_health[int(actor_id)]
                current_resource, maximum_resource = (
                    combat.player_resource[int(actor_id)]
                )
                current_soul, maximum_soul = combat.player_soul_resource[
                    int(actor_id)
                ]
            publish = previous != (
                int(current),
                int(maximum),
                float(current_resource),
                float(maximum_resource),
                float(current_soul),
                float(maximum_soul),
            )
        with s.flow_lock:
            if s.gameplay_inventory is not inventory:
                return
            inventory.health_points = float(current)
            inventory.secondary_resource = float(current_resource)
            inventory.tertiary_resource = float(current_soul)
        if publish:
            s.send_reliable_ordered(
                encode_actor_stats_update_batch(
                    ActorStatsUpdate(current, current_resource, current_soul),
                    actor_id=LOCAL_PLAYER_ACTOR_ID,
                ),
                track=True,
                label="player-vitals-reconciled",
            )

    @staticmethod
    def _restore_player_full_vitals_in_hub(s: Session) -> None:
        """Apply the town full-rest after map-entry bonuses are restored.

        Initialization performs its first rest before the active Shadow Soul
        is recreated. Its owner aura can raise maximum health afterward, so
        refresh stats and top off both authoritative pools once all
        initialization follow-ups have completed.
        """

        combat = s.gameplay_combat_state
        character = s.gameplay_character
        inventory = s.gameplay_inventory
        if combat is None or character is None or inventory is None:
            return
        map_id = str(s.gameplay_map or combat.encounter.map_id or "")
        try:
            ruleset = StaticGameDatabase(
                combat.encounter.static_database_path
            ).gameplay_map_ruleset(map_id)
        except (AttributeError, KeyError, OSError, ValueError):
            ruleset = 5 if map_id.casefold() in {
                "a0200_kingscity", "b1200_hub",
            } else 1
        if int(ruleset) != 5:
            return

        CharacterService._refresh_player_combat_vitals(
            s, inventory_changed=False,
        )
        actor_id = (
            s.gameplay_remote_actor_id
            or CharacterService._remote_actor_id(
                int(character.character_id)
            )
        )
        with combat.lock:
            health = combat.player_health.get(int(actor_id))
            resource = combat.player_resource.get(int(actor_id))
            if health is None:
                return
            previous_health = int(health[0])
            maximum_health = max(1, int(health[1]))
            previous_resource = (
                float(resource[0]) if resource is not None else 0.0
            )
            maximum_resource = (
                max(0.0, float(resource[1])) if resource is not None else 0.0
            )
            soul = combat.player_soul_resource.get(int(actor_id))
            current_soul = float(soul[0]) if soul is not None else 0.0
            health[0] = maximum_health
            if resource is not None:
                resource[0] = maximum_resource
            if int(actor_id) == int(combat.player_actor_id):
                combat.player_current_health = maximum_health
        current_resource = maximum_resource
        with s.flow_lock:
            if s.gameplay_inventory is not inventory:
                return
            inventory.health_points = float(maximum_health)
            if resource is not None:
                inventory.secondary_resource = current_resource
            inventory.tertiary_resource = current_soul

        recovered = maximum_health - previous_health
        if recovered > 0:
            CharacterService._send_player_heal_transition(
                s,
                current_health=maximum_health,
                maximum_health=maximum_health,
                recovered=recovered,
                server_tick=int(s.gameplay_chase_server_tick),
                label="hub-entry-full-rest",
                show_combat_text=False,
            )
        elif resource is not None and abs(
            current_resource - previous_resource
        ) > 1e-6:
            s.send_reliable_ordered(
                encode_actor_stats_update_batch(
                    ActorStatsUpdate(
                        maximum_health, current_resource, current_soul
                    ),
                    actor_id=LOCAL_PLAYER_ACTOR_ID,
                ),
                track=True,
                label="hub-entry-full-rest-stats-update",
            )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] restored hub vitals for character "
            f"{int(character.character_id)}: "
            f"health={maximum_health}/{maximum_health}, "
            f"resource={current_resource:g}/{maximum_resource:g}"
        )

    @staticmethod
    def _apply_player_skill_resource(
            s: Session, combat, *, skill_index: int,
            modifier_sources: tuple[object, ...], now: float,
            on_commit=None) -> bool:
        """Atomically pay/gain one cast and publish its exact resource pool.

        ``on_commit`` marks a successful debit before publication can fail.
        It runs under combat.lock and must only update caller-local state;
        callbacks must not take another lock or perform I/O.
        """

        with s.flow_lock:
            character = s.gameplay_character
            inventory = s.gameplay_inventory
            if character is None or s.gameplay_combat_state is not combat:
                return False
            # Production skill ingress always follows InventoryInfo. Minimal
            # protocol harnesses have no authoritative resource pool to debit.
            if inventory is None:
                return True
            actor_id = (
                s.gameplay_remote_actor_id
                or CharacterService._remote_actor_id(character.character_id)
            )
            class_name = CLASS_NAMES.get(int(character.class_id), "mage")
            level = max(1, int(getattr(character, "level", 1)))
        cost_fraction, gain_fraction = (
            combat.player_skill_resource_fractions(
                skill_index,
                modifier_sources=tuple(modifier_sources),
            )
        )
        soul_cost = combat.player_skill_soul_cost(
            skill_index, modifier_sources=tuple(modifier_sources)
        )
        # The client prices skills against the class's base pool for its
        # level, not the maximum pets and wisdom raise (see
        # LocalCombatState.apply_player_skill_resource).
        resource_pool = prime_player_combat_database(
            combat.encounter.static_database_path
        ).base_resource(class_name, level)
        if os.getenv("DSO_SKILL_TRACE", "0").strip().lower() in {"1", "true", "yes"}:
            # What a cast pays and which active effects priced it (Banner of
            # War's ResourceCost -100% is effect 5530).
            effect_ids = sorted({int(getattr(m, "effect_id", -1)) for m in modifier_sources
                                 if getattr(m, "effect_id", None) is not None})
            print(f"[skill-resource] skill {skill_index} cost {cost_fraction:.3f} "
                  f"gain {gain_fraction:.3f} soul={soul_cost:g} "
                  f"pool {resource_pool:g} effects {effect_ids}")
        if cost_fraction <= 0.0 and gain_fraction <= 0.0 and soul_cost <= 0.0:
            return True
        with combat.lock:
            accepted, current, _maximum, cost, gain = (
                combat.apply_player_skill_resource(
                    actor_id,
                    cost_fraction=cost_fraction,
                    gain_fraction=gain_fraction,
                    now=now,
                    resource_pool=resource_pool,
                    soul_cost=soul_cost,
                )
            )
            current_soul = combat.player_soul_resource.get(
                int(actor_id), [0.0, 0.0]
            )[0]
            if accepted and on_commit is not None:
                on_commit()
            current_health = combat.player_health.get(
                int(actor_id), [max(1, int(round(inventory.health_points)))]
            )[0]
        with s.flow_lock:
            if s.gameplay_inventory is not inventory:
                return False
            inventory.secondary_resource = float(current)
            inventory.tertiary_resource = float(current_soul)
        try:
            s.send_reliable_ordered(
                encode_actor_stats_update_batch(
                    ActorStatsUpdate(current_health, current, current_soul),
                    actor_id=LOCAL_PLAYER_ACTOR_ID,
                ),
                track=True,
                label=(
                    "player-skill-resource"
                    if accepted else "player-skill-resource-rejected"
                ),
            )
        finally:
            # A rejected cast, a generator, or a free cast never spent a
            # resource. Successful debits still proc if publication fails.
            if accepted and float(cost) > 0.0:
                from dso_server.services.item_set_events import dispatch_item_set_event
                dispatch_item_set_event(
                    s, "costskillresource",
                    server_tick=int(s.gameplay_chase_server_tick),
                    event_seed=int(skill_index),
                )
        if accepted:
            CharacterService._request_account_save(s, "skill resource changed")
            if float(current) <= 1e-6:
                CharacterService._end_resource_bound_effects(s)
        else:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] rejected skill index "
                f"{int(skill_index)}: resource={current:.0f}, "
                f"cost={cost:.0f}, gain={gain:.0f}"
            )
        if not accepted and soul_cost > 0.0:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] rejected skill index "
                f"{int(skill_index)}: Soul Energy="
                f"{current_soul:.0f}, cost={soul_cost:.0f}"
            )
        return bool(accepted)

    @staticmethod
    def _apply_player_resource_gain_on_damage(s: Session, resolution) -> float:
        """Apply active relative ResourceGainOnDamage programs to a hit.

        The Warrior Tank talent authors a relative gain of 0.5: each 1% of
        maximum health lost grants 0.5% of the rage pool. Resolving the amount
        from the live status program keeps the value owned by the database.
        """

        damage = max(0.0, float(getattr(resolution, "damage", 0)))
        if damage <= 0.0 or bool(getattr(resolution, "killed", False)):
            return 0.0
        with s.flow_lock:
            combat = s.gameplay_combat_state
            character = s.gameplay_character
            inventory = s.gameplay_inventory
            if combat is None or character is None or inventory is None:
                return 0.0
            actor_id = int(
                s.gameplay_remote_actor_id
                or CharacterService._remote_actor_id(character.character_id)
            )
        sources = CharacterService._active_skill_modifier_sources(s)
        gains = []
        for source in sources:
            effect_id = getattr(source, "effect_id", None)
            if effect_id is not None:
                programs = combat._status_modifier_program(int(effect_id))
                values = tuple(getattr(source, "values", ()))
            elif hasattr(source, "kind") and hasattr(source, "arguments"):
                programs = ((str(source.kind), tuple(source.arguments)),)
                values = ()
            else:
                continue
            for kind, arguments in programs:
                if (
                    str(kind).casefold() != "resourcegainondamage"
                    or len(arguments) < 2
                    or str(arguments[1]).casefold() != "relative"
                ):
                    continue
                amount = combat._modifier_amount(None, arguments[0], values)
                if amount is not None and float(amount) > 0.0:
                    gains.append(float(amount))
        if not gains:
            return 0.0

        with combat.lock:
            health = combat.player_health.get(int(actor_id))
            resource = combat.player_resource.get(int(actor_id))
            if health is None or resource is None:
                return 0.0
            maximum_health = max(
                1.0,
                float(health[1]),
                float(getattr(resolution, "maximum_health", 0)),
            )
            current_resource, maximum_resource = map(float, resource)
            soul = combat.player_soul_resource.get(int(actor_id))
            current_soul = float(soul[0]) if soul is not None else 0.0
            gain = damage / maximum_health * maximum_resource * sum(gains)
            updated = min(maximum_resource, current_resource + gain)
            recovered = updated - current_resource
            if recovered <= 1e-6:
                return 0.0
            resource[0] = updated
            now = time.perf_counter()
            combat.last_player_resource_change_at[int(actor_id)] = now
            combat.last_player_resource_regeneration_at[int(actor_id)] = now
            current_health = int(health[0])

        with s.flow_lock:
            if s.gameplay_inventory is not inventory:
                return 0.0
            inventory.secondary_resource = float(updated)
            inventory.tertiary_resource = current_soul
        s.send_reliable_ordered(
            encode_actor_stats_update_batch(
                ActorStatsUpdate(current_health, updated, current_soul),
                actor_id=LOCAL_PLAYER_ACTOR_ID,
            ),
            track=True,
            label="resource-gained-on-damage",
        )
        return recovered

    @staticmethod
    def _consume_active_essence(
            s: Session, combat, *, skill_index: int) -> bool:
        """Spend the active essence's ``AmmoCost`` for one accepted cast.

        Only the essence in the active ammunition slot burns; the parked one
        waits for the switch key. A stack smaller than the cost is used up
        rather than blocking the cast, matching the client's own bookkeeping.
        When the stack is gone its allocation is dropped, the combat stats are
        rebuilt so the damage factor and ammunition type stop applying, and
        the change is saved eagerly; ordinary decrements ride the coalesced
        save. Battlegrounds are exempt: essences do nothing there.

        Returns whether anything was spent.
        """

        if not ESSENCE_CONSUMPTION_ENABLED or combat is None:
            return False
        if getattr(s, "gameplay_match", None) is not None:
            return False
        cost = combat.player_skill_ammo_cost(skill_index)
        if cost <= 0:
            return False
        with s.flow_lock:
            inventory = s.gameplay_inventory
            character = s.gameplay_character
        if inventory is None or character is None:
            return False
        essence_id = next(
            (
                item_id
                for item_id, slots in active_equipment_slots(inventory).items()
                if ACTIVE_AMMUNITION_SLOT in slots
            ),
            None,
        )
        if essence_id is None:
            return False
        essence = next(
            (item for item in inventory.items if int(item.item_id) == essence_id),
            None,
        )
        if essence is None or int(essence.amount) <= 0:
            return False
        with s.flow_lock:
            modifiers = snapshot_player_modifier_sources(s)
        bonuses = evaluate_active_status_modifiers(
            load_status_modifier_catalog(combat.encounter.static_database_path),
            modifiers,
        )
        # Called only after ingress/cooldown/resource validation accepts the
        # cast. Roll once here, never during a preflight or a rejected cast.
        cost = bonuses.essence_cost(
            int(cost), roll=random.random() if bonuses.ignore_essence_cost > 0 else 1.0,
        )
        if cost <= 0:
            return False
        spent = min(int(cost), int(essence.amount))
        try:
            updated, delta, depleted = consume_equipped_stack(
                inventory, essence_id, spent
            )
        except ValueError as exc:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] could not spend essence "
                f"{essence.template_id!r}: {exc}"
            )
            return False
        with s.flow_lock:
            # Another inventory mutation won the race; keep this cast free
            # rather than spending from a snapshot that is no longer live.
            if s.gameplay_inventory is not inventory:
                return False
            s.gameplay_inventory = updated
        packet, packet_bits = encode_server_command_batch(
            (
                ServerCommand(
                    INVENTORY_INFO_COMMAND, delta, LOCAL_PLAYER_ACTOR_ID
                ),
            ),
            include_terminator=True,
        )
        CharacterService._send_world_loot_state_batch(
            s, packet, packet_bits, label="essence-consumed"
        )
        if depleted:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] essence {essence.template_id!r} "
                f"used up by skill index {int(skill_index)}"
            )
            # The damage factor and ammunition type came from this item.
            CharacterService._refresh_player_combat_vitals(s)
            CharacterService._request_account_save(
                s, "essence depleted", flush=True
            )
        else:
            # Debounce frequent per-cast essence writes; depletion, map
            # changes, and the periodic player DB flush still persist promptly.
            now = time.perf_counter()
            last_save = float(getattr(s, "_last_essence_save_at", 0.0) or 0.0)
            if now - last_save >= 5.0:
                s._last_essence_save_at = now
                CharacterService._request_account_save(s, "essence consumed")
        return True

    @staticmethod
    def _apply_player_status_resource(s: Session, definitions) -> None:
        """Apply immediate player skill-resource and Soul Energy effects."""

        definitions = tuple(definitions)
        has_skill = any(
            "currskillresource" in definition.modifier_kinds
            for definition in definitions
        )
        has_soul = any(
            "currsoulresource" in definition.modifier_kinds
            for definition in definitions
        )
        if not has_skill and not has_soul:
            return
        with s.flow_lock:
            combat = s.gameplay_combat_state
            character = s.gameplay_character
            inventory = s.gameplay_inventory
            if combat is None or character is None or inventory is None:
                return
            actor_id = (
                s.gameplay_remote_actor_id
                or CharacterService._remote_actor_id(character.character_id)
            )
        with combat.lock:
            resource = combat.player_resource.get(int(actor_id))
            soul = combat.player_soul_resource.get(int(actor_id))
            if (has_skill and resource is None) or (has_soul and soul is None):
                return
            current, maximum = resource if resource is not None else (0.0, 0.0)
            current_soul, maximum_soul = soul if soul is not None else (0.0, 0.0)
            delta = (
                combat.player_status_resource_delta(
                    definitions, maximum_resource=maximum
                ) if has_skill else 0.0
            )
            soul_delta = (
                combat.player_status_soul_resource_delta(
                    definitions, maximum_resource=maximum_soul
                ) if has_soul else 0.0
            )
            if abs(delta) <= 1e-6 and abs(soul_delta) <= 1e-6:
                return
            if resource is not None:
                current = min(float(maximum), max(0.0, float(current) + delta))
                resource[0] = current
            overflow = 0.0
            if soul is not None:
                current_soul, maximum_soul, overflow = (
                    combat.apply_player_soul_resource_delta(
                        int(actor_id), soul_delta
                    )
                )
            resource_now = time.perf_counter()
            if abs(delta) > 1e-6:
                combat.last_player_resource_change_at[int(actor_id)] = resource_now
                combat.last_player_resource_regeneration_at[int(actor_id)] = resource_now
            current_health = combat.player_health.get(
                int(actor_id), [max(1, int(round(inventory.health_points)))]
            )[0]
        with s.flow_lock:
            if s.gameplay_inventory is not inventory:
                return
            inventory.secondary_resource = float(current)
            inventory.tertiary_resource = float(current_soul)
        s.send_reliable_ordered(
            encode_actor_stats_update_batch(
                ActorStatsUpdate(current_health, current, current_soul),
                actor_id=LOCAL_PLAYER_ACTOR_ID,
            ),
            track=True,
            label="player-status-resource",
        )
        if overflow > 1e-6:
            CharacterService._apply_soul_affinity_overflow(
                s, combat, stacks=int(round(overflow)),
                server_tick=int(s.gameplay_chase_server_tick),
                label="necro-status-soul-affinity",
            )

    @staticmethod
    def _apply_base_resource_regeneration(
            target_sessions, resource_regeneration) -> None:
        """Publish class resource regeneration/decay without combat text."""

        latest_by_actor = {
            int(actor_id): float(current)
            for actor_id, current, _maximum, _delta in resource_regeneration
        }
        for actor_id, current_resource in latest_by_actor.items():
            target_session = target_sessions.get(actor_id)
            if target_session is None:
                continue
            # The health beside it is the combat's own: monster blows do not
            # write inventory.health_points, so that mirror still held the
            # health from before them and every tick refilled the HUD.
            # FAILURE: "la barre de vie ... le client la met a 100% alors que
            #   je prends des degats".
            combat = target_session.gameplay_combat_state
            live = None
            live_soul = None
            if combat is not None:
                with combat.lock:
                    live = combat.player_health.get(actor_id)
                    live = None if live is None else int(live[0])
                    soul = combat.player_soul_resource.get(int(actor_id))
                    live_soul = None if soul is None else float(soul[0])
            with target_session.flow_lock:
                inventory = target_session.gameplay_inventory
                if inventory is None:
                    continue
                inventory.secondary_resource = current_resource
                if live_soul is not None:
                    inventory.tertiary_resource = live_soul
                if live is not None:
                    inventory.health_points = float(live)
                # A resource tick must not republish the pre-Kill inventory
                # snapshot as a heal while the client is showing a corpse.
                current_health = (
                    0 if target_session.gameplay_death_pending
                    else max(0, int(round(inventory.health_points)))
                )
                current_soul = float(inventory.tertiary_resource)
            target_session.send_reliable_ordered(
                encode_actor_stats_update_batch(
                    ActorStatsUpdate(
                        current_health, current_resource, current_soul
                    ),
                    actor_id=LOCAL_PLAYER_ACTOR_ID,
                ),
                track=True,
                label="passive-resource-regeneration",
            )
            if current_resource <= 1e-6:
                CharacterService._end_resource_bound_effects(target_session)


__all__ = ["PlayerResourceService"]

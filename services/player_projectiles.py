"""Delayed authoritative player projectile impact resolution."""

from __future__ import annotations

from dso_server.runtime.context import *
from dso_server.runtime.transport import Session
from dso_server.gameplay.status_modifier_runtime import (
    snapshot_active_status_entries,
)
from dso_server.gameplay.equipment_drop_buffs import (
    premium_equipment_drop_buff_active,
)
from dso_server.gameplay.mortis_arena import (
    MAP_ID as MORTIS_MAP,
    UNBOUND as MORTIS_FINAL_FORM,
)

def location_effect_waits_for_hit(visual, geometry) -> bool:
    """Is this location effect left out of the cast, for a hit to place?

    No skill authors ON:Hit on a location effect, but one with no ON loads as
    "hit". It still belongs to the skill's own spot: where Singularity or a
    turret was aimed, or around an Earthquake's caster, monster or no monster.
    Only an actor-targeted skill has no spot but the actor it strikes, which
    is where Deadly Blow's talent explosion goes off.
    """

    trigger = normalize_socket_trigger(visual.trigger)
    if trigger in ("kill", "hitcritical"):
        return True
    return (
        trigger == "hit"
        and geometry is not None
        and geometry.targeting_type.casefold() == "actor"
    )


def _location_effect_follows_hit(
    visual, geometry, travel_distance, authored_chance, *, projectile=False,
) -> bool:
    """Does a skill's location effect start at the monster it just hit?

    A bullet lands only the effect a talent switched on at its impact
    (``LocalCombatState.hit_placed_location_auras``), also on a monster it
    struck point-blank, with no travel left. One switched on with a partial
    chance is rolled by the caller: Forgotten Glory's ``addLE,SimpleShot,
    item_pw_sigrismarr_dwarf_turret_bonus_aura_t2,C:0.6,ON:Hit`` ("60% chance
    that hits with Quick Shot ...") was never placed at all.
    """

    if visual.chance <= 0.0 or normalize_socket_trigger(visual.trigger) != "hit":
        return False
    if projectile or travel_distance > 0.0:
        return visual.chance > authored_chance
    return location_effect_waits_for_hit(visual, geometry)


class PlayerProjectileService:
    @staticmethod
    def _player_impact_socket_events(
            pending, resolution, *, source_actor_id: int,
            low_health: bool, low_health_casts: set) -> tuple:
        """Describe proc events for one impact without sending packets.

        Hit/critical/kill describe the attacker's impact on a target.
        HitFrost is wearer-side (the wearer was hit while frozen), so it is
        dispatched from the incoming-damage path instead. HitLowHealth is a
        cast event and is emitted only for the first resolved target of a cast.
        """

        event_seed = (
            int(pending.cast_id)
            + int(pending.projectile_index) * 257
            + int(pending.impact_index)
        )
        skill_index = int(pending.skill_index)
        hit_position = tuple(float(value) for value in resolution.position)
        damage_range = (
            max(0.0, float(pending.player_minimum_damage)),
            max(0.0, float(pending.player_maximum_damage)),
        )
        if not any(damage_range):
            damage_range = None
        events = [(
            "hit", resolution.server_tick, event_seed, skill_index,
            hit_position, damage_range,
        )]
        cast_key = (int(source_actor_id), int(pending.cast_id))
        if low_health and cast_key not in low_health_casts:
            low_health_casts.add(cast_key)
            events.append(
                (
                    "hitlowhealth", resolution.server_tick, event_seed,
                    skill_index, hit_position, damage_range,
                )
            )
        if resolution.critical_hit:
            events.append(
                (
                    "hitcritical", resolution.server_tick, event_seed,
                    skill_index, hit_position, damage_range,
                )
            )
        if resolution.killed:
            events.append((
                "kill", resolution.server_tick, event_seed, skill_index,
                hit_position, damage_range,
            ))
        return tuple(events)

    @staticmethod
    def _schedule_bullet_explosion(
            s: Session, combat, explosion, receivers, *,
            position, owner_actor_id: int, cast_id: int, skill_index: int,
            player_damage_range, server_tick: int,
            critical_hit_chance: float = 0.0,
            critical_damage_multiplier: float = 2.0,
            extra_delay: float = 0.0) -> None:
        """Set off a bullet's explosion its authored delay after the hit.

        Explosive Arrow hits, then explodes 0.1 s later: the monsters inside
        take the arrow and, afterwards, the explosion as a hit of its own
        (``LocalCombatState.delayed_bullet_explosions``).  ``extra_delay``
        postpones the whole sequence by the projectile's travel time so a PvP
        explosion is anchored to the arrow's landing, not to the cast.
        """

        travel = max(0.0, float(extra_delay))
        delay_seconds = explosion.delay_ticks / SERVER_TICKS_PER_SECOND + travel
        travel_ticks = round(travel * SERVER_TICKS_PER_SECOND)
        timer_key = (
            "bullet-explosion", int(owner_actor_id), int(cast_id),
            int(explosion.effect_id),
        )
        with s.flow_lock:
            generation = s.gameplay_chase_generation
            old_timer = s.gameplay_projectile_timers.pop(timer_key, None)
            timer = s.gameplay_deadline_timer(
                delay_seconds,
                CharacterService._resolve_bullet_explosion,
                args=(s, generation, timer_key, combat, explosion, tuple(receivers)),
                kwargs={
                    "position": tuple(position),
                    "owner_actor_id": int(owner_actor_id),
                    "cast_id": int(cast_id),
                    "skill_index": int(skill_index),
                    "player_damage_range": tuple(player_damage_range),
                    "critical_hit_chance": float(critical_hit_chance),
                    "critical_damage_multiplier": float(critical_damage_multiplier),
                    "server_tick": (
                        int(server_tick) + int(explosion.delay_ticks)
                        + travel_ticks
                    ) & 0xFFFFFFFF,
                },
            )
            timer.daemon = True
            s.gameplay_projectile_timers[timer_key] = timer
        if old_timer is not None:
            old_timer.cancel()
        timer.start()

    @staticmethod
    def _resolve_bullet_explosion(
            s: Session, generation: int, timer_key, combat, explosion,
            receivers, *, position, owner_actor_id: int, skill_index: int,
            player_damage_range, server_tick: int, cast_id: int = 0,
            critical_hit_chance: float = 0.0,
            critical_damage_multiplier: float = 2.0) -> None:
        with s.flow_lock:
            s.gameplay_projectile_timers.pop(timer_key, None)
            if (
                not s.connected
                or generation != s.gameplay_chase_generation
                or s.gameplay_combat_state is not combat
            ):
                return
        with combat.lock:
            resolutions, applications = combat.explode_player_location_aura(
                explosion, receivers, position=position,
                owner_actor_id=owner_actor_id, skill_index=skill_index,
                player_damage_range=player_damage_range,
                cast_id=cast_id,
                critical_hit_chance=critical_hit_chance,
                critical_damage_multiplier=critical_damage_multiplier,
                server_tick=server_tick,
            )
        # The explosion aura walks monsters only; enemy players inside the
        # radius have to be struck through the PvP pipeline.
        CharacterService._schedule_pvp_ground_strike(
            s, combat, explosion, tuple(receivers), position=position,
            damage_range=player_damage_range, server_tick=server_tick,
        )
        owners = {int(owner_actor_id): s}
        # A damaging hit carries its effects; only the others need sending.
        struck = {int(resolution.target_actor_id) for resolution in resolutions}
        applications = tuple(
            application for application in applications
            if int(application.target_actor_id) not in struck
        )
        if applications:
            CharacterService._dispatch_location_aura_applications(
                owners, applications
            )
        if resolutions:
            CharacterService._dispatch_player_owned_resolutions(
                combat, owners, resolutions
            )

    @staticmethod
    def _schedule_point_bullet_landing(
            s: Session, combat, plan, skill, *, player_position,
            target_position, owner_actor_id: int, player_damage_range,
            cast_started_at: float) -> None:
        """Arm a thrown bomb's explosions for the moment it lands.

        They go off at the landing point whether a monster stands there or
        not, and catch one that walked in during the fuse, so the cast arms
        them rather than a monster's impact
        (``LocalCombatState.point_bullet_explosions``).
        """

        explosions = tuple(
            explosion
            for explosion in combat.point_bullet_explosions(plan.geometry)
            # One roll per cast, as the hit-placed auras.
            if combat._effect_applies(
                explosion, cast_id=int(skill.cast_id), killed=False,
            )
        )
        if not explosions:
            return
        landing = combat.point_bullet_landing(
            plan, player_position, target_position
        )
        if landing is None:
            return
        position, delay_seconds = landing
        armed = []
        for explosion in explosions:
            own_children = combat.location_aura_child_ids(
                explosion.resource_id
            )
            armed.append((explosion, tuple(
                effect if explosion.chance >= 1.0
                else replace(effect, chance=1.0)
                for effect in plan.geometry.location_status_effects
                if effect.resource_id in own_children
                and (effect.chance >= 1.0 or effect.chance == explosion.chance)
            )))
        timer_key = (
            "point-bullet-landing", int(owner_actor_id), int(skill.cast_id),
        )
        with s.flow_lock:
            generation = s.gameplay_chase_generation
            old_timer = s.gameplay_projectile_timers.pop(timer_key, None)
            timer = s.gameplay_deadline_timer(
                delay_seconds,
                CharacterService._land_point_bullet,
                args=(s, generation, timer_key, combat, tuple(armed)),
                kwargs={
                    "position": tuple(position),
                    "owner_actor_id": int(owner_actor_id),
                    "cast_id": int(skill.cast_id),
                    "skill_index": int(skill.skill_index),
                    "player_damage_range": tuple(player_damage_range),
                    "server_tick": (
                        int(skill.server_tick)
                        + round(delay_seconds * SERVER_TICKS_PER_SECOND)
                    ) & 0xFFFFFFFF,
                    "round_token": CharacterService._pvp_round_token(s),
                },
            )
            timer.absolute_deadline = float(cast_started_at) + delay_seconds
            timer.daemon = True
            s.gameplay_projectile_timers[timer_key] = timer
        if old_timer is not None:
            old_timer.cancel()
        timer.start()

    @staticmethod
    def _land_point_bullet(
            s: Session, generation: int, timer_key, combat, armed, *,
            position, owner_actor_id: int, cast_id: int, skill_index: int,
            player_damage_range, server_tick: int, round_token=None) -> None:
        """The bomb is down: publish its explosions and light their fuses."""

        with s.flow_lock:
            s.gameplay_projectile_timers.pop(timer_key, None)
            if (
                not s.connected
                or generation != s.gameplay_chase_generation
                or s.gameplay_combat_state is not combat
                or (round_token is not None
                    and round_token != CharacterService._pvp_round_token(s))
            ):
                return
        # Visual only, starting after its delay: the client plays each aura's
        # own sequences (dwarf_grenade_explode when the D:0 damage aura ends)
        # while the fuses below land the receivers once.
        CharacterService._publish_player_location_visuals(
            s, combat, tuple(explosion for explosion, _receivers in armed),
            position=position, yaw=0.0, server_tick=server_tick,
            owner_actor_id=owner_actor_id, cast_id=cast_id,
            source_skill_index=skill_index, visual_only=True,
        )
        for explosion, receivers in armed:
            if receivers:
                CharacterService._schedule_bullet_explosion(
                    s, combat, explosion, receivers, position=position,
                    owner_actor_id=owner_actor_id, cast_id=cast_id,
                    skill_index=skill_index,
                    player_damage_range=player_damage_range,
                    server_tick=server_tick,
                )

    @staticmethod
    def _resolve_player_projectile_group(
            s: Session, generation: int, timer_keys,
            due_at: float) -> None:
        """Resolve one equal-deadline impact group through one callback.

        The logical keys remain individually addressable in the session, but
        a multi-target cast wakes the bounded scheduler only once.  Resolve
        through the existing single-impact entry point so packet ordering,
        loot, status effects, and exact-deadline batching stay centralized.
        """

        ordered_keys = tuple(timer_keys)
        replacement_timer = None
        selected_key = None
        with s.flow_lock:
            combat_candidate = s.gameplay_combat_state
            if combat_candidate is None:
                for timer_key in ordered_keys:
                    s.gameplay_projectile_timers.pop(timer_key, None)
                return
            if (
                not s.connected
                or generation != s.gameplay_chase_generation
            ):
                return
        now = time.perf_counter()
        with combat_candidate.lock:
            matching_keys = tuple(
                timer_key
                for timer_key in ordered_keys
                if (
                    (
                        pending := combat_candidate.
                        pending_runtime_player_hits.get(timer_key)
                    ) is not None
                    and abs(float(pending.due_at) - float(due_at)) <= 1e-9
                )
            )
            missing_keys = tuple(
                timer_key
                for timer_key in ordered_keys
                if timer_key not in combat_candidate.pending_runtime_player_hits
            )
            if not matching_keys:
                remaining = None
            else:
                remaining = float(due_at) - now

        if not matching_keys:
            with s.flow_lock:
                if (
                    s.connected
                    and generation == s.gameplay_chase_generation
                    and s.gameplay_combat_state is combat_candidate
                ):
                    for timer_key in missing_keys:
                        s.gameplay_projectile_timers.pop(timer_key, None)
            return

        if remaining is not None and remaining > 0.001:
            replacement_timer = s.gameplay_deadline_timer(
                remaining,
                CharacterService._resolve_player_projectile_group,
                args=(
                    s,
                    generation,
                    matching_keys,
                    float(due_at),
                ),
            )
            replacement_timer.daemon = True
            installed = False
            with s.flow_lock:
                if (
                    s.connected
                    and generation == s.gameplay_chase_generation
                    and s.gameplay_combat_state is combat_candidate
                ):
                    for timer_key in matching_keys:
                        s.gameplay_projectile_timers[timer_key] = (
                            replacement_timer
                        )
                    installed = True
            if not installed:
                replacement_timer.cancel()
                return
        else:
            with s.flow_lock:
                if (
                    not s.connected
                    or generation != s.gameplay_chase_generation
                    or s.gameplay_combat_state is not combat_candidate
                ):
                    return
            selected_key = matching_keys[0]
        if replacement_timer is not None:
            replacement_timer.start()
            return
        if selected_key is None:
            return
        CharacterService._resolve_player_projectile(
            s,
            generation,
            selected_key[1],
            selected_key[0],
            selected_key[2],
        )

    @staticmethod
    def _resolve_player_projectile(
            s: Session, generation: int, cast_id: int,
            source_actor_id: int | None = None,
            impact_index: int = 0) -> None:
        """Apply one queued player hit when its database travel time elapses."""

        now = time.perf_counter()
        replacement_timer = None
        timer_key = (
            (int(source_actor_id), int(cast_id), int(impact_index))
            if source_actor_id is not None
            else int(cast_id)
        )
        with s.flow_lock:
            combat_candidate = s.gameplay_combat_state
            if combat_candidate is None:
                s.gameplay_projectile_timers.pop(timer_key, None)
                return
            visible_actor_positions = dict(
                getattr(s, "gameplay_delivered_monster_positions", {})
            )
            if (
                not s.connected
                or generation != s.gameplay_chase_generation
            ):
                s.gameplay_projectile_timers.pop(timer_key, None)
                return
        combat = combat_candidate
        resolution_state = 'missing'
        resolved_timer_keys = ()
        with combat.lock:
            pending = (
                combat.pending_runtime_player_hits.get(timer_key)
                if source_actor_id is not None
                else combat.pending_player_hits.get(cast_id)
            )
            if pending is None:
                remaining = None
            else:
                remaining = (
                    combat.runtime_player_hit_remaining(
                        source_actor_id,
                        cast_id,
                        impact_index,
                        now=now,
                        visible_actor_positions=visible_actor_positions,
                    )
                    if source_actor_id is not None
                    else pending.due_at - now
                )
            if pending is not None and remaining is not None:
                if remaining > 0.001:
                    resolution_state = 'reschedule'
                else:
                    due_candidates = [(timer_key, pending)]
                    if source_actor_id is not None:
                        # Only targets with the exact same authored arrival
                        # form one command batch. A late worker must not pull
                        # an independently-authored impact forward.
                        due_candidates.extend(
                            (candidate_key, candidate)
                            for candidate_key, candidate in tuple(
                                combat.pending_runtime_player_hits.items()
                            )
                            if (
                                candidate_key != timer_key
                                and candidate_key[0] == int(source_actor_id)
                                and candidate_key[1] == int(cast_id)
                                and abs(
                                    candidate.due_at - pending.due_at
                                ) <= 1e-9
                            )
                        )
                        due_candidates.sort(key=lambda item: item[0][2])
                    resolved = []
                    for candidate_key, candidate in due_candidates:
                        candidate_resolution = (
                            combat.resolve_runtime_player_hit(
                                source_actor_id,
                                cast_id,
                                candidate_key[2],
                                now=max(now, candidate.due_at),
                            )
                            if source_actor_id is not None
                            else combat.resolve_player_hit(
                                cast_id, now=max(now, candidate.due_at)
                            )
                        )
                        if candidate_resolution is not None:
                            resolved.append((candidate, candidate_resolution))
                    resolved_pairs = tuple(resolved)
                    resolved_timer_keys = tuple(
                        candidate_key for candidate_key, _ in due_candidates
                    )
                    resolution_state = 'resolved'

        if resolution_state == 'reschedule':
            replacement_timer = s.gameplay_deadline_timer(
                remaining,
                CharacterService._resolve_player_projectile,
                args=(
                    s,
                    generation,
                    cast_id,
                    source_actor_id,
                    impact_index,
                ),
            )
            replacement_timer.daemon = True
            installed = False
            with s.flow_lock:
                if (
                    s.connected
                    and generation == s.gameplay_chase_generation
                    and s.gameplay_combat_state is combat
                ):
                    s.gameplay_projectile_timers[timer_key] = replacement_timer
                    installed = True
            if not installed:
                replacement_timer.cancel()
                return
        elif resolution_state == 'missing':
            with s.flow_lock:
                if (
                    generation == s.gameplay_chase_generation
                    and s.gameplay_combat_state is combat
                ):
                    s.gameplay_projectile_timers.pop(timer_key, None)
            return
        else:
            cancelled_timers = []
            with s.flow_lock:
                if (
                    not s.connected
                    or generation != s.gameplay_chase_generation
                    or s.gameplay_combat_state is not combat
                ):
                    return
                for resolved_key in resolved_timer_keys:
                    candidate_timer = s.gameplay_projectile_timers.pop(
                        resolved_key, None
                    )
                    if candidate_timer is not None:
                        cancelled_timers.append(candidate_timer)
                encounter = s.gameplay_monster_encounter
                character = s.gameplay_character
            for candidate_timer in cancelled_timers:
                candidate_timer.cancel()
        if replacement_timer is not None:
            replacement_timer.start()
            return
        if not resolved_pairs or encounter is None:
            return

        dispatches = []
        socket_events = []
        low_health_socket_casts = set()
        socket_low_health = bool(
            source_actor_id is not None
            and CharacterService._player_is_low_health(s)
        )
        # Caster-side effects are cast transactions, not target
        # transactions.  A multi-projectile/AOE cast may resolve dozens of
        # targets at one authored deadline; sending the same user effect once
        # per target flooded RakNet's ordered stream and made Hit delivery
        # visibly stall behind duplicate status commands.
        batched_user_effects = {}
        per_target_speed_effects = []
        batched_user_effect_tick = 0
        killed_monsters = []
        effective_pairs = tuple(
            (pending, resolution)
            for pending, resolution in resolved_pairs
            if not bool(getattr(resolution, "damage_immune", False))
        )
        # A status-only impact (Mind Control, Singularity, Frost Wind) lands
        # effects, it does not strike: damage-dealing on-hit procs stay out.
        striking_pairs = tuple(
            (pending, resolution)
            for pending, resolution in effective_pairs
            if int(resolution.damage) > 0
        )
        if source_actor_id is not None and striking_pairs:
            # Caster-targeted set rules carry their own authored trigger.
            # `ON:SkillStart` ones were already sent when the cast went out;
            # only the target events this batch actually satisfied belong here.
            impact_triggers = ["hit"]
            if any(
                resolution.critical_hit
                for _pending, resolution in striking_pairs
            ):
                impact_triggers.append("hitcritical")
            if any(
                resolution.killed for _pending, resolution in striking_pairs
            ):
                impact_triggers.append("kill")
            for skill_index in dict.fromkeys(
                int(pending.skill_index)
                for pending, _resolution in striking_pairs
            ):
                for definition in CharacterService._item_set_user_proc_effects(
                    s, skill_index, triggers=tuple(impact_triggers)
                ):
                    batched_user_effects.setdefault(
                        int(definition.effect_id), definition
                    )
            for definition in CharacterService._item_set_trigger_effects(
                s, "hit"
            ):
                batched_user_effects.setdefault(
                    int(definition.effect_id), definition
                )
            if any(resolution.killed for _pending, resolution in striking_pairs):
                for definition in CharacterService._item_set_trigger_effects(
                    s, "kill"
                ):
                    batched_user_effects.setdefault(
                        int(definition.effect_id), definition
                    )
        triggered_hit_auras = set()
        for pending, resolution in resolved_pairs:
            loot_generation = None
            if resolution.killed:
                monster = combat.monsters[resolution.target_actor_id]
                killed_monsters.append(monster)
                class_name = CLASS_NAMES.get(
                    int(getattr(character, 'class_id', 1)), 'mage'
                )
            # Several AOE impacts resolve on independent timer threads, and
            # multiplayer sessions share the same client-side item-manager
            # index space. Prefer the map-global allocator installed by the
            # runtime. Standalone protocol tests retain the local locked
            # fallback.
                allocator = s.gameplay_world_loot_allocator
                try:
                    if allocator is not None:
                        loot_generation = allocator(
                            s,
                            encounter=encounter,
                            monster=monster,
                            class_name=class_name,
                            player_level=max(
                                1, int(getattr(character, 'level', 1))
                            ),
                            position=resolution.position,
                            position_projector=lambda candidate: (
                                combat.ground_loot_position(
                                    resolution.target_actor_id,
                                    candidate,
                                )
                            ),
                        )
                    elif (
                        str(encounter.map_id).casefold() == MORTIS_MAP
                        and str(monster.template_id).casefold()
                        != MORTIS_FINAL_FORM
                    ):
                        # Minimal embedded hosts can omit the world-loot
                        # allocator; keep Mortis' earlier scripted forms
                        # rewardless there as well.
                        loot_generation = None
                    else:
                        with s.flow_lock:
                            next_item_id = s.gameplay_next_item_id
                            map_difficulty = s.gameplay_map_difficulty
                            map_access_id = str(
                                getattr(s, 'gameplay_map_access_id', None)
                                or getattr(
                                    s, 'gameplay_map_access_group_id', None
                                )
                                or ''
                            )
                            scaling_difficulty = (
                                s.gameplay_scaling_difficulty
                            )
                            status_effects = snapshot_active_status_entries(
                                s.gameplay_persistent_status_effects,
                                s.gameplay_timed_status_effect_expiries,
                                s.gameplay_runtime_status_effects,
                                s.gameplay_item_set_effects,
                                s.gameplay_socket_effects,
                            )
                            socket_evaluation = (
                                s.gameplay_socket_effect_evaluation
                            )
                        loot_generation = generate_monster_loot(
                            encounter.static_database_path,
                            monster.template_id,
                            class_name=class_name,
                            player_level=max(
                                1, int(getattr(character, 'level', 1))
                            ),
                            monster_level=max(1, int(monster.level)),
                            position=resolution.position,
                            next_item_id=next_item_id,
                            force_drops=FORCE_LOOT_DROPS_FOR_TESTING,
                            map_difficulty=max(
                                int(map_difficulty),
                                int(scaling_difficulty),
                            ),
                            map_access_id=map_access_id,
                            premium_equipment_drop_buff_active=(
                                premium_equipment_drop_buff_active(
                                    encounter.static_database_path,
                                    status_effects,
                                )
                            ),
                            extra_boss_gems=int(
                                getattr(
                                    socket_evaluation,
                                    "boss_bonus_gems",
                                    0,
                                )
                            ),
                            extra_boss_clovers=int(
                                getattr(
                                    socket_evaluation,
                                    "boss_bonus_clovers",
                                    0,
                                )
                            ),
                            position_projector=lambda candidate: (
                                combat.ground_loot_position(
                                    resolution.target_actor_id,
                                    candidate,
                                )
                            ),
                        )
                        loot_generation = apply_socket_drop_amounts(
                            socket_evaluation,
                            loot_generation,
                        )
            # Loot is a consequence of a lethal hit, not part of committing
            # that hit. A malformed loot row or map projection must never
            # suppress the authoritative Hit/Kill response to the client.
                except Exception as exc:
                    print(
                        f"[{GAMEPLAY_SERVICE_NAME}] loot generation "
                        f"failed for {monster.template_id!r}; combat "
                        f"resolution will still be sent: "
                        f"{type(exc).__name__}: {exc}"
                    )
                if loot_generation is not None:
                    with s.gameplay_world_loot_position_lock:
                        drops = ()
                        if s.gameplay_presence_callback is None:
                            # Multiplayer presence installs the authoritative
                            # generation into every viewer, including the source.
                            # Pre-inserting it here allowed an auto-pickup to
                            # remove an item before presence inserted it a second
                            # time, respawning the same runtime id.
                            drops = CharacterService._separate_world_loot_positions(
                                s, loot_generation.drops,
                            )
                        with s.flow_lock:
                            if generation != s.gameplay_chase_generation:
                                return
                            s.gameplay_next_item_id = max(
                                s.gameplay_next_item_id,
                                loot_generation.next_item_id,
                            )
                            if s.gameplay_presence_callback is None:
                                s.gameplay_world_loot.update(
                                    {drop.item.item_id: drop for drop in drops}
                                )

            resolution_label = (
                "player-lethal-hit"
                if resolution.killed
                else "player-hit-monster"
            )
            if source_actor_id is not None:
                if bool(getattr(resolution, "damage_immune", False)):
                    dispatches.append(
                        (resolution, "player-hit-immune", loot_generation)
                    )
                    continue
                wearer_low_health = socket_low_health
                frost_hit = combat.monster_has_status_group(
                    resolution.target_actor_id,
                    ("frost", "freeze"),
                    now=time.perf_counter(),
                )
                if int(resolution.damage) > 0:
                    socket_events.extend(
                        CharacterService._player_impact_socket_events(
                            pending,
                            resolution,
                            source_actor_id=int(source_actor_id),
                            low_health=socket_low_health,
                            low_health_casts=low_health_socket_casts,
                        )
                    )
                for definition in pending.user_status_effects:
                    if (
                        normalize_socket_trigger(definition.trigger)
                        in (
                            {
                                "", "hit", "kill", "hitcritical",
                                "hitlowhealth", "hitfrost",
                            }
                            if resolution.killed
                            else {
                                "", "hit", "hitcritical",
                                "hitlowhealth", "hitfrost",
                            }
                        )
                        and combat._effect_applies(
                            definition,
                            cast_id=(
                                pending.cast_id
                                + pending.projectile_index * 257
                                + pending.impact_index
                            ),
                            killed=resolution.killed,
                            critical_hit=bool(resolution.critical_hit),
                            low_health=wearer_low_health,
                            frost_hit=frost_hit,
                        )
                    ):
                        if definition.resource_id == "skill_mightystab_buff_attackspeed":
                            per_target_speed_effects.append((definition, resolution.server_tick))
                        else:
                            batched_user_effects.setdefault(
                                int(definition.effect_id), definition
                            )
                batched_user_effect_tick = max(
                    batched_user_effect_tick,
                    int(resolution.server_tick),
                )
                if pending.skill_index >= 0:
                    skill_geometry = combat._load_player_skill_geometry(pending.skill_index)
                    if skill_geometry is not None:
                        active_sources = CharacterService._active_skill_modifier_sources(s)
                        if active_sources:
                            skill_geometry = combat._modified_player_skill_geometry(
                                skill_geometry, active_sources
                            )
                        unmodified_geometry = combat._load_player_skill_geometry(pending.skill_index)
                        unmod_chances = {
                            v.resource_id: v.chance
                            for v in unmodified_geometry.location_visual_effects
                        } if unmodified_geometry is not None else {}
                        # A bomb's explosions belong to its landing: Frozen
                        # Master's frost explosion, raised above its authored
                        # chance, also went off on each monster beside it.
                        landing = {
                            v.resource_id
                            for v in combat.point_bullet_explosions(skill_geometry)
                        }
                        hit_location_visuals = tuple(
                            v for v in skill_geometry.location_visual_effects
                            if v.resource_id not in landing
                            and _location_effect_follows_hit(
                                v, skill_geometry, pending.travel_distance,
                                unmod_chances.get(v.resource_id, 0.0),
                                projectile=pending.projectile_velocity > 0.0,
                            )
                        )
                        if hit_location_visuals:
                            hit_location_receivers = tuple(
                                e for e in skill_geometry.location_status_effects
                                if e.chance > 0.0 and normalize_socket_trigger(e.trigger) in ("", "hit")
                            )
                            for visual_def in hit_location_visuals:
                                aura_key = (pending.cast_id, visual_def.resource_id)
                                if aura_key in triggered_hit_auras:
                                    continue
                                triggered_hit_auras.add(aura_key)
                                # One roll per cast, as the set procs: a
                                # piercing shot must not roll once per enemy.
                                if not combat._effect_applies(
                                    visual_def, cast_id=pending.cast_id,
                                    killed=resolution.killed,
                                ):
                                    continue
                                # Only its own children: Marking Wave's 10 m
                                # mark aura also dealt Explosive Arrow's
                                # explosion to everything it reached.
                                own_children = combat.location_aura_child_ids(
                                    visual_def.resource_id
                                )
                                # The children carry the rule's chance, which
                                # the aura just rolled; a child authored with
                                # a chance of its own stays out, as before.
                                placed_receivers = tuple(
                                    e if visual_def.chance >= 1.0 else replace(e, chance=1.0)
                                    for e in hit_location_receivers
                                    if e.resource_id in own_children
                                    and (e.chance >= 1.0 or e.chance == visual_def.chance)
                                )
                                CharacterService._schedule_player_location_visuals(
                                    s,
                                    combat,
                                    (visual_def,),
                                    position=resolution.position,
                                    yaw=0.0,
                                    server_tick=int(resolution.server_tick),
                                    owner_actor_id=int(source_actor_id),
                                    cast_id=int(pending.cast_id ^ pending.impact_index),
                                    delay_seconds=0.0,
                                    receiver_status_effects=placed_receivers,
                                    source_skill_index=int(pending.skill_index),
                                    player_damage_range=(
                                        pending.player_minimum_damage,
                                        pending.player_maximum_damage,
                                    ),
                                )
                                loc_resolutions, loc_applications = combat.apply_player_location_auras(
                                    now=time.perf_counter(),
                                    server_tick=int(resolution.server_tick),
                                )
                                # A receiver that deals no damage (Marking
                                # Wave's mark) has no resolution to carry it.
                                # Without player positions this pass also
                                # "ends" owners' own ground buffs; the next
                                # tick restores those, so only monsters', and
                                # a minion's from this aura (the turret's ice
                                # shot; its despawn hold is the tick's).
                                placed_ids = {e.resource_id for e in placed_receivers}
                                monster_applications = tuple(
                                    a for a in loc_applications
                                    if not a.remove
                                    and (int(a.target_actor_id) in combat.monsters
                                         or (int(a.target_actor_id) in combat.player_summons
                                             and {e.resource_id for e in a.status_effects}
                                             <= placed_ids))
                                )
                                if monster_applications:
                                    CharacterService._dispatch_location_aura_applications(
                                        {int(source_actor_id): s},
                                        monster_applications,
                                    )
                                if loc_resolutions:
                                    CharacterService._dispatch_player_owned_resolutions(
                                        combat,
                                        {int(source_actor_id): s},
                                        loc_resolutions,
                                    )
                        for explosion in (
                            combat.delayed_bullet_explosions(skill_geometry)
                            if pending.projectile_velocity > 0.0 else ()
                        ):
                            aura_key = (pending.cast_id, explosion.resource_id)
                            if aura_key in triggered_hit_auras:
                                continue
                            triggered_hit_auras.add(aura_key)
                            own_children = combat.location_aura_child_ids(
                                explosion.resource_id
                            )
                            CharacterService._schedule_bullet_explosion(
                                s,
                                combat,
                                explosion,
                                tuple(
                                    e for e in skill_geometry.location_status_effects
                                    if e.chance >= 1.0 and e.resource_id in own_children
                                ),
                                position=resolution.position,
                                owner_actor_id=int(source_actor_id),
                                cast_id=int(pending.cast_id),
                                skill_index=int(pending.skill_index),
                                player_damage_range=(
                                    pending.player_minimum_damage,
                                    pending.player_maximum_damage,
                                ),
                                critical_hit_chance=pending.critical_hit_chance,
                                critical_damage_multiplier=(
                                    pending.critical_damage_multiplier
                                ),
                                server_tick=int(resolution.server_tick),
                            )
            dispatches.append(
                (resolution, resolution_label, loot_generation)
            )
        if socket_events:
            CharacterService._dispatch_socket_event_batch(
                s, tuple(socket_events)
            )
        for definition, tick in per_target_speed_effects:
            CharacterService._send_player_skill_status_effects(
                s, (definition,), server_tick=tick,
                label="mightystab-hit-speed-stack",
            )
        from dso_server.services.talent_events import (
            dispatch_kill_talents, route_talent_user_effects,
        )
        impact_user_effects = route_talent_user_effects(
            s, tuple(batched_user_effects.values()),
            server_tick=batched_user_effect_tick,
        )
        if impact_user_effects:
            CharacterService._send_player_skill_status_effects(
                s,
                impact_user_effects,
                server_tick=batched_user_effect_tick,
                label="player-skill-impact-status-effects",
            )
        CharacterService._apply_player_damage_healing(
            s,
            tuple(item[0] for item in dispatches),
            label="player-life-leech",
        )
        CharacterService._apply_player_kill_healing(
            s,
            tuple(item[0] for item in dispatches),
            label="player-kill-heal",
        )
        dispatch_kill_talents(s, tuple(item[0] for item in dispatches))
        if (
            source_actor_id is not None
            and s.gameplay_presence_callback is not None
        ):
            if len(dispatches) == 1:
                resolution, resolution_label, loot_generation = dispatches[0]
                event = (
                    "player_combat_resolution",
                    resolution,
                    resolution_label,
                    loot_generation,
                )
            else:
                event = (
                    "player_combat_resolutions",
                    tuple(dispatches),
                )
            s.gameplay_presence_callback(s, event)
        else:
            CharacterService._send_combat_resolutions(
                s,
                tuple(item[0] for item in dispatches),
                label="player-hit-batch",
            )
            if any(
                loot_generation is not None and loot_generation.drops
                for _resolution, _label, loot_generation in dispatches
            ):
                CharacterService._reconcile_world_loot_visibility(
                    s,
                    label="world-loot-spawn",
                )
                for _resolution, _label, loot_generation in dispatches:
                    if bool(getattr(
                        loot_generation,
                        "dragan_first_clear_reward",
                        False,
                    )):
                        CharacterService._confirm_dragan_great_hall_first_clear(
                            self, s, loot_generation,
                        )
        if (getattr(s, "gameplay_match", None) is not None
                and getattr(s, "gameplay_match_callback", None) is not None):
            # Battleground objectives score damage dealt to team structures.
            s.gameplay_match_callback(s, ("match_monster_damage", tuple(
                (int(item[0].target_actor_id), int(item[0].damage))
                for item in dispatches
            )))
        if killed_monsters:
            CharacterService._award_monster_kill_xp(
                s,
                tuple(killed_monsters),
                database_path=encounter.static_database_path,
            )
            CharacterService._notify_monsters_killed(
                s, tuple(killed_monsters)
            )
        for (pending, resolution), dispatch in zip(
            resolved_pairs, dispatches
        ):
            loot_generation = dispatch[2]
            if (
                loot_generation is not None
                and loot_generation.drops
                and VERBOSE_PACKET_LOGGING
            ):
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] spawned "
                    f"{len(loot_generation.drops)} database-resolved world "
                    f"drop(s) from "
                    f"{loot_generation.profile.loot_list_id!r}: "
                    f"{[(drop.item.item_id, drop.item.template_id, drop.item.amount, drop.item.rarity) for drop in loot_generation.drops]}"
                )
            if VERBOSE_PACKET_LOGGING:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] applied BulletSkill "
                    f"index={pending.skill_index}, cast={pending.cast_id}, "
                    f"target={resolution.target_actor_id}, "
                    f"damage={resolution.damage}, "
                    f"health={resolution.current_health}/"
                    f"{resolution.maximum_health}, killed={resolution.killed}"
                )
        if source_actor_id is not None:
            CharacterService._schedule_impact_child_bounces(
                s,
                combat,
                generation,
                int(source_actor_id),
                resolved_pairs,
            )

    @staticmethod
    def _schedule_impact_child_bounces(
            s: Session, combat, generation: int, source_actor_id: int,
            resolved_pairs) -> None:
        """Spawn homing bounce hits for ImpactChildSpawn bullets (e.g. BoneSpikes talent 01_02)."""

        chains = getattr(s, "_impact_child_chains", None)
        if chains is None:
            chains = {}
            s._impact_child_chains = chains
        active_sources = None
        database_path = str(combat.encounter.static_database_path)
        for pending, resolution in resolved_pairs:
            key = (
                int(source_actor_id),
                int(pending.cast_id),
                int(pending.impact_index),
            )
            chain_meta = chains.pop(key, None)
            if chain_meta is not None:
                child_bullet_id, spawn_count, remaining_bounces, visited = (
                    chain_meta
                )
                if remaining_bounces <= 0 or not child_bullet_id:
                    continue
                next_index = int(pending.impact_index) + 100
            else:
                skill_geometry = combat._load_player_skill_geometry(
                    int(pending.skill_index)
                )
                if skill_geometry is None:
                    continue
                if active_sources is None:
                    active_sources = (
                        CharacterService._active_skill_modifier_sources(s)
                    )
                if active_sources:
                    skill_geometry = combat._modified_player_skill_geometry(
                        skill_geometry, active_sources
                    )
                child_bullet_id = str(
                    getattr(skill_geometry, "impact_child_spawn", "") or ""
                ).strip()
                spawn_count = max(
                    0,
                    int(
                        getattr(
                            skill_geometry, "impact_child_spawn_count", 0
                        ) or 0
                    ),
                )
                reproduction_count = min(
                    5,
                    max(
                        0,
                        int(
                            getattr(
                                skill_geometry, "reproduction_count", 0
                            ) or 0
                        ),
                    ),
                )
                if (
                    not child_bullet_id
                    or spawn_count <= 0
                    or reproduction_count <= 0
                ):
                    continue
                remaining_bounces = reproduction_count
                visited = frozenset({int(resolution.target_actor_id)})
                next_index = 100 + int(pending.impact_index) * 10
            CharacterService._enqueue_impact_child_bounce(
                s,
                combat,
                generation,
                source_actor_id,
                pending,
                tuple(float(v) for v in resolution.position),
                child_bullet_id,
                spawn_count,
                remaining_bounces=remaining_bounces,
                visited=visited,
                next_impact_index=next_index,
                database_path=database_path,
            )

    @staticmethod
    def _enqueue_impact_child_bounce(
            s: Session, combat, generation: int, source_actor_id: int,
            pending, origin_position: tuple[float, float, float],
            child_bullet_id: str, spawn_count: int, *,
            remaining_bounces: int, visited: frozenset[int],
            next_impact_index: int, database_path: str) -> None:
        """Select nearby unvisited enemies and queue homing child impacts."""

        from dso_server.gameplay.local_combat_state import PendingPlayerHit
        from dso_server.persistence import readonly_db

        database = readonly_db.connect(database_path)
        row = database.execute(
            "SELECT COALESCE(ImpactChildSpawn, ''), "
            "COALESCE(ImpactChildSpawnCount, 0), "
            "COALESCE(TargetSearchRadius, 0), "
            "COALESCE(Velocity, 0), "
            "COALESCE(LifeTime, 0), "
            "COALESCE(BulletRadius, 0), "
            "COALESCE(MotionType, 'Homing') "
            "FROM _Template_SkillBullet WHERE Id=? LIMIT 1",
            (str(child_bullet_id),),
        ).fetchone()
        if row is None:
            return
        next_child_id = str(row[0] or "").strip()
        next_spawn_count = max(0, int(row[1] or 0))
        search_radius = max(0.0, float(row[2] or 0.0)) or 5.0
        velocity = max(1.0, float(row[3] or 0.0))
        lifetime = max(0.1, float(row[4] or 0.0))
        bullet_radius = max(0.0, float(row[5] or 0.0))
        motion_type = str(row[6] or "Homing")

        now = time.perf_counter()
        with combat.lock:
            candidates = []
            for actor_id, pos in combat.monster_positions.items():
                aid = int(actor_id)
                if aid in visited:
                    continue
                if combat.monster_health.get(actor_id, 0) <= 0:
                    continue
                dx = float(pos[0]) - float(origin_position[0])
                dz = float(pos[2]) - float(origin_position[2])
                distance = math.hypot(dx, dz)
                if distance <= search_radius:
                    candidates.append((distance, aid, pos))
            if not candidates:
                return
            candidates.sort(key=lambda item: item[0])
            chosen = candidates[:max(1, int(spawn_count))]
            scheduled = []
            for offset, (distance, target_id, target_pos) in enumerate(chosen):
                child_impact_index = int(next_impact_index) + offset
                timer_key = (
                    int(source_actor_id),
                    int(pending.cast_id),
                    child_impact_index,
                )
                if timer_key in combat.pending_runtime_player_hits:
                    continue
                delay = min(lifetime, max(0.04, distance / velocity))
                inv_dist = 1.0 / distance if distance > 1e-6 else 0.0
                direction = (
                    (float(target_pos[0]) - float(origin_position[0])) * inv_dist,
                    (float(target_pos[2]) - float(origin_position[2])) * inv_dist,
                )
                child_pending = PendingPlayerHit(
                    cast_id=int(pending.cast_id),
                    target_actor_id=int(target_id),
                    skill_index=int(pending.skill_index),
                    due_at=now + delay,
                    impact_tick=(
                        int(pending.impact_tick)
                        + max(1, round(delay * SERVER_TICKS_PER_SECOND))
                    ),
                    distance=distance,
                    travel_distance=distance,
                    emit_delay=0.0,
                    victim_status_effects=pending.victim_status_effects,
                    source_actor_id=int(source_actor_id),
                    projectile_index=int(pending.projectile_index),
                    impact_index=child_impact_index,
                    target_hit_count=1,
                    user_status_effects=pending.user_status_effects,
                    origin=origin_position,
                    direction=direction,
                    emitted_at=now,
                    spawn_sweep_distance=0.0,
                    projectile_velocity=velocity,
                    projectile_radius=bullet_radius,
                    maximum_range=search_radius,
                    motion_type=motion_type,
                    damage_modifier=float(pending.damage_modifier),
                    player_minimum_damage=float(pending.player_minimum_damage),
                    player_maximum_damage=float(pending.player_maximum_damage),
                    damage_type=str(pending.damage_type),
                    critical_hit_chance=float(pending.critical_hit_chance),
                    critical_damage_multiplier=float(
                        pending.critical_damage_multiplier
                    ),
                    rift_force_echo_chance=float(
                        pending.rift_force_echo_chance
                    ),
                    rift_force_echo_multiplier=float(
                        pending.rift_force_echo_multiplier
                    ),
                )
                combat.pending_runtime_player_hits[timer_key] = child_pending
                scheduled.append((timer_key, child_impact_index, delay, target_id))

        if not scheduled:
            return
        chains = getattr(s, "_impact_child_chains", None)
        if chains is None:
            chains = {}
            s._impact_child_chains = chains
        for timer_key, child_impact_index, delay, target_id in scheduled:
            if remaining_bounces > 1 and next_child_id and next_spawn_count > 0:
                chains[timer_key] = (
                    next_child_id,
                    next_spawn_count,
                    remaining_bounces - 1,
                    visited | {int(target_id)},
                )
            timer = s.gameplay_deadline_timer(
                delay,
                CharacterService._resolve_player_projectile,
                args=(
                    s,
                    generation,
                    int(pending.cast_id),
                    int(source_actor_id),
                    child_impact_index,
                ),
            )
            timer.daemon = True
            installed = False
            with s.flow_lock:
                if (
                    s.connected
                    and generation == s.gameplay_chase_generation
                    and s.gameplay_combat_state is combat
                ):
                    s.gameplay_projectile_timers[timer_key] = timer
                    installed = True
            if installed:
                timer.start()
            else:
                chains.pop(timer_key, None)
                with combat.lock:
                    combat.pending_runtime_player_hits.pop(timer_key, None)
                timer.cancel()

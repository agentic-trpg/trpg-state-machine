"""Verify closed ordinary walking results before the shared combat adoption."""

from itertools import pairwise

from dnd5e_engine import evaluation_delta as delta
from dnd5e_engine.evaluation_effects import EffectState
from dnd5e_engine.evaluation_movement import timed_walk_bonuses, walk_speed
from dnd5e_engine.evaluation_region_effect import supports_fixed_combat_regions
from dnd5e_engine.evaluation_shield import has_shield, retained_shield_walk_failure
from dnd5e_engine.evaluation_speed_effects import (
    has_speed_effects,
    is_bound_attack_speed_effect,
    speed_effect_support_failure,
    speed_with_effects,
)
from dnd5e_engine.evaluation_state import CharacterStateV2, MovementLedgerState
from dnd5e_engine.evaluation_world_spell_modifiers import world_spell_combat_modifiers
from dnd5e_engine.events import ActorMoved

from .errors import StateMachineError
from .instance_data import passage_index
from .package import canonical_json


def _invalid(message):
    """Report a malformed walking proposal without committing a rules refusal."""
    raise StateMachineError("invalid_rule_result", message)


def refresh_world_walk_modifier(world, sid, effect):
    """Refresh one movement mirror after a supported elapsed walk modifier changes."""
    if not any(change.key == "system.attributes.movement.walk" for change in effect.changes):
        return
    try:
        world_spell_combat_modifiers((effect,))
    except ValueError:
        return
    target = effect.target_id
    ledger_json = world.combats.active_movement_ledger(sid, target)
    if ledger_json is None:
        return
    ledger = MovementLedgerState.model_validate_json(ledger_json)
    if ledger.active_mode != "walk":
        return
    remaining = tuple(
        EffectState.model_validate_json(canonical_json(data))
        for data in world.characters.effects.for_targets(sid, (target,))
    )
    facts = world.characters.rule_actors(sid, (target,))[target]
    actor = CharacterStateV2.model_validate_json(canonical_json(facts))
    if len(remaining) == 1 and is_bound_attack_speed_effect(remaining[0], world.loader):
        speed = speed_with_effects(actor, remaining, ledger.active_mode)
    else:
        try:
            bonus, _ = world_spell_combat_modifiers(remaining).get(target, (0, None))
        except ValueError:
            return
        speed = walk_speed(actor, bonus)
    budget = ledger.remaining(speed)
    if budget != actor.movement_remaining:
        world.characters.update_rule_metadata(sid, target, "movement_remaining", budget)


def ordinary_walk_changes(request, result, *, loader):
    """Bind the event and guarded position, expenditure and budget to the fixed route.

    RE owns routing, pricing and reaction admission. The host correlates the
    event and guarded changes. The write scope checks current World route dependencies.
    """
    snapshot, actor_id = request.state_snapshot, request.actor_id
    combat = snapshot.combat_state
    retained_shield = has_shield(snapshot)
    if retained_shield and (
        loader is None or retained_shield_walk_failure(snapshot, loader) is not None
    ):
        _invalid("Walking result requires the bound retained Shield graph")
    operations = {type(op): op for op in result.state_delta.operations}
    if (
        len(result.state_delta.operations) != 3
        or operations.keys()
        != {delta.PositionUpdate, delta.MovementLedgerUpdate, delta.ActionBudgetUpdate}
        or result.rng_transition.state_changed
        or combat.ended
        or combat.initiative_ids[combat.current_turn_index] != actor_id
        or combat.pending_reactions
    ):
        _invalid("Ordinary walk must change only its mover's position and movement budget")
    position = operations[delta.PositionUpdate]
    ledger = operations[delta.MovementLedgerUpdate]
    budget = operations[delta.ActionBudgetUpdate]
    if (
        position.actor_id != actor_id
        or position.combat_id != combat.combat_id
        or position.scene_id != snapshot.scene_state.scene_id
        or position.expected != combat.actor_zone[actor_id]
        or position.value != request.payload.target_zone_id
        or position.value in combat.actor_zone.values()
        or ledger.actor_id != actor_id
        or ledger.expected != combat.movement_ledgers[actor_id]
        or ledger.expected.active_mode != "walk"
        or budget.actor_id != actor_id
    ):
        _invalid("Walking edit differs from the requested actor, scene, route or ledger")
    actor = next(actor for actor in snapshot.character_states if actor.entity_id == actor_id)
    if actor_id in combat.dead_ids or not actor.is_alive or actor.hp_current <= 0:
        _invalid("Incapacitated actor cannot walk")
    events = result.proposed_events
    distance = (len(position.path) - 1) * snapshot.scene_state.grid.cell_size_ft
    if (
        len(events) != 1
        or not isinstance(event := events[0], ActorMoved)
        or event.actor_id != actor_id
        or event.from_zone != position.expected
        or event.to_zone != position.value
        or event.path != position.path
        or event.forced
        or event.movement_mode != "walk"
        or event.distance_ft != distance
        or event.movement_cost_ft < distance
    ):
        _invalid("Walking event differs from the adopted route")
    try:
        if retained_shield:
            speed = walk_speed(actor)
        elif has_speed_effects(snapshot):
            if loader is None or speed_effect_support_failure(snapshot, loader) is not None:
                _invalid("Walking result requires the bound speed effect graph")
            speed = speed_with_effects(actor, snapshot.effect_states)
        else:
            bonus = (
                0
                if loader is not None and supports_fixed_combat_regions(snapshot, loader)
                else timed_walk_bonuses(snapshot).get(actor_id, 0)
            )
            speed = walk_speed(actor, bonus)
        expected_ledger = ledger.expected.spend(
            cost_ft=event.movement_cost_ft,
            distance_ft=distance,
            mode="walk",
            effective_speed=speed,
        )
    except ValueError as exc:
        raise StateMachineError(
            "invalid_rule_result", "Walking route or allowance differs"
        ) from exc
    expected_budget = delta.AttackBudgetState.model_validate(
        {field: getattr(actor, field) for field in delta.AttackBudgetState.model_fields}
    )
    remaining = expected_ledger.remaining(speed)
    if (
        actor.movement_remaining != ledger.expected.remaining(speed)
        or ledger.value != expected_ledger
        or budget.expected != expected_budget
        or budget.value != expected_budget.model_copy(update={"movement_remaining": remaining})
    ):
        _invalid("Walking expenditure or remaining budget differs from the route")
    return (
        ("position", actor_id, "cell", position),
        ("ledger", actor_id, "movement", ledger.value.model_dump(mode="json")),
        ("actor", actor_id, "movement_remaining", remaining),
    )


def reactive_walk_route_changes(request, result, position, ledger, moved, *, loader):
    """Guard completed route segments around one RE-resolved opportunity interruption."""
    snapshot, actor_id = request.state_snapshot, request.actor_id
    state = snapshot.combat_state
    actor = next(a for a in snapshot.character_states if a.entity_id == actor_id)
    grid = snapshot.scene_state.grid
    if (
        position.actor_id != actor_id
        or position.combat_id != state.combat_id
        or position.scene_id != snapshot.scene_state.scene_id
        or position.expected != state.actor_zone[actor_id]
        or any(
            cell == position.value and identity != actor_id
            for identity, cell in state.actor_zone.items()
        )
        or ledger.actor_id != actor_id
        or ledger.expected != state.movement_ledgers[actor_id]
        or ledger.expected.active_mode != "walk"
        or not 1 <= len(moved) <= 2
    ):
        _invalid("Reactive route differs from the fixed mover and ledger")
    completed = [position.expected]
    total_cost = total_distance = 0
    for event in moved:
        if (
            not isinstance(event, ActorMoved)
            or event.actor_id != actor_id
            or event.forced
            or event.movement_mode != "walk"
            or event.from_zone != completed[-1]
            or len(event.path) < 2
            or event.path[0] != event.from_zone
            or event.path[-1] != event.to_zone
            or event.distance_ft != (len(event.path) - 1) * grid.cell_size_ft
            or event.movement_cost_ft < event.distance_ft
        ):
            _invalid("Reactive route segment differs from its paid movement event")
        completed.extend(event.path[1:])
        total_cost += event.movement_cost_ft
        total_distance += event.distance_ft
    if tuple(completed) != position.path or completed[-1] != position.value:
        _invalid("Reactive route segments do not reconstruct the adopted path")
    if has_speed_effects(snapshot):
        if loader is None or speed_effect_support_failure(snapshot, loader) is not None:
            _invalid("Reactive route requires the bound speed effect graph")
        speed = speed_with_effects(actor, snapshot.effect_states)
    else:
        bonus = (
            0
            if loader is not None and supports_fixed_combat_regions(snapshot, loader)
            else timed_walk_bonuses(snapshot).get(actor_id, 0)
        )
        speed = walk_speed(actor, bonus)
    try:
        expected = ledger.expected.spend(
            cost_ft=total_cost,
            distance_ft=total_distance,
            mode="walk",
            effective_speed=speed,
        )
    except ValueError as exc:
        raise StateMachineError(
            "invalid_rule_result", "Reactive route overspends movement"
        ) from exc
    if ledger.value != expected:
        _invalid("Reactive route ledger differs from its completed segments")
    return (
        (
            ("position", actor_id, "cell", position),
            ("ledger", actor_id, "movement", ledger.value.model_dump(mode="json")),
        ),
        speed,
    )


def require_walk_route(world, sid, position):
    """Validate live path edges and return supported source membership transitions.

    The command's OCC and fixed snapshot checks have already matched the current
    map. Reuse its prepared topology and query only the proposed path's cells.
    """
    scene = position.scene_id
    grid = world.facts.maps.scene(sid, scene).grid.topology
    path = position.path
    if any(grid.edge_distance(start, end) is None for start, end in pairwise(path)):
        _invalid("Walking route contains an invalid grid edge")
    reached = set(path[1:])
    relevant = reached.copy()
    for start, end in pairwise(path):
        x, y = start.split(",")
        end_x, end_y = end.split(",")
        if x != end_x and y != end_y:
            relevant.update((f"{x},{end_y}", f"{end_x},{y}"))
    if world.closed_combat_passage_cells(sid, scene, cells=relevant):
        raise StateMachineError("movement.capability", "Route crosses a closed doorway")
    passages = passage_index(world.store, sid)
    _, occupants = world.grid.reader.region_occupants(sid, scene, relevant)
    terrain_candidates = set()
    for oid, cell, blocks in occupants:
        if oid in passages.by_door:
            continue  # Shared doors occupy their thresholds, independent of the object anchor.
        if blocks:
            raise StateMachineError("movement.capability", "Route crosses a live blocker")
        if cell in reached and not grid.is_difficult_terrain(cell):
            terrain_candidates.add((oid, cell))
    terrain_doors = {
        oid
        for cell in reached
        if not grid.is_difficult_terrain(cell)
        for oid in passages.doors_by_threshold.get((scene, cell), ())
    }
    if any(
        cell in world.objects.spatial.project(sid, oid, None).difficult_terrain_cells
        for oid, cell in terrain_candidates
    ) or any(
        world.objects.spatial.project(sid, oid, None).difficult_terrain_cells
        for oid in terrain_doors
    ):
        raise StateMachineError("movement.capability", "Route crosses unpriced difficult terrain")
    environment = world.environment
    if world.objects.mechanisms.has_armed_region_entry(sid, scene, path):
        raise StateMachineError("movement.capability", "Route exceeds supported combat movement")
    memberships = [
        (
            set(environment.region_condition_sources(sid, scene, cell)),
            set(environment.region_condition_sources(sid, scene, cell, combat=True)),
        )
        for cell in path
    ]
    edges = []
    for (before, combat_before), (after, combat_after) in pairwise(memberships):
        if (before - combat_before) != (after - combat_after):
            raise StateMachineError("movement.capability", "Route crosses an unadopted fixed area")
        edges.extend((False, source, rule) for source, rule in sorted(combat_before - combat_after))
        edges.extend((True, source, rule) for source, rule in sorted(combat_after - combat_before))
    return edges

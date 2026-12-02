"""Prepare a D&D Combat Encounter candidate from confirmed Encounter Membership."""

from copy import deepcopy

from dnd5e_engine.evaluation_actor import combatant
from dnd5e_engine.evaluation_delta import AttackBudgetState
from dnd5e_engine.evaluation_initial_state import initial_combat_state
from dnd5e_engine.evaluation_initiative import (
    CombatInitiativeRequest,
    CombatInitiativeResult,
    evaluate_combat_initiative,
)
from dnd5e_engine.evaluation_movement import walk_speed
from dnd5e_engine.evaluation_projection import EvaluationInvariantError
from dnd5e_engine.evaluation_state import (
    CombatSetupState,
    CombatSnapshot,
    NPCStatBlockBinding,
    ObjectState,
    PersistentAreasState,
    TimedActivitiesState,
)
from dnd5e_engine.turn_rules import fresh_turn_budget

from .errors import StateMachineError
from .package import canonical_json

_BUDGET_FIELDS = tuple(AttackBudgetState.model_fields)


def prepare_start(snapshot, command, combat_id, cells, binding, rng, loader):
    """Verify Initiative and prepare initial walking budgets from fixed participant facts."""
    payload, pc_id = command.payload, command.actor_id
    actors = {actor.entity_id: actor for actor in snapshot.character_states}
    if set(actors) != set(payload.participant_ids) or pc_id not in actors:
        raise StateMachineError("invalid_combat_roster", "Fixed roster differs from the request")
    if (
        any(not actor.is_alive for actor in actors.values())
        or actors[pc_id].entity_type != "Character"
    ):
        raise StateMachineError("invalid_combat_roster", "Opening requires living participants")
    enemies = tuple(actor_id for actor_id in sorted(actors) if actor_id != pc_id)
    enemy_ids = set(enemies)
    if any(actors[actor_id].entity_type == "Character" for actor_id in enemies) or any(
        profile.actor_id not in enemy_ids for profile in payload.opponent_profiles
    ):
        raise StateMachineError("invalid_combat_roster", "Expected one PC and selected opponents")
    profiles = tuple(
        NPCStatBlockBinding(
            actor_id=profile.actor_id,
            monster_slug=profile.monster_slug,
            data_revision=binding.data_revision,
        )
        for profile in payload.opponent_profiles
    )
    try:
        request = CombatInitiativeRequest(
            schema_version="engine-evaluation/30",
            session_id=command.session_id,
            command_id=command.command_id,
            state_snapshot=snapshot,
            npc_stat_blocks=profiles,
            ruleset_binding=binding,
            rng_context=rng,
        )
        proposal = evaluate_combat_initiative(deepcopy(request), loader=loader)
    except (ValueError, EvaluationInvariantError) as exc:
        raise StateMachineError("unsupported_combat_foundation", str(exc)) from exc
    try:
        if type(proposal) is not CombatInitiativeResult:
            raise ValueError("Expected a typed initiative result")
        initiative = CombatInitiativeResult.model_validate(proposal)
        initiative.verify_request(request, loader=loader)
        if not initiative.rng_transition.state_changed:
            raise ValueError("Initiative requires an advancing RNG stream")
    except (ValueError, EvaluationInvariantError) as exc:
        raise StateMachineError("invalid_rule_result", str(exc)) from exc

    totals = {roll.actor_id: roll.total for roll in initiative.rolls}
    setup = CombatSetupState(
        combat_id=combat_id,
        party_ids=(pc_id,),
        encounter_ids=enemies,
        roll_order=(pc_id, *enemies),
        actor_zone=cells,
        fixed_initiative=totals,
        initiative_modifiers=dict.fromkeys(actors),
        surprised_ids=set(),
        xp_value_by_entity=dict.fromkeys(enemies, 0),
        opportunity_attack_weapons={
            actor_id: actor.weapon_in_hands
            for actor_id, actor in actors.items()
            if actor.weapon_in_hands is not None
        },
        npc_stat_blocks=profiles,
        timed_activities=TimedActivitiesState(pending=[], next_sequence=0),
        persistent_areas=PersistentAreasState(
            areas=[], next_sequence=0, next_turn_start_effects=()
        ),
        combat_objects=ObjectState(objects=[], used_ids=set()),
    )
    candidate_data = snapshot.model_dump(mode="json", exclude={"combat_setup", "snapshot_kind"})
    for actor in candidate_data["character_states"]:
        actor["initiative"] = totals[actor["entity_id"]]
        if actor["last_damaged_by"] not in actors:
            actor["last_damaged_by"] = None
    candidate = CombatSnapshot.model_validate_json(
        canonical_json(
            {
                **candidate_data,
                "snapshot_kind": "combat",
                "combat_state": initial_combat_state(setup, initiative.initiative_ids).model_dump(
                    mode="json"
                ),
            }
        )
    )
    # This budget is in walking mode. Other changes remain available on the snapshot.
    walk_effects = {actor_id: [] for actor_id in actors}
    for effect in snapshot.effect_states:
        changes = [
            change for change in effect.changes if change.key == "system.attributes.movement.walk"
        ]
        if changes and not effect.disabled:
            walk_effects[effect.target_id].append(effect.model_copy(update={"changes": changes}))
    try:
        budgets = {
            actor_id: fresh_turn_budget(
                combatant(actor),
                effective_speed=walk_speed(actor, effects=tuple(walk_effects[actor_id])),
            )
            for actor_id, actor in actors.items()
        }
    except ValueError as exc:
        raise StateMachineError("unsupported_combat_foundation", str(exc)) from exc
    candidate = candidate.model_copy(
        update={
            "character_states": tuple(
                actor.model_copy(
                    update={
                        field: getattr(budgets[actor.entity_id], field) for field in _BUDGET_FIELDS
                    }
                )
                for actor in candidate.character_states
            )
        }
    )
    return candidate, initiative

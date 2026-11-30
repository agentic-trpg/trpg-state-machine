"""Translate a confirmed encounter roster into a pinned D&D opening candidate."""

from dataclasses import dataclass

from dnd5e_engine import evaluation_delta as delta
from dnd5e_engine.effect_lifecycle import effect_reference
from dnd5e_engine.evaluation_actor import combatant
from dnd5e_engine.evaluation_burning import burning_turn_input
from dnd5e_engine.evaluation_contracts import ProposedEvents
from dnd5e_engine.evaluation_delta import AttackBudgetState
from dnd5e_engine.evaluation_initial_state import initial_combat_state
from dnd5e_engine.evaluation_movement import timed_walk_bonuses, walk_speed
from dnd5e_engine.evaluation_preflight import template_support_failure
from dnd5e_engine.evaluation_rng import RNGTransition
from dnd5e_engine.evaluation_state import (
    CombatSetupState,
    CombatSnapshot,
    NPCStatBlockBinding,
    ObjectState,
    PersistentAreasState,
    TimedActivitiesState,
)
from dnd5e_engine.events import RoundStarted, TurnPhase, TurnStarted
from dnd5e_engine.turn_rules import fresh_turn_budget
from pydantic import TypeAdapter, ValidationError

from .burning_adoption import inspect_burning_phases, life_delta_changes
from .combat import StartCombat
from .damage_adoption import DAMAGE_OPERATIONS
from .errors import StateMachineError
from .package import canonical_json
from .speed_effect_adoption import (
    _boundary_evidence,
    _elapsed_updates,
    verify_burning_speed_order,
)

_BUDGET_FIELDS = tuple(AttackBudgetState.model_fields)
_EVENTS = TypeAdapter(ProposedEvents)


@dataclass(frozen=True, slots=True)
class _OpeningDeltaScope:
    """Supply the fixed scope required by the shared structural Delta validator."""

    state_snapshot: CombatSnapshot
    actor_id: str
    payload: StartCombat


@dataclass(frozen=True, slots=True)
class _OpeningResult:
    """Hold structurally validated proposals for the shared consequence validators."""

    proposed_events: tuple
    state_delta: delta.StateDelta
    rng_transition: RNGTransition


def _invalid(message):
    """Refuse malformed Engine evidence before a write can begin."""
    raise StateMachineError("invalid_rule_result", message)


def prepare_start(snapshot, payload, pc_id, combat_id, cells, binding, loader):
    """Prepare fresh encounter state and RE budget proposals from fixed live inputs.

    This adapter accepts a confirmed order. It does not set or roll initiative,
    hydrate actors from stat blocks, or issue a resource grant or reward.
    """
    actors = {actor.entity_id: actor for actor in snapshot.character_states}
    if any(
        not actor.is_alive or (actor.hp_current <= 0 and actor.entity_type != "Character")
        for actor in actors.values()
    ) or (actors[pc_id].entity_type != "Character"):
        raise StateMachineError("invalid_combat_roster", "Opening requires living participants")
    enemies = tuple(actor_id for actor_id in payload.initiative_order if actor_id != pc_id)
    enemy_ids = set(enemies)
    if any(actors[actor_id].entity_type == "Character" for actor_id in enemies) or any(
        profile.actor_id not in enemy_ids for profile in payload.opponent_profiles
    ):
        raise StateMachineError("invalid_combat_roster", "Expected one PC and selected opponents")
    setup = CombatSetupState(
        combat_id=combat_id,
        party_ids=(pc_id,),
        encounter_ids=enemies,
        roll_order=(pc_id, *enemies),
        actor_zone=cells,
        fixed_initiative={actor_id: actor.initiative for actor_id, actor in actors.items()},
        initiative_modifiers=dict.fromkeys(actors),
        surprised_ids=set(),
        xp_value_by_entity=dict.fromkeys(enemies, 0),
        opportunity_attack_weapons={
            actor_id: actor.weapon_in_hands
            for actor_id, actor in actors.items()
            if actor.weapon_in_hands is not None
        },
        npc_stat_blocks=tuple(
            NPCStatBlockBinding(
                actor_id=profile.actor_id,
                monster_slug=profile.monster_slug,
                data_revision=binding.data_revision,
            )
            for profile in payload.opponent_profiles
        ),
        timed_activities=TimedActivitiesState(pending=[], next_sequence=0),
        persistent_areas=PersistentAreasState(
            areas=[], next_sequence=0, next_turn_start_effects=()
        ),
        combat_objects=ObjectState(objects=[], used_ids=set()),
    )
    candidate_data = snapshot.model_dump(mode="json", exclude={"combat_setup", "snapshot_kind"})
    for actor in candidate_data["character_states"]:
        if actor["last_damaged_by"] not in actors:
            actor["last_damaged_by"] = None
    candidate = CombatSnapshot.model_validate_json(
        canonical_json(
            {
                **candidate_data,
                "snapshot_kind": "combat",
                "combat_state": initial_combat_state(setup, payload.initiative_order).model_dump(
                    mode="json"
                ),
            }
        )
    )
    if reason := template_support_failure(candidate, loader):
        raise StateMachineError("unsupported_combat_foundation", reason)
    try:
        passive, _ = burning_turn_input(candidate, loader)
        walk_bonuses = timed_walk_bonuses(passive)
    except ValueError as exc:
        raise StateMachineError("unsupported_combat_foundation", str(exc)) from exc
    budgets = {
        actor_id: fresh_turn_budget(
            combatant(actor), effective_speed=walk_speed(actor, walk_bonuses.get(actor_id, 0))
        )
        for actor_id, actor in actors.items()
    }
    return candidate.model_copy(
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


def opening_changes(snapshot, payload, rng, proposal, loader):
    """Validate ordered opening events, RNG, and guarded edits through shared adopters."""
    from .rules_adapter import _TURN_EVENTS, _turn_handoff, delta_changes

    evaluation = proposal.evaluation
    try:
        if evaluation["status"] in {"rejected", "unsupported"}:
            if (
                proposal.candidate_state is not None
                or any(
                    evaluation[field] is not None
                    for field in ("state_delta", "rng_transition", "choice")
                )
                or evaluation["proposed_events"]
            ):
                _invalid("Refused opening carried mechanical consequences")
            error = evaluation["error"]
            raise StateMachineError(error.code, error.reason)
        if evaluation["status"] != "accepted" or any(
            evaluation[field] is not None for field in ("choice", "error")
        ):
            _invalid("Opening requires a complete accepted or refused boundary")
        proposed = _OpeningResult(
            _EVENTS.validate_python(evaluation["proposed_events"]),
            delta.StateDelta.model_validate(evaluation["state_delta"]),
            RNGTransition.model_validate(evaluation["rng_transition"]),
        )
        proposed.rng_transition.verify_input(rng)
        detached = CombatSnapshot.model_validate(proposal.candidate_state)
    except (AttributeError, KeyError, TypeError, ValueError, ValidationError) as exc:
        raise StateMachineError("invalid_rule_result", "Invalid Engine opening proposal") from exc
    if proposed.state_delta.expected_world_version != snapshot.world_version:
        _invalid("Opening delta version differs from the fixed facts")

    combat = snapshot.combat_state
    actor_id = combat.initiative_ids[0]
    events = proposed.proposed_events
    prefix = (
        RoundStarted(round_number=1),
        TurnPhase(actor_id=None, phase="round_start", round_number=1),
        TurnStarted(actor_id=actor_id),
        TurnPhase(actor_id=actor_id, phase="turn_start", round_number=1),
    )
    if events[: len(prefix)] != prefix:
        _invalid("Opening lacks Round 1 and its first actual TurnStart")
    operations = proposed.state_delta.operations
    allowed_operations = {
        delta.ActionBudgetUpdate,
        delta.MovementLedgerUpdate,
        delta.TurnUpdate,
        delta.ConditionsUpdate,
        delta.CombatDurationClockUpdate,
        *DAMAGE_OPERATIONS,
    }
    if any(type(op) not in allowed_operations for op in operations):
        _invalid("Opening proposed consequences outside its closed owner scope")
    turns = [op for op in operations if type(op) is delta.TurnUpdate]
    lifecycle = [event for event in events[len(prefix) :] if event.type in _TURN_EVENTS]
    if lifecycle:
        if len(turns) != 1:
            _invalid("Opening handoff lacks its verified Turn update")
        _turn_handoff(
            combat,
            actor_id,
            turns[0],
            lifecycle,
            newly_dead=detached.combat_state.dead_ids - combat.dead_ids,
        )
    elif turns:
        _invalid("Opening changed the Turn without a handoff")

    entered = tuple(event.actor_id for event in events if type(event) is TurnStarted)
    if not set(entered) <= set(combat.initiative_ids):
        _invalid("Opening events refer to an actor outside initiative")
    scope = _OpeningDeltaScope(snapshot, actor_id, payload)
    life = inspect_burning_phases(snapshot, proposed, loader, _opening_start_evidence(proposed))
    life_adoption = life_delta_changes(
        snapshot,
        proposed,
        life,
        effect_targets={effect.target_id for effect in snapshot.effect_states},
    )
    if life.damage_sources and snapshot.duration_clocks:
        _, applications = burning_turn_input(snapshot, loader)
        verify_burning_speed_order(snapshot, events, applications)
    boundaries, expiry_events = _boundary_evidence(
        events, 0, verified_start_damage=bool(life.damage_sources)
    )
    clocks, expiries = _elapsed_updates(snapshot, boundaries)
    ordinal = {clock.identity: index for index, clock in enumerate(snapshot.duration_clocks)}
    if (
        expiry_events != sorted(expiries, key=lambda expiry: (expiry[0], ordinal[expiry[1]]))
        or [op for op in operations if type(op) is delta.CombatDurationClockUpdate] != clocks
    ):
        _invalid("Opening effect clocks differ from the actual eligible boundaries")
    base = delta_changes(
        scope,
        proposed,
        effect_operations=(
            *DAMAGE_OPERATIONS,
            delta.ConditionsUpdate,
            delta.CombatDurationClockUpdate,
        ),
        turn_budget_actors=entered,
        allow_empty=True,
    )
    base = (*base, *life_adoption.changes)
    _verify_opening_candidate(snapshot, detached, base, clocks)
    _verify_opening_budgets(snapshot, detached, loader)
    edits = (("combat_duration_clock", op.expected.identity, "update", op) for op in clocks)
    return events, proposed.rng_transition, (*base, *edits)


def _opening_start_evidence(result):
    """Attribute the ordered life evidence to the actual TurnStart carrying it."""
    from .rules_adapter import _TURN_EVENTS

    active, packets = None, {}
    for event in result.proposed_events:
        if type(event) is TurnPhase and event.phase == "turn_start":
            active = (event.actor_id, event.round_number)
            if active in packets:
                _invalid("Opening repeated a TurnStart")
            packets[active] = []
        elif event.type in _TURN_EVENTS:
            active = None
        elif event.type == "effect_expired":
            continue
        elif active is None:
            _invalid("Opening proposed unexpected consequences outside TurnStart")
        else:
            packets[active].append(event)
    return packets


def _verify_opening_candidate(snapshot, candidate, changes, clocks):
    """Require the detached candidate to match exactly the guarded owner edits."""
    expected = snapshot.model_dump(mode="json")
    actors = {actor["entity_id"]: actor for actor in expected["character_states"]}
    combat = expected["combat_state"]
    for component, identity, field, value in changes:
        if component == "actor":
            actors[identity][field] = value
        elif component == "combat":
            combat[field] = value
        elif component == "ledger":
            combat["movement_ledgers"][identity] = value
        else:
            _invalid("Opening proposed an unsupported domain change")
    expired = {operation.expected.identity for operation in clocks if operation.value is None}
    if expired:
        expected["effect_states"] = [
            effect
            for effect in expected["effect_states"]
            if effect_reference(
                effect["target_id"],
                effect["id"],
                effect["origin"],
                effect.get("effect_instance_id"),
            )
            not in expired
        ]
    updates = {op.expected.identity: op.value for op in clocks}
    expected["duration_clocks"] = [
        current.model_dump(mode="json")
        for clock in snapshot.duration_clocks
        if (current := updates.get(clock.identity, clock)) is not None
    ]
    if CombatSnapshot.model_validate_json(canonical_json(expected)) != candidate:
        _invalid("Opening candidate differs from its guarded delta")


def _verify_opening_budgets(snapshot, candidate, loader):
    """Verify the initialized budgets and their effective movement after start effects."""
    if candidate.combat_state.movement_ledgers != snapshot.combat_state.movement_ledgers:
        _invalid("Opening cannot spend movement")
    passive, _ = burning_turn_input(candidate, loader)
    walk_bonuses = timed_walk_bonuses(passive)
    before = {actor.entity_id: actor for actor in snapshot.character_states}
    for actor in candidate.character_states:
        if actor.movement_remaining != walk_speed(actor, walk_bonuses.get(actor.entity_id, 0)):
            _invalid("Opening movement differs from the current effects and conditions")
        initial = before[actor.entity_id]
        if any(
            getattr(actor, field) != getattr(initial, field)
            for field in _BUDGET_FIELDS
            if field != "movement_remaining"
        ):
            _invalid("Opening cannot spend an action budget")

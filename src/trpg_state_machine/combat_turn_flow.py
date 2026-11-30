"""Orchestrate actual combat turns on one detached command candidate."""

from copy import deepcopy
from dataclasses import dataclass, replace
from types import SimpleNamespace

from dnd5e_engine import evaluation_turn
from dnd5e_engine.evaluation_closure import evaluate_closure
from dnd5e_engine.evaluation_contracts import CombatClosePayload, ProposedEvents
from dnd5e_engine.evaluation_delta import StateDelta, TurnState
from dnd5e_engine.evaluation_rng import RNGTransition
from dnd5e_engine.events import (
    IntentSubmitted,
    RoundEnded,
    RoundStarted,
    TurnEnded,
    TurnPhase,
    TurnStarted,
)
from pydantic import TypeAdapter, ValidationError

from .combat_turn_adoption import phase_changes
from .dnd_closure import closure_changes
from .errors import StateMachineError

_EVENTS = TypeAdapter(ProposedEvents)


@dataclass(frozen=True, slots=True)
class TurnStep:
    """One verified owner update and the fixed facts used to prepare it."""

    before: object
    changes: tuple
    rng: object
    entered: str | None = None


@dataclass(frozen=True, slots=True)
class TurnFlow:
    """A sequence of verified writes and events prepared outside the write scope."""

    candidate: object
    rng: object
    steps: tuple[TurnStep, ...]
    events: tuple
    outcome: str | None
    round_ends: tuple[RoundEnded, ...]


def current_actor(snapshot):
    """Read the owner of the actual turn from the encounter cursor."""
    combat = snapshot.combat_state
    return combat.initiative_ids[combat.current_turn_index]


def rng_successor(rng, transition):
    """Bind a returned random transition to its input and derive its successor."""
    try:
        transition.verify_input(rng)
    except (TypeError, ValueError) as exc:
        raise StateMachineError("invalid_rule_result", "Turn RNG input differs") from exc
    return rng.model_copy(
        update={
            "state": transition.next_state,
            "version": rng.version + int(transition.state_changed),
        }
    )


def _invalid(message):
    """Reject inconsistent phase ownership before staging any authoritative changes."""
    raise StateMachineError("invalid_rule_result", message)


def _phase(snapshot, actor_id, phase, started, rng, binding, loader, *, opening):
    """Evaluate one fixed boundary, checking its association and complete typed result."""
    combat = snapshot.combat_state
    version = "engine-evaluation/30"
    proposal = evaluation_turn.evaluate_turn_phase(
        deepcopy(snapshot),
        actor_id=actor_id,
        phase=phase,
        started_turn_serial=started,
        schema_version=version,
        ruleset_binding=binding,
        rng_context=rng,
        loader=loader,
        opening=opening,
    )
    result = SimpleNamespace(**proposal.evaluation)
    if result.status != "accepted":
        if (
            result.status not in {"rejected", "unsupported"}
            or proposal.candidate_state is not None
            or result.state_delta is not None
            or result.rng_transition is not None
            or result.proposed_events
            or result.choice is not None
            or result.error is None
        ):
            _invalid("Refused turn phase supplied an inconsistent result")
        raise StateMachineError(result.error.code, result.error.reason)
    boundary = proposal.boundary
    if boundary is None or (
        boundary.combat_id,
        boundary.actor_id,
        boundary.current_turn_index,
        boundary.round_number,
        boundary.turn_serial,
        boundary.phase,
        boundary.world_version,
        boundary.ruleset_binding,
        boundary.schema_version,
    ) != (
        combat.combat_id,
        actor_id,
        combat.current_turn_index,
        combat.round_number,
        combat.turn_serial,
        phase,
        snapshot.world_version,
        binding,
        version,
    ):
        _invalid("Turn result belongs to another fixed boundary")
    if (
        type(result.state_delta) is not StateDelta
        or result.state_delta.expected_world_version != snapshot.world_version
        or type(result.rng_transition) is not RNGTransition
        or result.error is not None
        or result.choice is not None
        or type(proposal.candidate_state) is not type(snapshot)
        or type(proposal.actor_is_alive) is not bool
        or (phase == "turn_start" and type(proposal.actor_can_act) is not bool)
        or (phase == "turn_end" and proposal.actor_can_act is not None)
        or proposal.mechanical_outcome not in {None, "victory", "defeat_tpk"}
        or proposal.progress is None
    ):
        _invalid("Turn result has incomplete phase facts")
    try:
        operations = StateDelta.model_validate(result.state_delta)
        transition = RNGTransition.model_validate(result.rng_transition)
        events = _EVENTS.validate_python(result.proposed_events)
    except ValidationError as exc:
        raise StateMachineError("invalid_rule_result", "Invalid typed turn result") from exc
    phase_event = TurnPhase(actor_id=actor_id, phase=phase, round_number=combat.round_number)
    if phase == "turn_start":
        prefix = (TurnStarted(actor_id=actor_id), phase_event)
        if opening:
            prefix = (
                RoundStarted(round_number=combat.round_number),
                TurnPhase(actor_id=None, phase="round_start", round_number=combat.round_number),
                *prefix,
            )
        if events[: len(prefix)] != prefix:
            _invalid("TurnStart events differ from the actual boundary")
        within = events[len(prefix) :]
        if (
            any(event.type == "death_save_started" for event in within)
            and within[0].type != "death_save_started"
        ):
            _invalid("TurnStart placed consequences before its death-save boundary")
    else:
        if not events or events[0] != phase_event or events[-1] != TurnEnded(actor_id=actor_id):
            _invalid("TurnEnd events differ from the actual boundary")
        within = events[1:-1]
    if any(
        e.type
        in {
            "turn_started",
            "turn_ended",
            "turn_phase",
            "round_started",
            "round_ended",
            "combat_ended",
        }
        for e in within
    ):
        _invalid("One phase cannot report another actual boundary")
    actors = {actor.entity_id for actor in snapshot.character_states}
    if any(
        value not in actors
        for event in events
        for field in ("actor_id", "target_id", "source_actor_id", "attacker_id", "killer_id")
        if (value := getattr(event, field, None)) is not None
    ):
        _invalid("Phase event names an actor outside the fixed encounter")
    after, changes = phase_changes(snapshot, proposal.candidate_state, operations, actor_id, phase)
    actor = next(a for a in after.character_states if a.entity_id == actor_id)
    if proposal.actor_is_alive != actor.is_alive or (proposal.actor_can_act and not actor.is_alive):
        _invalid("Turn result life references contradict the adopted candidate")
    successor = rng_successor(rng, transition)
    step = TurnStep(snapshot, changes, rng, actor_id if phase == "turn_start" else None)
    return after, successor, step, events, proposal


def _select(snapshot, after_index, excluded):
    """Select by confirmed initiative and adopted membership and life facts."""
    combat = snapshot.combat_state
    eligible = (
        (combat.party_ids | combat.encounter_ids)
        - combat.dead_ids
        - excluded
        - {combat.departed_actor_id}
    )
    order = combat.initiative_ids
    for index in range(after_index + 1, len(order)):
        if order[index] in eligible:
            return index, False
    for index in range(after_index + 1):
        if order[index] in eligible:
            return index, True
    raise StateMachineError("turn.no_progress", "No living participant can enter a Turn")


def evaluate_turn_flow(
    snapshot,
    rng,
    binding,
    loader,
    *,
    opening=False,
    emit_pass=False,
    finish_only=False,
    excluded=(),
):
    """End or open an actual turn, then continue until action, closure or no progress.

    The flow holds one candidate per actual phase. Cursor updates are staged by
    the SM between phases. The RE owns the phase mechanics and its stop facts.
    """
    steps, events, round_ends = [], [], []
    excluded = set(excluded)
    started = None if opening else snapshot.combat_state.turn_serial
    start = opening
    if opening:
        index, _ = _select(snapshot, -1, excluded)
        if index != snapshot.combat_state.current_turn_index:
            _invalid("The opening foundation requires the first eligible initiative position")
    seen = []
    if emit_pass:
        events.append(IntentSubmitted(actor_id=current_actor(snapshot), intent_type="pass"))
    while True:
        actor_id = current_actor(snapshot)
        action = "turn_start" if start else "turn_end"
        snapshot, rng, step, phase_events, result = _phase(
            snapshot,
            actor_id,
            action,
            started,
            rng,
            binding,
            loader,
            opening=opening and start,
        )
        steps.append(step)
        events.extend(phase_events)
        combat = snapshot.combat_state
        if start:
            started = combat.turn_serial
            opening = False
            if result.mechanical_outcome is None and result.actor_can_act:
                break
            start = False
            continue
        if result.mechanical_outcome is not None or finish_only:
            break
        progress = (actor_id, result.progress)
        if progress in seen:
            raise StateMachineError("turn.no_progress", "The encounter cannot make turn progress")
        seen.append(progress)

        index, wrap = _select(snapshot, combat.current_turn_index, excluded)
        fields = {
            "current_turn_index": index,
            "round_number": combat.round_number + int(wrap),
            "turn_serial": combat.turn_serial + 1,
        }
        if wrap:
            round_end = RoundEnded(round_number=combat.round_number)
            round_ends.append(round_end)
            events.extend(
                (
                    round_end,
                    RoundStarted(round_number=fields["round_number"]),
                    TurnPhase(
                        actor_id=None, phase="round_start", round_number=fields["round_number"]
                    ),
                )
            )
        cursor = combat.model_copy(update=fields)
        steps.append(
            TurnStep(
                snapshot,
                tuple(
                    ("combat", combat.combat_id, field, value)
                    for field, value in fields.items()
                    if field in TurnState.model_fields and getattr(combat, field) != value
                ),
                rng,
            )
        )
        snapshot = snapshot.model_copy(update={"combat_state": cursor})
        start = True
    return TurnFlow(
        snapshot, rng, tuple(steps), tuple(events), result.mechanical_outcome, tuple(round_ends)
    )


def adopt_turn_flow(rules, row, command_id, flow, *, rng_before=None, write_unchanged_rng=False):
    """Stage the verified phase edits in the caller's existing command savepoint."""
    for step in flow.steps:
        rules._apply_dnd_changes(
            row,
            step.changes,
            command_id=command_id,
            snapshot=step.before,
            turn_starts=(step.entered,) if step.entered is not None else (),
        )
    rng = rng_before if rng_before is not None else flow.steps[0].rng
    changed = flow.rng.state != rng.state
    if changed or write_unchanged_rng:
        transition = RNGTransition(
            stream_id=rng.stream_id,
            input_version=rng.version,
            input_state=rng.state,
            next_state=flow.rng.state,
            state_changed=changed,
        )
        rules.world.runtime.advance_rule_rng(row["session_id"], transition, rng)


def close_turn_flow(rules, row, package, command, flow, *, configured=None):
    """Project the final outcome after this flow consumed the actual TurnEnd."""
    request = rules.request(
        replace(
            command, command_type="combat.close", payload=CombatClosePayload(kind="combat.close")
        ),
        package,
        flow.candidate,
        flow.rng,
        row=row,
    )
    if configured is not None:
        request = type(request).model_validate(
            request.model_copy(update={"configured_close": configured})
        )
    result = SimpleNamespace(**evaluate_closure(deepcopy(request), rules.loader))
    if result.status != "accepted":
        raise StateMachineError(result.error.code, result.error.reason)
    if (
        type(result.state_delta) is not StateDelta
        or result.state_delta.expected_world_version != flow.candidate.world_version
        or type(result.rng_transition) is not RNGTransition
        or result.error is not None
        or result.choice is not None
    ):
        _invalid("Closure result differs from the fixed request")
    try:
        result.state_delta = StateDelta.model_validate(result.state_delta)
        result.rng_transition = RNGTransition.model_validate(result.rng_transition)
        result.proposed_events = _EVENTS.validate_python(result.proposed_events)
    except ValidationError as exc:
        raise StateMachineError("invalid_rule_result", "Invalid typed closure result") from exc
    successor = rng_successor(flow.rng, result.rng_transition)
    changes = closure_changes(request, result, outcome=flow.outcome)
    step = TurnStep(flow.candidate, changes, flow.rng)
    combat = flow.candidate.combat_state.model_copy(update={"ended": True})
    return TurnFlow(
        flow.candidate.model_copy(update={"combat_state": combat}),
        successor,
        (*flow.steps, step),
        (*flow.events, *result.proposed_events),
        flow.outcome,
        (*flow.round_ends, result.proposed_events[-2]),
    )

"""Verify speed-effect changes against the actual admitted Turn boundaries."""

from dnd5e_engine import evaluation_delta as delta
from dnd5e_engine.events import EffectExpired, IntentSubmitted, TurnPhase, TurnStarted

from .concentration_adoption import effect_identity
from .errors import StateMachineError


def supports_pass_roster(actors):
    """Check the host's currently supported ordinary Pass roster."""
    return all(actor.is_alive and actor.hp_current > 0 for actor in actors)


def _invalid(message):
    """Reject a malformed speed effect transition before entering the write scope."""
    raise StateMachineError("invalid_rule_result", message)


def _boundary_evidence(events, turn_serial, *, verified_start_damage=False):
    """Read actual phase positions and the exact expiries observed within them."""
    boundaries, expiries = [], []
    phase_position = None
    for position, event in enumerate(events):
        if isinstance(event, TurnStarted):
            turn_serial += 1
            phase_position = None
        elif isinstance(event, TurnPhase) and event.phase in ("turn_start", "turn_end"):
            phase_position = position
            boundaries.append((position, event, turn_serial))
        elif isinstance(event, EffectExpired):
            expiries.append((phase_position, event.identity, event.reason))
        elif not verified_start_damage or event.type not in {
            "damage_applied",
            "unconscious",
            "condition_applied",
            "condition_removed",
            "death_save_started",
            "death_save_rolled",
            "stabilized",
            "death",
        }:
            phase_position = None
    return boundaries, expiries


def _elapsed_updates(snapshot, boundaries):
    """Validate consumed converted counts against actual, matching stage evidence."""
    operations, expiries = [], []
    for clock in snapshot.duration_clocks:
        current = clock
        for position, stage, turn_serial in boundaries:
            current = current.consume(
                actor_id=stage.actor_id, phase=stage.phase, turn_serial=turn_serial
            )
            if current is None:
                expiries.append((position, clock.identity, "duration"))
                break
        if current != clock:
            operations.append(
                delta.CombatDurationClockUpdate(
                    kind="combat.duration_clock_update",
                    combat_id=snapshot.combat_state.combat_id,
                    expected=clock,
                    value=current,
                )
            )
    return operations, expiries


def verify_burning_speed_order(snapshot, events, applications):
    """Order each selected target's damage and speed expiry by its effect list."""
    order = {effect_identity(effect): index for index, effect in enumerate(snapshot.effect_states)}
    burning_positions = {
        target: order[effect_identity(application.effect)]
        for target, application in applications.items()
    }
    phase_actor = None
    damage_position = None
    expiries = []

    def verify_phase():
        if damage_position is None:
            return
        for position, identity in expiries:
            effect_position = order.get(identity)
            if effect_position is not None and (position < damage_position) != (
                effect_position < burning_positions[phase_actor]
            ):
                _invalid("TurnStart effect order differs from the authoritative effect list")

    for position, event in enumerate((*events, None)):
        if event is None or event.type in {
            "turn_started",
            "turn_ended",
            "round_started",
            "round_ended",
        }:
            verify_phase()
            phase_actor, damage_position, expiries = None, None, []
        elif isinstance(event, TurnPhase):
            verify_phase()
            phase_actor = event.actor_id if event.phase == "turn_start" else None
            damage_position, expiries = None, []
        elif phase_actor in burning_positions and event.type == "damage_applied":
            if damage_position is not None:
                _invalid("Burning repeated damage at one TurnStart")
            damage_position = position
        elif phase_actor in burning_positions and isinstance(event, EffectExpired):
            expiries.append((position, event.identity))


def _native_expiry(snapshot, effects, boundaries):
    """Describe the guarded expiry of the supported independently bound hit rider."""
    combat = snapshot.combat_state
    if not combat.effect_lifecycles:
        return (), ()
    (clock,) = combat.effect_lifecycles
    (lineage,) = combat.conditions_by_effect
    for position, stage, turn_serial in boundaries:
        if stage.phase != "turn_start" or not clock.state.expires_at(
            stage.actor_id, "start", turn_serial, stage.round_number
        ):
            continue
        return (
            delta.EffectLifecycleUpdate(
                kind="combat.effect_lifecycle_update",
                combat_id=combat.combat_id,
                identity=clock.identity,
                expected_effect=effects[clock.identity],
                expected_lifecycle=clock,
                expected_lineage=lineage,
                effect=None,
                lifecycle=None,
                lineage=None,
            ),
        ), ((position, clock.identity, "duration"),)
    return (), ()


def speed_effect_pass_admission(
    request,
    result,
    *,
    verified_start_damage=False,
    burning_snapshot=None,
    burning_applications=None,
):
    """Bind speed effects to actual phases, with optional separately checked damage."""
    snapshot = request.state_snapshot
    combat = snapshot.combat_state
    effects = {effect_identity(effect): effect for effect in snapshot.effect_states}
    turns = [op for op in result.state_delta.operations if type(op) is delta.TurnUpdate]
    if (
        len(turns) != 1
        or not 0 <= turns[0].value.current_turn_index < len(combat.initiative_ids)
        or (result.rng_transition.state_changed and not verified_start_damage)
    ):
        _invalid("Speed effect Pass requires a verified handoff without RNG")

    events = result.proposed_events
    if (
        not events
        or events[0] != IntentSubmitted(actor_id=request.actor_id, intent_type="pass")
        or (
            not verified_start_damage
            and any(
                event.type
                not in {
                    "turn_phase",
                    "turn_ended",
                    "round_started",
                    "round_ended",
                    "turn_started",
                    "effect_expired",
                }
                for event in events[1:]
            )
        )
    ):
        _invalid("Speed effect Pass proposed events outside its verified handoff")

    boundaries, actual_expiries = _boundary_evidence(
        events, combat.turn_serial, verified_start_damage=verified_start_damage
    )
    clocks, elapsed_expiries = _elapsed_updates(snapshot, boundaries)
    native, native_expiries = _native_expiry(snapshot, effects, boundaries)
    ordinal = {identity: index for index, identity in enumerate(effects)}
    expected_expiries = sorted(
        (*elapsed_expiries, *native_expiries), key=lambda x: (x[0], ordinal[x[1]])
    )
    if actual_expiries != expected_expiries:
        _invalid("Speed effect expiry evidence differs from the actual Turn phases")
    if verified_start_damage:
        if burning_snapshot is None or burning_applications is None:
            _invalid("Burning order requires the original effect list")
        verify_burning_speed_order(burning_snapshot, events, burning_applications)
    operations = result.state_delta.operations
    if [op for op in operations if type(op) is delta.CombatDurationClockUpdate] != clocks or tuple(
        op for op in operations if type(op) is delta.EffectLifecycleUpdate
    ) != native:
        _invalid("Speed effect clock proposals differ from the fixed facts and actual Turn phases")
    changes = (
        *(("effect_lifecycle", op.identity, "update", op) for op in native),
        *(("combat_duration_clock", op.expected.identity, "update", op) for op in clocks),
    )
    expired = {identity for _, identity, _ in expected_expiries}
    remaining = tuple(effect for identity, effect in effects.items() if identity not in expired)
    return changes, remaining

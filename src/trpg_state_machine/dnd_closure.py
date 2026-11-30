"""Validate the pinned Engine's closing Turn and bounded outcome before adoption."""

from dnd5e_engine import evaluation_delta as delta
from dnd5e_engine.evaluation_speed_effects import has_speed_effects, speed_with_effects
from dnd5e_engine.events import CombatEnded, EffectExpired, RoundEnded, TurnEnded, TurnPhase
from dnd5e_engine.outcome_rules import derive_ended_reason

from .concentration_adoption import effect_identity
from .errors import StateMachineError
from .speed_effect_adoption import _boundary_evidence, _elapsed_updates


def _require(condition, message):
    """Reject an inconsistent closure proposal before any state is written."""
    if not condition:
        raise StateMachineError("invalid_rule_result", message)


def _closing_budgets(snapshot, actors, retained_effects):
    """Project only the movement availability supported by the fixed ledgers and effects."""
    combat = snapshot.combat_state
    speed_effects = (
        retained_effects if snapshot.duration_clocks or has_speed_effects(snapshot) else ()
    )
    budgets = {}
    for actor_id, actor in actors.items():
        ledger = combat.movement_ledgers[actor_id]
        movement = ledger.remaining(speed_with_effects(actor, speed_effects, ledger.active_mode))
        if movement != actor.movement_remaining:
            expected = delta.AttackBudgetState.model_validate(
                {field: getattr(actor, field) for field in delta.AttackBudgetState.model_fields}
            )
            budgets[actor_id] = delta.ActionBudgetUpdate(
                kind="combat.action_budget_update",
                actor_id=actor_id,
                expected=expected,
                value=expected.model_copy(update={"movement_remaining": movement}),
            )
    return budgets


def _closing_turn_changes(snapshot, actors, events, operations):
    """Verify one actual outgoing TurnEnd and adopt its guarded elapsed-clock consequences."""
    combat = snapshot.combat_state
    current = combat.initiative_ids[combat.current_turn_index]
    ended_turn = (combat.round_number, current)
    if current in combat.dead_ids or combat.last_ended_turn == ended_turn:
        _require(not events and not operations, "Closure cannot repeat or invent a TurnEnd")
        return ()

    _require(
        len(events) >= 2
        and events[0]
        == TurnPhase(actor_id=current, phase="turn_end", round_number=combat.round_number)
        and events[-1] == TurnEnded(actor_id=current)
        and all(type(event) is EffectExpired for event in events[1:-1]),
        "Closure requires the actual outgoing TurnEnd and its supported expiry evidence",
    )
    boundaries, actual_expiries = _boundary_evidence(events, combat.turn_serial)
    clocks, expected_expiries = _elapsed_updates(snapshot, boundaries)
    effects = {effect_identity(effect): effect for effect in snapshot.effect_states}
    order = {identity: index for index, identity in enumerate(effects)}
    _require(
        actual_expiries == sorted(expected_expiries, key=lambda item: order[item[1]]),
        "Closing TurnEnd expiry differs from the bound effects",
    )
    _require(
        [op for op in operations if type(op) is delta.CombatDurationClockUpdate]
        == sorted(clocks, key=lambda op: order[op.expected.identity]),
        "Closing TurnEnd clock updates differ from the fixed duration clocks",
    )

    expected_turn = delta.TurnState.model_validate(
        {field: getattr(combat, field) for field in delta.TurnState.model_fields}
    )
    turn = delta.TurnUpdate(
        kind="combat.turn_update",
        combat_id=combat.combat_id,
        expected=expected_turn,
        value=expected_turn.model_copy(update={"last_ended_turn": ended_turn}),
    )
    _require(
        [op for op in operations if type(op) is delta.TurnUpdate] == [turn],
        "Closing TurnEnd cannot move the initiative or change any other cursor field",
    )
    expired = {identity for _, identity, _ in expected_expiries}
    retained = tuple(effect for identity, effect in effects.items() if identity not in expired)
    budgets = _closing_budgets(snapshot, actors, retained)
    actual_budgets = [op for op in operations if type(op) is delta.ActionBudgetUpdate]
    _require(
        len(operations) == 1 + len(clocks) + len(budgets)
        and len(actual_budgets) == len(budgets)
        and {op.actor_id: op for op in actual_budgets} == budgets,
        "Closing TurnEnd budget updates differ from the ledger and retained effects",
    )
    return (
        ("combat", combat.combat_id, "last_ended_turn", list(ended_turn)),
        *(("combat_duration_clock", op.expected.identity, "update", op) for op in clocks),
        *(
            ("actor", actor_id, "movement_remaining", op.value.movement_remaining)
            for actor_id, op in budgets.items()
        ),
    )


_LEGACY_OUTCOME = object()


def closure_changes(request, result, *, outcome=_LEGACY_OUTCOME):
    """Check the supported no-draw closing Turn and return edits for the command savepoint."""
    snapshot = request.state_snapshot
    combat = snapshot.combat_state
    actors = {a.entity_id: a for a in snapshot.character_states}
    operations = result.state_delta.operations
    _require(
        operations and type(operations[-1]) is delta.CombatClose,
        "Closure requires a final CombatClose",
    )
    close = operations[-1]
    configured = request.configured_close
    if outcome is _LEGACY_OUTCOME:
        reason = derive_ended_reason(
            tuple(actors.values()), combat.party_ids, combat.encounter_ids, combat.dead_ids
        )
    else:
        reason = outcome if outcome is not None else "forced"
        _require(
            combat.last_ended_turn
            == (combat.round_number, combat.initiative_ids[combat.current_turn_index])
            and len(operations) == 1,
            "Closure needs the SM's previously consumed TurnEnd",
        )
    _require(
        close.reason == reason
        and bool(combat.party_ids)
        and bool(combat.encounter_ids)
        and (
            (
                close.reason == "forced"
                and configured is not None
                and close.condition_id == configured.condition_id
                and not close.xp_increments
            )
            or (close.reason in ("victory", "defeat_tpk") and close.condition_id is None)
        ),
        "Configured closure proof, reason or rewards differ",
    )
    _require(not combat.ended and close.combat_id == combat.combat_id, "Closure fence differs")
    events = result.proposed_events
    _require(
        events[-2:]
        == (
            RoundEnded(round_number=combat.round_number),
            CombatEnded(reason=close.reason, condition_id=close.condition_id),
        ),
        "Closure requires the current RoundEnded before its corresponding CombatEnded",
    )
    if outcome is _LEGACY_OUTCOME:
        _require(not result.rng_transition.state_changed, "Bounded closure cannot consume RNG")
        turn_changes = _closing_turn_changes(snapshot, actors, events[:-2], operations[:-1])
    else:
        _require(len(events) == 2, "Closure cannot report another evaluated TurnEnd")
        turn_changes = ()
    _require(
        [r.model_dump(mode="json") for r in close.historical.deaths]
        == [r.model_dump(mode="json") for r in combat.deaths_recorded],
        "Closure cannot rewrite death history",
    )
    _require(
        close.historical.residual_hp == {i: actors[i].hp_current for i in combat.party_ids}
        and close.historical.residual_temp_hp
        == {i: actors[i].temp_hp for i in combat.party_ids if actors[i].temp_hp > 0}
        and close.historical.expended_resources == combat.expended_resources,
        "Closure final balances differ from the supported closing candidate",
    )
    _require(
        set(close.xp_increments) <= combat.party_ids - combat.dead_ids,
        "XP ownership is outside the surviving party",
    )
    _require(
        all(i in actors and not actors[i].is_alive for i in combat.dead_ids),
        "Closure requires already committed terminal death facts",
    )
    changes = list(turn_changes)
    changes.append(("combat", combat.combat_id, "ended", True))
    changes.extend(("xp", i, "xp", amount) for i, amount in close.xp_increments.items())
    return tuple(changes)

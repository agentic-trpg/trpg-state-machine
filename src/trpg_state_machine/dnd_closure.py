"""Validate bounded effects of the SM's established combat outcome."""

from dnd5e_engine import evaluation_delta as delta
from dnd5e_engine.events import CombatEnded

from .errors import StateMachineError


def _require(condition, message):
    """Reject an inconsistent closure proposal before any state is written."""
    if not condition:
        raise StateMachineError("invalid_rule_result", message)


def closure_changes(request, result, *, outcome):
    """Bind closure consequences to an authorized outcome and current encounter."""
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
    reason = outcome
    _require(
        combat.last_ended_turn is not None
        and combat.last_ended_turn[0] == combat.round_number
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
    terminal = CombatEnded(reason=close.reason, condition_id=close.condition_id)
    _require(events == (terminal,), "Closure can report only its verified CombatEnded")
    _require(not result.rng_transition.state_changed, "Combat closure cannot consume RNG")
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
    changes = [("combat", combat.combat_id, "ended", True)]
    changes.extend(("xp", i, "xp", amount) for i, amount in close.xp_increments.items())
    return tuple(changes)

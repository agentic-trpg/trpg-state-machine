"""Verify exact elapsed effect adoption during a public combat.close."""

import json
from dataclasses import replace

import pytest
from dnd5e_engine import evaluation_turn
from dnd5e_engine.evaluation_delta import StateDelta
from item_support import NPC
from test_combat_closure import _closure_events, close_command
from test_combat_converted_effect_clock import _clock_overlay
from test_combat_start import start_command
from test_dnd_ledger_scope import stored_state
from test_session_time_coordination import submit
from test_timed_spell_cast import cast_command
from test_timed_spell_cast import timed_spell_world as timed_spell_world

from trpg_state_machine import AdvanceSessionTime, StateMachineError


@pytest.mark.parametrize(
    "fault", ["stale_clock", "fake_source", "fake_instance", "stale_budget", "phase_write"]
)
def test_closing_turn_adopts_effect_expiry_once(timed_spell_world, tmp_path, monkeypatch, fault):
    """Leave all pre-phase facts intact when the first TurnEnd fails adoption."""
    condition = "test.objective-reached"
    sm, sid, package, context = timed_spell_world(
        ruleset_overlay=_clock_overlay(), combat_end_conditions={condition: lambda _: True}
    )
    host = replace(context, can_start_combat=True)
    session = (sm, sid, package, host)
    db = tmp_path / "timed-spell.sqlite"
    with sm:
        cast = cast_command(session)
        pc = cast.actor_id
        assert sm.submit_command(cast, package, context=host).status == "committed"
        assert submit(session, AdvanceSessionTime(54), "before-combat").status == "committed"
        opening = start_command(
            sm,
            sid,
            package,
            host,
            fixture_order=(pc, NPC),
            opponent_profiles=(),
            end_condition_id=condition,
        )
        opened = sm.submit_command(opening, package, context=host)
        assert opened.status == "committed", opened
        before = sm.read_combat_snapshot(sid, package, context=host)
        (clock,) = before.duration_clocks
        assert clock.remaining_rounds == 1 and clock.phase == "turn_end"
        target, effect_id, origin, instance_id = clock.identity
        assert target == pc
        original_rows = stored_state(db)
        rng = sm.read_rng_context(sid, package, context=host)
        close = close_command(sm, sid, package, host)
        real = evaluation_turn.evaluate_turn_phase

        def corrupt(*args, **kwargs):
            proposal = real(*args, **kwargs)
            result = proposal.evaluation
            if kwargs["phase"] != "turn_end" or result["status"] != "accepted":
                return proposal
            delta = result["state_delta"].model_dump(mode="json")
            operations = delta["operations"]
            events = list(result["proposed_events"])
            if fault == "stale_clock":
                op = next(x for x in operations if x["kind"] == "combat.duration_clock_update")
                op["expected"]["remaining_rounds"] += 1
            elif fault in {"fake_source", "fake_instance"}:
                index, event = next(
                    (index, event)
                    for index, event in enumerate(events)
                    if event.type == "effect_expired"
                )
                key = "origin" if fault == "fake_source" else "effect_instance_id"
                events[index] = event.model_copy(update={key: "fabricated"})
            else:
                op = next(x for x in operations if x["kind"] == "combat.action_budget_update")
                op["expected"]["movement_remaining"] += 5
            return replace(
                proposal,
                evaluation={
                    **result,
                    "state_delta": StateDelta.model_validate_json(json.dumps(delta)),
                    "proposed_events": tuple(events),
                },
            )

        if fault == "phase_write":
            sm._conn.execute(
                "CREATE TEMP TRIGGER fail_closing_effect BEFORE INSERT ON events "
                "WHEN json_extract(NEW.payload_json,'$.engine_event.type')='effect_expired' "
                "BEGIN SELECT RAISE(ABORT, 'injected'); END"
            )
        else:
            monkeypatch.setattr(evaluation_turn, "evaluate_turn_phase", corrupt)
        with pytest.raises(StateMachineError) as error:
            sm.submit_command(close, package, context=host)
        assert error.value.code == (
            "storage_error" if fault == "phase_write" else "invalid_rule_result"
        ), repr(error.value.__cause__)
        assert stored_state(db) == original_rows
        assert sm.read_combat_snapshot(sid, package, context=host) == before
        assert sm.read_time_sync(sid, package, context=host).committed_tick == 54
        assert sm.read_rng_context(sid, package, context=host) == rng
        assert sm.get_command_receipt(sid, close.command_id, package, context=host) is None

        if fault == "phase_write":
            sm._conn.execute("DROP TRIGGER fail_closing_effect")
        monkeypatch.setattr(evaluation_turn, "evaluate_turn_phase", real)
        receipt = sm.submit_command(close, package, context=host)
        assert receipt.status == "committed", receipt
        assert _closure_events(sm, sid, package, host, receipt) == [
            {"type": "turn_phase", "actor_id": pc, "phase": "turn_end", "round_number": 1},
            {
                "type": "effect_expired",
                "target_id": pc,
                "effect_id": effect_id,
                "origin": origin,
                "effect_instance_id": instance_id,
                "reason": "duration",
            },
            {"type": "turn_ended", "actor_id": pc},
            {"type": "round_ended", "round_number": 1},
            {"type": "combat_ended", "reason": "forced", "condition_id": condition},
        ]
        assert not sm.read_noncombat_snapshot(sid, package, context=host).effect_states
        assert sm.read_time_sync(sid, package, context=host).committed_tick == 60
        pc_before = next(actor for actor in before.character_states if actor.entity_id == pc)
        after = sm.read_combat_snapshot(sid, package, context=host)
        pc_after = next(actor for actor in after.character_states if actor.entity_id == pc)
        assert pc_after.movement_remaining == pc_before.movement_remaining - 10
        assert not after.duration_clocks and before.duration_clocks == (clock,)
        assert sm.read_rng_context(sid, package, context=host) == rng
        committed = stored_state(db)
        assert sm.submit_command(close, package, context=host) == receipt
        assert stored_state(db) == committed

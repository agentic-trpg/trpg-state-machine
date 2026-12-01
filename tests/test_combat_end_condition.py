"""Configured encounter closure through trusted dynamic public commands."""

from dataclasses import replace

import pytest
from dnd5e_engine.evaluation_contracts import CombatClosePayload, CombatIntentPayload
from dnd_support import NPC, create
from modern_support import modern_loader
from test_combat_start import opening_data, start_command

from trpg_state_machine import CombatOpponent, StateMachine, StateMachineError, TypedCommand
from trpg_state_machine.package import _validate


def _close(sm, sid, package, host, key):
    session = sm.read_session(sid, package, context=host)
    return TypedCommand(
        sid,
        key,
        session.pc_actor_id,
        "combat.close",
        CombatClosePayload(kind="combat.close"),
        session.world_version,
    )


def test_registered_end_condition_is_fixed_and_uses_committed_turn(tmp_path, package_data, context):
    assets = modern_loader()
    package = _validate(opening_data(package_data, assets))
    host = replace(context, can_start_combat=True)
    seen = []

    def after_npc_turn(snapshot):
        seen.append((snapshot.combat_state.combat_id, snapshot.combat_state.current_turn_index))
        return snapshot.combat_state.current_turn_index == 1

    path = tmp_path / "configured.db"
    with StateMachine(
        path, dnd_loader=assets, combat_end_conditions={"test.after_npc": after_npc_turn}
    ) as sm:
        sid = create(sm, package, host)
        unknown = start_command(sm, sid, package, host, "unknown", end_condition_id="test.absent")
        assert (
            sm.submit_command(unknown, package, context=host).error_code == "unknown_end_condition"
        )
        opening = start_command(sm, sid, package, host, end_condition_id="test.after_npc")
        assert sm.submit_command(opening, package, context=host).status == "committed"
        combat = sm.read_combat_snapshot(sid, package, context=host)
        combat_id = combat.combat_state.combat_id
        assert sm._combat_records.active_end_condition(sid) == (combat_id, "test.after_npc")
        unmet = sm.submit_command(_close(sm, sid, package, host, "unmet"), package, context=host)
        assert unmet.error_code == "closure.nonterminal"
        assert not sm.read_combat_snapshot(sid, package, context=host).combat_state.ended
        pass_command = TypedCommand(
            sid,
            "npc.pass",
            NPC,
            "combat.intent",
            CombatIntentPayload(intent_type="pass", source_id=NPC),
            sm.read_session(sid, package, context=host).world_version,
        )
        assert sm.submit_command(pass_command, package, context=host).status == "committed"
        close = _close(sm, sid, package, host, "condition.close")
        current = combat.combat_state.initiative_ids[1]
        assert current == close.actor_id
        before = sm.read_combat_snapshot(sid, package, context=host).combat_state
        before_tick = sm.read_time_sync(sid, package, context=host).committed_tick
        rng = sm.read_rng_context(sid, package, context=host)
        xp_before = sm.read_session(sid, package, context=host).character.xp
        sm._conn.execute(
            "CREATE TEMP TRIGGER fail_condition_receipt BEFORE INSERT ON command_receipts "
            "BEGIN SELECT RAISE(ABORT,'fault'); END"
        )
        with pytest.raises(StateMachineError) as error:
            sm.submit_command(close, package, context=host)
        assert error.value.code == "storage_error"
        pending = sm.read_combat_snapshot(sid, package, context=host).combat_state
        assert not pending.ended and pending.last_ended_turn == (before.round_number, current)
        assert pending.turn_serial == before.turn_serial
        assert sm.read_time_sync(sid, package, context=host).committed_tick == before_tick + 6
        assert sm.read_rng_context(sid, package, context=host) == rng
        assert sm.read_session(sid, package, context=host).character.xp == xp_before
        assert sm.get_command_receipt(sid, close.command_id, package, context=host) is None
        assert seen == [(combat_id, 0), (combat_id, 1)]
        sm._conn.execute("DROP TRIGGER fail_condition_receipt")
        receipt = sm.submit_command(close, package, context=host)
        assert receipt.status == "committed"
        assert sm.read_session(sid, package, context=host).phase == "exploration"
        assert sm.read_session(sid, package, context=host).character.xp == xp_before
        assert sm.read_time_sync(sid, package, context=host).committed_tick == before_tick + 6
        assert sm.read_rng_context(sid, package, context=host) == rng
        assert sm.submit_command(close, package, context=host) == receipt
        closure_events = [
            event.payload["engine_event"]
            for event in sm.read_events(sid, package, context=host)
            if event.event_seq in receipt.event_seqs and event.event_type == "combat.engine_event"
        ]
        assert closure_events == [
            {"type": "turn_phase", "actor_id": current, "phase": "turn_end", "round_number": 1},
            {"type": "turn_ended", "actor_id": current},
            {"type": "round_ended", "round_number": 1},
            {"type": "combat_ended", "reason": "forced", "condition_id": "test.after_npc"},
        ]
        assert seen == [(combat_id, 0), (combat_id, 1)]
    with StateMachine(
        path, dnd_loader=assets, combat_end_conditions={"test.after_npc": after_npc_turn}
    ) as reopened:
        assert reopened.get_command_receipt(sid, close.command_id, package, context=host) == receipt
        assert reopened.read_session(sid, package, context=host).phase == "exploration"
        second = start_command(reopened, sid, package, host, "second")
        assert reopened.submit_command(second, package, context=host).status == "committed"
        assert reopened._combat_records.active_end_condition(sid)[1] is None
        ended_events = [
            event.payload["engine_event"]
            for event in reopened.read_events(sid, package, context=host)
            if event.payload.get("engine_event", {}).get("reason") == "forced"
        ]
        assert ended_events[-1]["condition_id"] == "test.after_npc"


def test_early_terminal_round_closes_without_entering_later_turns(tmp_path, package_data, context):
    """A genuine configured terminal closes the first Round after only its opening Turn."""
    assets = modern_loader()
    package = _validate(opening_data(package_data, assets))
    host = replace(context, can_start_combat=True)
    final_condition = "test.early"

    def objective_reached(snapshot):
        return snapshot.combat_state.current_turn_index == 0

    with StateMachine(
        tmp_path / "early-terminal.db",
        dnd_loader=assets,
        combat_end_conditions={final_condition: objective_reached},
    ) as sm:
        sid = create(sm, package, host)
        pc = sm.read_session(sid, package, context=host).pc_actor_id
        other = "npc.attendant"
        roster = (pc, NPC, other)
        opening = start_command(
            sm,
            sid,
            package,
            host,
            participant_ids=roster,
            fixture_order=roster,
            opponent_profiles=(CombatOpponent(NPC, "bandit"), CombatOpponent(other, "bandit")),
            end_condition_id=final_condition,
        )
        assert sm.submit_command(opening, package, context=host).status == "committed"
        assert sm.read_time_sync(sid, package, context=host).committed_tick == 0
        active = sm.read_combat_snapshot(sid, package, context=host).combat_state
        assert active.initiative_ids[active.current_turn_index] == pc
        close = _close(sm, sid, package, host, "terminal.first-round")
        receipt = sm.submit_command(close, package, context=host)
        assert receipt.status == "committed", receipt
        state = sm.read_combat_snapshot(sid, package, context=host).combat_state
        assert state.ended and state.round_number == 1 and state.current_turn_index == 0
        assert state.last_ended_turn == (1, pc) and state.turn_serial == active.turn_serial
        mechanics = [
            event.payload["engine_event"]
            for event in sm.read_events(sid, package, context=host)
            if event.event_type == "combat.engine_event"
        ]
        assert mechanics[-4:] == [
            {"type": "turn_phase", "actor_id": pc, "phase": "turn_end", "round_number": 1},
            {"type": "turn_ended", "actor_id": pc},
            {"type": "round_ended", "round_number": 1},
            {"type": "combat_ended", "reason": "forced", "condition_id": final_condition},
        ]
        assert not any(
            event["actor_id"] in {NPC, other}
            for event in mechanics
            if event["type"] in {"turn_started", "turn_ended"}
        )
        assert sm.submit_command(close, package, context=host) == receipt
        assert sm.read_time_sync(sid, package, context=host).committed_tick == 6

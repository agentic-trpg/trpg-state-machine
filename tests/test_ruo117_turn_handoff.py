"""Verify previous TurnEnd effects before the next actor's death save."""

from dataclasses import replace

import pytest
from dnd5e_engine.evaluation_rng import RNGState
from item_support import NPC
from test_combat_converted_effect_clock import _clock_overlay
from test_combat_opening_turn import seed_entry_life
from test_combat_start import start_command
from test_combat_turn_start_effect import actor, receipt_events
from test_hold_effect_candidate import pass_command
from test_session_time_coordination import submit
from test_timed_spell_cast import cast_command
from test_timed_spell_cast import timed_spell_world as timed_spell_world

from trpg_state_machine import AdvanceSessionTime, StateMachineError


def test_pass_adopts_turn_end_expiry_before_the_next_actors_death_save(timed_spell_world):
    """Use real RE effects and rolls, and retain atomicity across both actors' phases."""
    sm, sid, package, context = timed_spell_world(ruleset_overlay=_clock_overlay())
    host = replace(context, can_start_combat=True)
    with sm:
        session = (sm, sid, package, host)
        cast = cast_command(session, target_id=NPC)
        assert sm.submit_command(cast, package, context=host).status == "committed"
        assert submit(session, AdvanceSessionTime(59), "before-turn-handoff").status == "committed"
        opening = start_command(
            sm, sid, package, host, initiative_order=(NPC, cast.actor_id), opponent_profiles=()
        )
        assert sm.submit_command(opening, package, context=host).status == "committed"

        seed_entry_life(sm, sid, cast.actor_id, hp=0, seed=5)
        before = sm.read_combat_snapshot(sid, package, context=host)
        (clock,) = before.duration_clocks
        assert (clock.anchor_actor_id, clock.phase, clock.remaining_rounds) == (NPC, "turn_end", 1)
        rng = sm.read_rng_context(sid, package, context=host)
        expected_rng = rng.state.restore()
        assert expected_rng.randint(1, 20) == 20
        before_tick = sm.world_time.read(sid, package, context=host).game_tick
        before_events = tuple(sm.read_events(sid, package, context=host))
        command = pass_command(sid, before, "ruo117.pass")

        sm._conn.execute(
            "CREATE TEMP TRIGGER fail_ruo117_receipt BEFORE INSERT ON command_receipts "
            "WHEN NEW.command_id='ruo117.pass' "
            "BEGIN SELECT RAISE(ABORT,'ruo117 receipt fault'); END"
        )
        with pytest.raises(StateMachineError) as error:
            sm.submit_command(command, package, context=host)
        assert error.value.code == "storage_error"
        assert sm.read_combat_snapshot(sid, package, context=host) == before
        assert sm.read_rng_context(sid, package, context=host) == rng
        assert sm.world_time.read(sid, package, context=host).game_tick == before_tick
        assert tuple(sm.read_events(sid, package, context=host)) == before_events
        assert sm.get_command_receipt(sid, command.command_id, package, context=host) is None
        sm._conn.execute("DROP TRIGGER fail_ruo117_receipt")

        receipt = sm.submit_command(command, package, context=host)
        events = receipt_events(sm, sid, package, host, receipt)
        relevant = [
            (event["type"], event.get("phase"), event.get("actor_id"), event.get("target_id"))
            for event in events
            if event["type"] in {"turn_phase", "effect_expired", "death_save_rolled"}
        ]
        assert relevant == [
            ("turn_phase", "turn_end", NPC, None),
            ("effect_expired", None, None, NPC),
            ("turn_phase", "turn_start", cast.actor_id, None),
            ("death_save_rolled", None, None, cast.actor_id),
        ]
        after = sm.read_combat_snapshot(sid, package, context=host)
        assert not after.duration_clocks
        assert not after.effect_states
        assert actor(after, cast.actor_id).hp_current == 1
        assert after.combat_state.initiative_ids[after.combat_state.current_turn_index] == (
            cast.actor_id
        )
        after_rng = sm.read_rng_context(sid, package, context=host)
        assert after_rng.state == RNGState.capture(expected_rng)
        assert after_rng.version == rng.version + 1
        assert sm.world_time.read(sid, package, context=host).game_tick == before_tick
        assert sm.submit_command(command, package, context=host) == receipt
        assert sm.read_combat_snapshot(sid, package, context=host) == after
        assert sm.read_rng_context(sid, package, context=host) == after_rng

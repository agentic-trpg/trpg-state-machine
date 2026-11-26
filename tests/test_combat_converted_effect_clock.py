"""Exercise a declared elapsed combat clock through trusted public commands."""

from dataclasses import replace

import pytest
from dnd5e_engine.effect_identity import effect_identity
from dnd5e_engine.evaluation_ruleset import RulesetOverlay
from item_support import NPC
from test_combat_closure import close_command
from test_combat_start import start_command
from test_hold_effect_candidate import pass_command
from test_session_time_coordination import submit
from test_timed_spell_cast import cast_command
from test_timed_spell_cast import timed_spell_world as timed_spell_world

from trpg_state_machine import AdvanceSessionTime


def _clock_overlay():
    """Explicitly bind the test cast's finite seconds to the recipient's TurnEnd."""
    return RulesetOverlay.model_validate(
        {
            "schema_version": "ruleset-overlay/1",
            "overlay_id": "test-combat-clock",
            "revision": "1",
            "base_ruleset_id": "dnd-2024-srd-5.2.1",
            "spell_durations": {
                "applies_to": ("longstrider",),
                "default": "canonical",
                "overrides": {"longstrider": {"rounds": 10}},
            },
            "spell_turn_clocks": {"longstrider": {"anchor": "target", "phase": "turn_end"}},
        }
    )


@pytest.mark.parametrize(
    ("turn", "close_tick", "deadline"),
    [("unentered", 53, 71), ("passed", 59, 71), ("closing", 53, 65)],
)
def test_close_restores_only_the_remaining_countdown(timed_spell_world, turn, close_tick, deadline):
    """Rebase a real cast using only the actual recipient's TurnEnd boundaries."""
    condition = "test.close-round"
    sm, sid, package, context = timed_spell_world(
        ruleset_overlay=_clock_overlay(),
        combat_end_conditions={
            condition: lambda snapshot: (
                snapshot.combat_state.turn_serial == (3 if turn == "passed" else 1)
            )
        },
    )
    host = replace(context, can_start_combat=True)
    session = (sm, sid, package, host)

    with sm:
        cast = cast_command(session)
        assert sm.submit_command(cast, package, context=host).status == "committed"
        before = sm.read_noncombat_snapshot(sid, package, context=host)
        (effect,) = before.effect_states
        identity = effect_identity(effect)
        assert effect.effect_instance_id
        assert submit(session, AdvanceSessionTime(47), "before-combat").status == "committed"

        opening = start_command(
            sm,
            sid,
            package,
            host,
            initiative_order=(cast.actor_id, NPC) if turn == "closing" else (NPC, cast.actor_id),
            opponent_profiles=(),
            end_condition_id=condition,
        )
        opened = sm.submit_command(opening, package, context=host)
        assert opened.status == "committed", opened
        combat = sm.read_combat_snapshot(sid, package, context=host).combat_state
        assert sm.read_time_sync(sid, package, context=host).committed_tick == 47
        owner = sm._characters.effects
        (clock,) = owner.combat_duration_clocks(sid, combat.combat_id)
        assert clock.identity == identity
        assert (clock.anchor_actor_id, clock.phase, clock.remaining_rounds) == (
            cast.actor_id,
            "turn_end",
            3,
        )

        if turn == "passed":
            for key in ("npc-pass", "recipient-pass"):
                snapshot = sm.read_combat_snapshot(sid, package, context=host)
                receipt = sm.submit_command(pass_command(sid, snapshot, key), package, context=host)
                assert receipt.status == "committed", receipt
            (used,) = owner.combat_duration_clocks(sid, combat.combat_id)
            assert (used.identity, used.remaining_rounds, used.last_consumed_turn_serial) == (
                identity,
                2,
                2,
            )

        closing = close_command(sm, sid, package, host)
        closed = sm.submit_command(closing, package, context=host)
        assert closed.status == "committed", closed
        assert sm.read_time_sync(sid, package, context=host).committed_tick == close_tick
        assert sm.submit_command(closing, package, context=host) == closed
        assert not owner.combat_duration_clocks(sid, combat.combat_id)

        assert (
            submit(session, AdvanceSessionTime(deadline - 1), "pre-restored-deadline").status
            == "committed"
        )
        assert sm.read_noncombat_snapshot(sid, package, context=host).effect_states == (effect,)
        assert (
            submit(session, AdvanceSessionTime(deadline), "restored-deadline").status == "committed"
        )
        assert not sm.read_noncombat_snapshot(sid, package, context=host).effect_states


def test_application_during_the_turn_uses_its_current_end_boundary(timed_spell_world):
    """Establish an admitted owner fixture mid-Turn, then use the real public Pass."""
    sm, sid, package, context = timed_spell_world(ruleset_overlay=_clock_overlay())
    host = replace(context, can_start_combat=True)
    with sm:
        pc = sm.read_session(sid, package, context=host).pc_actor_id
        opening = start_command(
            sm, sid, package, host, initiative_order=(pc, NPC), opponent_profiles=()
        )
        opened = sm.submit_command(opening, package, context=host)
        assert opened.status == "committed", opened
        with sm._transaction(write=True):
            consumer = sm._session_runtime.time.consumers["effects"]
            consumer.apply_longstrider(sid, package, "mid-turn-clocking-fixture", pc, pc)

        snapshot = sm.read_combat_snapshot(sid, package, context=host)
        (placed,) = snapshot.duration_clocks
        assert placed.remaining_rounds == 10 and placed.last_consumed_turn_serial is None
        passed = sm.submit_command(
            pass_command(sid, snapshot, "same-turn-end"), package, context=host
        )
        assert passed.status == "committed", passed
        fixed = sm.read_combat_snapshot(sid, package, context=host)
        (remainder,) = fixed.duration_clocks
        assert remainder.identity == placed.identity and remainder.remaining_rounds == 9
        assert remainder.last_consumed_turn_serial == snapshot.combat_state.turn_serial
        assert fixed.combat_state.round_number == snapshot.combat_state.round_number
        assert sm.read_time_sync(sid, package, context=host).committed_tick == 0


def test_same_source_casts_expire_separately_at_real_turn_boundaries(timed_spell_world):
    """Use two public casts with the same source facts and different remaining rounds."""
    sm, sid, package, context = timed_spell_world(ruleset_overlay=_clock_overlay())
    host = replace(context, can_start_combat=True)
    session = (sm, sid, package, host)

    def execute(command):
        receipt = sm.submit_command(command, package, context=host)
        assert receipt.status == "committed", receipt
        return receipt

    def read_combat():
        return sm.read_combat_snapshot(sid, package, context=host)

    with sm:
        first_cast = cast_command(session, command_id="first-bound-cast")
        pc = first_cast.actor_id
        execute(first_cast)
        assert submit(session, AdvanceSessionTime(6), "between-bound-casts").status == "committed"
        execute(cast_command(session, command_id="second-bound-cast"))
        assert submit(session, AdvanceSessionTime(54), "before-bound-combat").status == "committed"
        execute(
            start_command(sm, sid, package, host, initiative_order=(pc, NPC), opponent_profiles=())
        )

        starting = read_combat()
        first, second = starting.effect_states
        assert (first.target_id, first.id, first.origin) == (
            second.target_id,
            second.id,
            second.origin,
        )
        assert first.effect_instance_id != second.effect_instance_id
        assert [(clock.identity, clock.remaining_rounds) for clock in starting.duration_clocks] == [
            (effect_identity(first), 1),
            (effect_identity(second), 2),
        ]
        first_pass = pass_command(sid, starting, "expire-first-bound-cast")
        expiry = execute(first_pass)
        after_expiry = read_combat()
        assert after_expiry.effect_states == (second,)
        assert after_expiry.duration_clocks[0].remaining_rounds == 1
        assert (
            next(a for a in after_expiry.character_states if a.entity_id == pc).movement_remaining
            == 40
        )
        (event,) = [
            item.payload["engine_event"]
            for item in sm.read_events(sid, package, context=host)
            if item.event_seq in expiry.event_seqs
            and item.event_type == "combat.engine_event"
            and item.payload["engine_event"]["type"] == "effect_expired"
        ]
        assert event["effect_instance_id"] == first.effect_instance_id
        assert execute(first_pass) == expiry

        execute(pass_command(sid, after_expiry, "next-round-after-first"))
        execute(pass_command(sid, read_combat(), "expire-second-bound-cast"))
        final = read_combat()
        assert final.effect_states == ()
        assert final.duration_clocks == ()
        assert next(a for a in final.character_states if a.entity_id == pc).movement_remaining == 30

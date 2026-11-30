"""Prove the exact Bless contribution survives restore and ends only on committed expiry."""

import pytest
from dnd5e_engine.rules.dice import ability_modifier
from spatial_support import command
from test_real_saves import save_command
from test_save_effect_dependencies import _save_roll, _warded_world
from test_timed_spell_cast import timed_spell_world as timed_spell_world

from trpg_state_machine import AdvanceSessionTime, StateMachine, StateMachineError


def _threshold_for_next_save(sm, sid, package, context, actor_id):
    """Set the DC one higher than a certain unmodified Strength save."""
    snapshot = sm.read_noncombat_snapshot(sid, package, context=context)
    (actor,) = (actor for actor in snapshot.character_states if actor.entity_id == actor_id)
    assert "str" not in actor.save_proficiencies
    rng = sm.read_rng_context(sid, package, context=context).state.restore()
    return rng.randint(1, 20) + ability_modifier(actor.strength) + 1


def test_public_bless_bonus_after_reopen_and_expiry_rollback(
    timed_spell_world, tmp_path, monkeypatch
):
    sm, sid, package, context, cast = _warded_world(timed_spell_world)
    actor_id = cast.actor_id
    loader = sm._rules.loader
    database = tmp_path / "timed-spell.sqlite"
    with sm:
        (instance_id,) = sm._conn.execute(
            "SELECT effect_instance_id FROM ongoing_effects "
            "WHERE session_id=? AND target_id=? AND cast_command_id=?",
            (sid, actor_id, cast.command_id),
        ).fetchone()
        assert instance_id

    with StateMachine(database, dnd_loader=loader) as reopened:
        seen = []
        evaluate = reopened._rules._evaluate_dnd

        async def observe(request):
            if request.payload.kind == "rules.save":
                seen.append(getattr(request, "save_roll_bonus", None))
            return await evaluate(request)

        monkeypatch.setattr(reopened._rules, "_evaluate_dnd", observe)
        active = save_command(
            reopened,
            sid,
            package,
            context,
            ability="str",
            dc=_threshold_for_next_save(reopened, sid, package, context, actor_id),
            command_id="bonus-dice.active",
        )
        display_source = f"effect:blessed@cast:blessed:{actor_id}"
        active_receipt, active_roll = _save_roll(
            reopened, sid, package, context, active, bonus_source=display_source
        )
        assert active_roll["succeeded"] is True
        (source,) = (
            item.get("effect_source")
            for item in active_roll["roll_detail"]["modifiers"]
            if item["kind"] == "die"
        )
        assert source is not None
        assert source["effect_instance_id"] == instance_id
        assert source["rule_entry_id"]
        (active_fact,) = seen
        assert active_fact.holder_id == actor_id and active_fact.use == "save"
        (entry,) = active_fact.entries
        assert entry.source.effect_instance_id == instance_id
        assert entry.source.rule_entry_id == source["rule_entry_id"]

        expiry = command(
            reopened, sid, package, context, AdvanceSessionTime(60), "bonus-dice.expiry"
        )
        before = reopened.read_noncombat_snapshot(sid, package, context=context)
        before_rng = reopened.read_rng_context(sid, package, context=context)
        before_events = reopened.read_events(sid, package, context=context)
        reopened._conn.execute(
            "CREATE TEMP TRIGGER fail_bonus_expiry BEFORE INSERT ON command_receipts "
            "WHEN NEW.command_id='bonus-dice.expiry' "
            "BEGIN SELECT RAISE(ABORT, 'injected bonus expiry failure'); END"
        )
        with pytest.raises(StateMachineError) as failure:
            reopened.submit_command(expiry, package, context=context)
        assert failure.value.code == "storage_error"
        assert reopened.read_noncombat_snapshot(sid, package, context=context) == before
        assert reopened.read_rng_context(sid, package, context=context) == before_rng
        assert reopened.read_events(sid, package, context=context) == before_events
        assert (
            reopened.get_command_receipt(sid, expiry.command_id, package, context=context) is None
        )
        restored_fact = reopened._characters.effects.roll_bonus_dice(sid, actor_id, use="save")
        (surviving,) = restored_fact.entries
        assert surviving.source.effect_instance_id == instance_id
        reopened._conn.execute("DROP TRIGGER fail_bonus_expiry")

        expiry_receipt = reopened.submit_command(expiry, package, context=context)
        assert expiry_receipt.status == "committed", expiry_receipt
        assert reopened.submit_command(expiry, package, context=context) == expiry_receipt
        assert reopened.read_rng_context(sid, package, context=context) == before_rng
        ended = save_command(
            reopened,
            sid,
            package,
            context,
            ability="str",
            dc=_threshold_for_next_save(reopened, sid, package, context, actor_id),
            command_id="bonus-dice.ended",
        )
        ended_receipt, ended_roll = _save_roll(reopened, sid, package, context, ended)
        assert ended_roll["succeeded"] is False
        assert len(seen) == 2
        assert seen[1].holder_id == actor_id and seen[1].use == "save"
        assert not seen[1].entries

    with StateMachine(database, dnd_loader=loader) as final:
        for saved, receipt, roll in (
            (active, active_receipt, active_roll),
            (ended, ended_receipt, ended_roll),
        ):
            assert final.submit_command(saved, package, context=context) == receipt
            assert final.get_command_rolls(sid, saved.command_id, package, context=context)[
                "rolls"
            ] == [roll]
        assert final.submit_command(expiry, package, context=context) == expiry_receipt

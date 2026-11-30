"""Candidate registration, exact-source selection and ordinary-save adoption."""

import pytest
from dnd5e_engine.activities.effects import passive_effect_to_active_effect
from dnd5e_engine.evaluation_effects import effect_state
from dnd5e_engine.events import RollDieModifier
from item_support import NPC
from spatial_support import submit
from test_faerie_fire import _grow_remote
from test_real_saves import save_command
from test_save_effect_dependencies import _warded_world
from test_scoped_runtime_validation import measure
from test_timed_spell_cast import timed_spell_world as timed_spell_world

import trpg_state_machine.ongoing_effects as owner
from trpg_state_machine import AdvanceSessionTime, StateMachineError


def _add(sm, sid, holder, spell_id, instance_id, deadline):
    """Adopt one fixed legal effect application without another public caster."""
    spell = sm._rules.loader.get_spell(spell_id)
    effect = effect_state(
        passive_effect_to_active_effect(
            spell.passive_effects[0],
            target_id=holder,
            caster_id=NPC,
            concentration=True,
        )
    ).model_copy(update={"effect_instance_id": instance_id})
    return sm._characters.effects.add_effect(
        sid, effect.model_dump(mode="json"), expires_tick=deadline
    )


def _dice(sm, sid, package, context, command_id):
    """Read exact signed die sources from a committed ordinary-save receipt."""
    command = save_command(sm, sid, package, context, command_id=command_id)
    receipt = sm.submit_command(command, package, context=context)
    assert receipt.status == "committed", receipt
    return _recorded_dice(sm, sid, package, context, command_id)


def _recorded_dice(sm, sid, package, context, command_id):
    (roll,) = sm.get_command_rolls(sid, command_id, package, context=context)["rolls"]
    return [
        (die["effect_source"]["effect_instance_id"], die["value"])
        for die in roll["roll_detail"]["modifiers"]
        if die["kind"] == "die"
    ]


def test_multiple_effect_instances_keep_recency_and_original_deadlines(timed_spell_world):
    sm, sid, package, context, cast = _warded_world(timed_spell_world)
    with sm:
        holder = cast.actor_id
        effects = sm._characters.effects
        (old,) = effects.roll_bonus_dice(sid, holder, use="save").entries
        old_id = old.source.effect_instance_id
        assert effects.roll_bonus_dice(sid, NPC, use="attack").entries
        with sm._store.transaction(write=True):
            with pytest.raises(RuntimeError, match="injected"), sm._store.savepoint():
                _add(sm, sid, holder, "bless", "ward-rollback", 20)
                assert effects.roll_bonus_dice(sid, holder, use="save").entries[
                    -1
                ].source.effect_instance_id == ("ward-rollback")
                raise RuntimeError("injected")
            assert effects.roll_bonus_dice(sid, holder, use="save").entries == (old,)
            _add(sm, sid, holder, "bane", "bane-peer", 90)
            discarded = _add(sm, sid, holder, "bless", "ward-discarded", 20)
            _add(sm, sid, holder, "bless", "ward-latest", 30)
        assert [
            entry.source.effect_instance_id
            for entry in effects.roll_bonus_dice(sid, holder, use="save").entries
        ] == [old_id, "bane-peer", "ward-discarded", "ward-latest"]
        with sm._store.transaction(write=True):
            effects.remove_effect(sid, *discarded)
        with pytest.raises(StateMachineError, match="missing"), sm._store.transaction(write=True):
            effects.remove_effect(sid, *discarded)
        assert [
            (instance_id, value > 0)
            for instance_id, value in _dice(sm, sid, package, context, "latest-die")
        ] == [("bane-peer", False), ("ward-latest", True)]
        assert submit(
            sm, sid, package, context, AdvanceSessionTime(30), "expire-latest"
        ).status == ("committed")
        assert [
            (instance_id, value > 0)
            for instance_id, value in _dice(sm, sid, package, context, "fallback-die")
        ] == [(old_id, True), ("bane-peer", False)]
        (deadline,) = sm._conn.execute(
            "SELECT expires_tick FROM ongoing_effects WHERE session_id=? AND effect_instance_id=?",
            (sid, old_id),
        ).fetchone()
        assert deadline == 60
        assert submit(sm, sid, package, context, AdvanceSessionTime(60), "expire-old").status == (
            "committed"
        )
        assert [
            instance_id for instance_id, _ in _dice(sm, sid, package, context, "remaining-penalty")
        ] == ["bane-peer"]
        assert submit(sm, sid, package, context, AdvanceSessionTime(90), "expire-bane").status == (
            "committed"
        )
        assert _dice(sm, sid, package, context, "none-left") == []


def test_unrelated_effects_do_not_expand_roll_bonus_reads(timed_spell_world, monkeypatch):
    sm, sid, package, context, cast = _warded_world(timed_spell_world)
    with sm:
        compiled = []
        requested = []
        original = owner.effect_roll_bonus_entries
        read = sm._store.memory.select

        def count(effect, loader, **kwargs):
            compiled.append(kwargs["holder_id"])
            return original(effect, loader, **kwargs)

        def track(sql, parameters):
            if sql.startswith(
                "SELECT * FROM ongoing_effects WHERE session_id=? AND target_id=? AND effect_id=?"
            ):
                requested.append(parameters)
            return read(sql, parameters)

        monkeypatch.setattr(owner, "effect_roll_bonus_entries", count)
        monkeypatch.setattr(sm._store.memory, "select", track)
        samples = []
        for remote in (0, 12):
            if remote:
                _grow_remote(sm, sid, remote)
                with sm._store.transaction(write=True):
                    for index in range(remote):
                        _add(sm, sid, NPC, "bless", f"unrelated-ward-{index}", 60)
            command = save_command(sm, sid, package, context, command_id=f"local-save-{remote}")
            sm._store.memory.clear()
            compiled.clear()
            requested.clear()
            with measure(sm) as (counts, _):
                receipt = sm.submit_command(command, package, context=context)
            assert receipt.status == "committed", receipt
            dice = _recorded_dice(sm, sid, package, context, command.command_id)
            assert len(dice) == 1
            assert compiled == [cast.actor_id]
            assert requested == [
                (sid, cast.actor_id, "effect:blessed"),
                (sid, cast.actor_id, "effect:bane"),
            ]
            samples.append(counts["sql_rows"])
        assert samples[0] == samples[1]


def test_save_refuses_untagged_duplicate_effect_die(timed_spell_world, monkeypatch):
    sm, sid, package, context, _ = _warded_world(timed_spell_world)
    with sm:
        original = sm._rules._evaluate_dnd

        async def duplicate(request):
            result = await original(request)
            (event,) = result.proposed_events
            (die,) = (
                part for part in event.roll_detail.modifiers if isinstance(part, RollDieModifier)
            )
            event.roll_detail.modifiers.append(die.model_copy(update={"effect_source": None}))
            return result

        command = save_command(sm, sid, package, context, command_id="duplicate-bonus")
        rng = sm.read_rng_context(sid, package, context=context)
        with monkeypatch.context() as patch:
            patch.setattr(sm._rules, "_evaluate_dnd", duplicate)
            with pytest.raises(StateMachineError, match="Save dice differ from bound sources"):
                sm.submit_command(command, package, context=context)
        assert sm.read_rng_context(sid, package, context=context) == rng
        assert sm.submit_command(command, package, context=context).status == "committed"

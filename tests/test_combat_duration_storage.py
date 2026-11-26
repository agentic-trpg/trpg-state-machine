"""Effects-owner countdown transitions and the public WorldTime expiry consumer."""

from dataclasses import replace

import pytest
from item_support import NPC
from spatial_support import submit
from test_timed_spell_cast import cast_command
from test_timed_spell_cast import timed_spell_world as timed_spell_world

from trpg_state_machine import AdvanceSessionTime, StateMachine, StateMachineError
from trpg_state_machine.ongoing_effects import StoredCombatDuration
from trpg_state_machine.storage import CURRENT_SCHEMA_VERSION


def _opened_world(timed_spell_world, filename):
    def configure(data):
        data["rule_bindings"].pop("combat_foundation")

    return timed_spell_world(database=filename, configure=configure)


def _cast(session, command_id, *, target_id=None):
    sm, _, package, context = session
    command = cast_command(session, command_id=command_id, target_id=target_id)
    assert sm.submit_command(command, package, context=context).status == "committed"
    return command.actor_id


def test_clock_conversion_rollback_and_restoration_use_existing_world_consumer(
    tmp_path, timed_spell_world
):
    session = _opened_world(timed_spell_world, "effect-duration.sqlite")
    sm, sid, package, context = session
    with sm:
        pc = _cast(session, "convert-this", target_id=NPC)
        _cast(session, "elapsed-sibling")
        owner = sm._characters.effects
        original = owner.elapsed_combat_candidates(sid, (NPC,), 0)[0]
        assert (original.cast_by, original.cast_spell_id, original.cast_command_id) == (
            pc,
            "longstrider",
            "convert-this",
        )
        clock = StoredCombatDuration(original.identity, pc, "turn_end", 3, None)
        assert sm._conn.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION
        old_effects = owner.for_targets(sid, (NPC, pc))

        with sm._store.transaction(write=True):
            with pytest.raises(RuntimeError, match="rollback clock"), sm._store.savepoint():
                owner.convert_combat_duration(
                    sid, "battle", expected_expires_tick=original.expires_tick, clock=clock
                )
                assert owner.combat_duration_clocks(sid, "battle") == (clock,)
                assert owner.elapsed_combat_candidates(sid, (NPC,), 0) == ()
                raise RuntimeError("rollback clock")
            assert owner.combat_duration_clocks(sid, "battle") == ()
            assert owner.elapsed_combat_candidates(sid, (NPC,), 0) == (original,)
            with pytest.raises(StateMachineError, match="deadline or identity changed"):
                owner.convert_combat_duration(
                    sid, "battle", expected_expires_tick=original.expires_tick + 1, clock=clock
                )
            owner.convert_combat_duration(
                sid, "battle", expected_expires_tick=original.expires_tick, clock=clock
            )

        assert owner.for_targets(sid, (NPC, pc)) == old_effects
        assert owner.spell_application(sid, original.identity) is None
        assert (
            submit(
                sm, sid, package, context, AdvanceSessionTime(original.expires_tick), "old-deadline"
            ).status
            == "committed"
        )
        assert owner.for_targets(sid, (NPC, pc)) == [old_effects[0]]
        expiries = [
            event
            for event in sm.read_events(sid, package, context=context)
            if event.event_type == "effect.expired"
        ]
        assert [event.payload["identity"][0] for event in expiries] == [pc]

        current = replace(clock, remaining_rounds=2, last_consumed_turn_serial=0)
        current_tick = original.expires_tick
        deadline = current_tick + 12
        with sm._store.transaction(write=True):
            owner.apply_combat_duration(sid, "battle", expected=clock, clock=current)
            with pytest.raises(StateMachineError, match="pre-value changed"):
                owner.apply_combat_duration(sid, "battle", expected=clock)
            with pytest.raises(StateMachineError, match="pre-value changed"):
                owner.apply_combat_duration(
                    sid,
                    "battle",
                    expected=current,
                    restored_expires_tick=deadline,
                    expected_tick=current_tick - 1,
                )
            owner.apply_combat_duration(
                sid,
                "battle",
                expected=current,
                restored_expires_tick=deadline,
                expected_tick=current_tick,
            )
        assert owner.combat_duration_clocks(sid, "battle") == ()
        assert owner.elapsed_combat_candidates(sid, (NPC,), current_tick) == (
            replace(original, expires_tick=deadline),
        )
        assets = sm._rules.loader

    with StateMachine(tmp_path / "effect-duration.sqlite", dnd_loader=assets) as sm:
        owner = sm._characters.effects
        retained = owner.spell_application(sid, original.identity)
        assert retained.expires_tick == deadline
        assert retained.cast_command_id == original.cast_command_id
        assert (
            submit(
                sm, sid, package, context, AdvanceSessionTime(deadline), "restored-deadline"
            ).status
            == "committed"
        )
        assert owner.for_targets(sid, (NPC, pc)) == []
        (expiry,) = [
            event
            for event in sm.read_events(sid, package, context=context)
            if event.event_type == "effect.expired" and event.payload["boundary_tick"] == deadline
        ]
        assert tuple(expiry.payload["identity"]) == original.identity


def test_combat_clock_lookup_stays_bounded_with_unrelated_rows(timed_spell_world):
    def measure(unrelated_count):
        session = _opened_world(
            timed_spell_world, f"effect-duration-scale-{unrelated_count}.sqlite"
        )
        sm, sid, package, context = session
        with sm:
            pc = _cast(session, "fixed")
            owner = sm._characters.effects
            (effect,) = owner.for_targets(sid, (pc,))
            copied = {**effect, "target_id": NPC}
            copied.pop("effect_instance_id", None)
            with sm._store.transaction(write=True):
                for number in range(unrelated_count):
                    origin = f"unrelated.{number}"
                    owner.add_effect(
                        sid,
                        {**copied, "origin": origin},
                        expires_tick=13,
                        cast_by=pc,
                        cast_spell_id="longstrider",
                        cast_command_id=origin,
                    )
                    owner.convert_combat_duration(
                        sid,
                        "other-battle",
                        expected_expires_tick=13,
                        clock=StoredCombatDuration(
                            (NPC, copied["id"], origin), pc, "turn_start", 3, None
                        ),
                    )
            (fixed,) = owner.elapsed_combat_candidates(sid, (pc,), 0)
            clock = StoredCombatDuration(fixed.identity, pc, "turn_end", 3, None)
            with sm._store.transaction(write=True):
                owner.convert_combat_duration(
                    sid, "fixed-battle", expected_expires_tick=fixed.expires_tick, clock=clock
                )

            indexed_sql = []
            indexed_steps = 0
            reading_clock = False

            def trace(sql):
                nonlocal reading_clock
                reading_clock = sql.startswith("SELECT e.target_id")
                if reading_clock:
                    indexed_sql.append(sql)

            def progress():
                nonlocal indexed_steps
                indexed_steps += reading_clock

            sm._conn.set_trace_callback(trace)
            sm._conn.set_progress_handler(progress, 1)
            try:
                assert owner.combat_duration_clocks(sid, "fixed-battle") == (clock,)
            finally:
                sm._conn.set_progress_handler(None, 0)
                sm._conn.set_trace_callback(None)
            (sql,) = indexed_sql
            (plan,) = sm._conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
            assert "SEARCH" in plan[3] and "INDEX ongoing_effects_combat_duration" in plan[3]
            assert indexed_steps > 0
            return indexed_steps

    assert measure(2) == measure(130)


def test_clock_expiration_preserves_exact_sibling_and_link_until_the_last_removal(
    timed_spell_world,
):
    session = _opened_world(timed_spell_world, "effect-duration-concentration.sqlite")
    sm, sid, _, _ = session
    with sm:
        pc = _cast(session, "effect-template")
        owner = sm._characters.effects
        (template,) = owner.for_targets(sid, (pc,))
        template.pop("effect_instance_id", None)
        group_id = "test.duration.concentration"
        members = tuple(
            {
                "effect": {
                    **template,
                    "id": effect_id,
                    "origin": group_id,
                    "statuses": ["restrained"],
                },
                "conditions": ["restrained"],
                "expires_tick": 6,
                "cast_by": pc,
                "cast_spell_id": "longstrider",
                "cast_command_id": group_id,
            }
            for effect_id in ("effect.one", "effect.two")
        )
        clocks = tuple(
            StoredCombatDuration((pc, member["effect"]["id"], group_id), pc, "turn_end", 1, None)
            for member in members
        )
        with sm._store.transaction(write=True):
            owner.create_concentration(sid, group_id, pc, "effect.one", 0, members)
            for clock in clocks:
                owner.convert_combat_duration(sid, "battle", expected_expires_tick=6, clock=clock)
        first, second = clocks
        assert owner.concentration_group(sid, pc).actor_members == (first.identity, second.identity)
        assert owner.linked_condition_names(sid, pc) == ["restrained", "restrained"]
        assert [
            condition["source_effect_id"] for condition in owner.actor_conditions(sid, pc, [])
        ] == [
            first.identity[1],
            second.identity[1],
        ]
        with sm._store.transaction(write=True):
            owner.apply_combat_duration(sid, "battle", expected=first)
        assert owner.combat_duration_clocks(sid, "battle") == (second,)
        assert owner.concentration_group(sid, pc).actor_members == (second.identity,)
        assert owner.linked_condition_names(sid, pc) == ["restrained"]
        assert [
            condition["source_effect_id"] for condition in owner.actor_conditions(sid, pc, [])
        ] == [
            second.identity[1],
        ]

        with sm._store.transaction(write=True):
            owner.apply_combat_duration(sid, "battle", expected=second)
        assert owner.combat_duration_clocks(sid, "battle") == ()
        assert owner.concentration_group(sid, pc) is None
        assert owner.linked_condition_names(sid, pc) == []


def test_same_source_instances_keep_exact_deadlines_and_shared_condition(
    tmp_path, timed_spell_world
):
    """Local owner fixture establishes two independently admitted instances of one effect."""
    session = _opened_world(timed_spell_world, "same-source-effects.sqlite")
    sm, sid, package, context = session
    with sm:
        pc = _cast(session, "profile")
        owner = sm._characters.effects
        (template,) = owner.for_targets(sid, (pc,))
        basic = (pc, "effect:shared-fixture", "test.same-source")
        first, second = ((*basic, name) for name in ("first-instance", "second-instance"))
        with sm._store.transaction(write=True):
            for instance, deadline in ((first, 6), (second, 12)):
                owner.add_effect(
                    sid,
                    {
                        **template,
                        "id": basic[1],
                        "origin": basic[2],
                        "effect_instance_id": instance[3],
                        "changes": [],
                        "statuses": ["restrained"],
                    },
                    expires_tick=deadline,
                    conditions=["restrained"],
                    cast_by=pc,
                    cast_spell_id="fixture-spell",
                    cast_command_id=instance[3],
                )
            with pytest.raises(StateMachineError, match="ambiguous"):
                owner.remove_effect(sid, *basic)
            with pytest.raises(StateMachineError, match="instance metadata differs"):
                owner.remove_effect(sid, pc, basic[1], "forged-source", first[3])
            clock = StoredCombatDuration(first, pc, "turn_end", 3, None)
            with pytest.raises(RuntimeError, match="undo clock"), sm._store.savepoint():
                owner.convert_combat_duration(sid, "battle", expected_expires_tick=6, clock=clock)
                assert owner.combat_duration_clocks(sid, "battle") == (clock,)
                assert owner.next_due_world_effect(sid, 12)["effect_instance_id"] == second[3]
                after_one = replace(clock, remaining_rounds=2, last_consumed_turn_serial=1)
                owner.apply_combat_duration(sid, "battle", expected=clock, clock=after_one)
                assert owner.combat_duration_clocks(sid, "battle") == (after_one,)
                raise RuntimeError("undo clock")
            with pytest.raises(RuntimeError, match="undo exact expiry"), sm._store.savepoint():
                owner.expire_world_effect(sid, first[3], 6)
                assert [
                    effect["effect_instance_id"]
                    for effect in owner.for_targets(sid, (pc,))
                    if effect["origin"] == basic[2]
                ] == [second[3]]
                raise RuntimeError("undo exact expiry")
            assert owner.next_due_world_effect(sid, 6)["effect_instance_id"] == first[3]
        with (
            sm._store.transaction(write=True),
            pytest.raises(StateMachineError, match="deadline or identity changed"),
        ):
            owner.expire_world_effect(sid, first[3], 12)
        assets = sm._rules.loader

    with StateMachine(tmp_path / "same-source-effects.sqlite", dnd_loader=assets) as sm:
        owner = sm._characters.effects
        assert [
            effect["effect_instance_id"]
            for effect in owner.for_targets(sid, (pc,))
            if effect["origin"] == basic[2]
        ] == [first[3], second[3]]
        for identity in (first, second):
            application = owner.spell_application(sid, basic, cast_command_id=identity[3])
            assert application.identity == identity
        assert owner.spell_application(sid, basic, cast_command_id="unknown-cast") is None
        assert owner.linked_condition_names(sid, pc) == ["restrained"]
        for identity, tick, remaining in ((first, 6, ["restrained"]), (second, 12, [])):
            receipt = submit(
                sm, sid, package, context, AdvanceSessionTime(tick), f"deadline.{tick}"
            )
            assert receipt.status == "committed", receipt
            (expiry,) = [
                event
                for event in sm.read_events(sid, package, context=context)
                if event.event_seq in receipt.event_seqs and event.event_type == "effect.expired"
            ]
            assert tuple(expiry.payload["identity"]) == identity
            assert owner.linked_condition_names(sid, pc) == remaining

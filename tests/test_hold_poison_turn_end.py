"""Public Pass adoption of canonical Hold and independent Poison effects."""

from dataclasses import replace

import pytest
from dnd5e_engine import evaluation_actual_phase, evaluation_turn
from dnd5e_engine.activities.effects import bind_effect_lifecycle, passive_effect_to_active_effect
from dnd5e_engine.effect_lifecycle import OngoingEffectLifecycle, effect_identity
from dnd5e_engine.evaluation_effects import effect_state
from dnd5e_engine.evaluation_state import LifecycleRecord
from dnd5e_engine.hold_person_rules import hold_person_effect
from dnd5e_srd_data import BundledAssetLoader
from item_support import NPC
from test_dnd_ledger_scope import stored_state
from test_hold_effect_atomicity import _effect_counts
from test_hold_effect_candidate import SECOND_TARGET, hold_world, pass_command
from test_hold_multiple_targets import _engine_events

from trpg_state_machine import StateMachine, StateMachineError


def _seed_pair(
    sm,
    sid,
    package,
    context,
    *,
    poison_first,
    poison_dc=17,
    later_poisons=(),
    exact_poison_ids=(),
):
    """Seed canonical typed effects through the persistent Effects owner."""
    canonical = BundledAssetLoader()
    initial = sm.read_combat_snapshot(sid, package, context=context)
    caster = sm.read_session(sid, package, context=context).pc_actor_id
    advance = sm.submit_command(
        pass_command(sid, initial, "seed.caster.pass"), package, context=context
    )
    assert advance.status == "committed", advance
    initial = sm.read_combat_snapshot(sid, package, context=context)
    assert initial.combat_state.initiative_ids[initial.combat_state.current_turn_index] == NPC
    hold = effect_state(hold_person_effect(canonical.get_spell("hold-person"), caster, NPC, 15))
    hold_identity = (hold.target_id, hold.id, hold.origin)
    hold_clock = OngoingEffectLifecycle.from_application(
        hold_identity,
        hold.lifecycle,
        initial.combat_state.turn_serial,
        initial.combat_state.round_number,
    )
    feature = canonical.get_feature("cunning-strike")
    binding = feature.attack_riders["n64fvJMT9fPUy7DH"].effects[0]
    definition = next(p for p in feature.passive_effects if p.id == binding.effect_id)
    poisons = [
        effect_state(
            bind_effect_lifecycle(
                passive_effect_to_active_effect(definition, target_id=NPC, caster_id=source),
                binding.lifecycle,
                source_id=source,
                source_kind="feature",
                source_slug="cunning-strike",
                activity_id="n64fvJMT9fPUy7DH",
                save_ability="con",
                save_dc=dc,
                is_magical=False,
            )
        )
        for source, dc in ((caster, poison_dc), *later_poisons)
    ]
    if exact_poison_ids:
        poisons = [
            poison.model_copy(update={"effect_instance_id": instance})
            for poison, instance in zip(poisons, exact_poison_ids, strict=True)
        ]
    with sm._transaction(write=True):
        sm._characters.effects.create_concentration(
            sid,
            "seed:hold",
            caster,
            hold.id,
            9,
            (
                {
                    "effect": hold.model_dump(mode="json"),
                    "ordinal": 1 if poison_first else 0,
                    "conditions": ["paralyzed"],
                    "lifecycle": LifecycleRecord(
                        identity=hold_identity, state=hold_clock
                    ).model_dump(mode="json")["state"],
                },
            ),
        )
        for index, poison in enumerate(poisons):
            identity = effect_identity(poison)
            clock = OngoingEffectLifecycle.from_application(
                identity,
                poison.lifecycle,
                initial.combat_state.turn_serial,
                initial.combat_state.round_number,
            )
            sm._characters.effects.add_effect(
                sid,
                poison.model_dump(mode="json"),
                ordinal=(0 if poison_first else 1) if index == 0 else index + 1,
                conditions=["poisoned"],
                lifecycle=LifecycleRecord(identity=identity, state=clock).model_dump(mode="json")[
                    "state"
                ],
            )
    paired = sm.read_combat_snapshot(sid, package, context=context)
    assert paired.combat_state.concentration_chain == {caster: [hold_identity]}
    assert paired.combat_state.concentration_rounds_remaining == {caster: 9}
    poison = poisons[0]
    expected = [poison.id, "effect:paralyzed"] if poison_first else ["effect:paralyzed", poison.id]
    assert [effect.id for effect in paired.effect_states] == (
        expected + [effect.id for effect in poisons[1:]]
    )
    return caster, paired, poison


@pytest.mark.parametrize(
    ("seed", "poison_dc", "poison_first"),
    [(0, 17, False), (0, 17, True), (0, 1, False), (1, 1, True), (5, 1, False)],
)
def test_public_pass_resolves_both_effects_in_owner_order(
    tmp_path, context, monkeypatch, seed, poison_dc, poison_first
):
    """Both ordinals, retained peers and two expiries follow real save results."""
    sm, sid, package, loader, db = hold_world(tmp_path, context, seed=seed, poison_assets=True)
    with sm:
        caster, before, poison = _seed_pair(
            sm, sid, package, context, poison_first=poison_first, poison_dc=poison_dc
        )
        old_rng = sm.read_rng_context(sid, package, context=context)
        command = pass_command(sid, before, f"pair.pass.{seed}.{poison_dc}.{poison_first}")
        seen_saves = []
        resolve_save = evaluation_actual_phase.resolve_snapshot_save

        def observe_save(actor, payload, rng, **kwargs):
            """Observe the candidate actor without replacing the real save calculation."""
            seen_saves.append((payload.ability, {c.condition for c in actor.conditions}))
            return resolve_save(actor, payload, rng, **kwargs)

        if seed == 5 and poison_dc == 1 and not poison_first:
            monkeypatch.setattr(evaluation_actual_phase, "resolve_snapshot_save", observe_save)
        exact_ids = [
            row[0]
            for row in sm._conn.execute(
                "SELECT effect_instance_id FROM ongoing_effects "
                "WHERE session_id=? AND target_id=? ORDER BY ordinal",
                (sid, NPC),
            )
        ]
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "committed", receipt
        events = _engine_events(sm, sid, package, context, receipt)
        saves = [event for event in events if event["type"] == "save_rolled"]
        assert [event["ability"] for event in saves] == (
            ["con", "wis"] if poison_first else ["wis", "con"]
        )
        assert [event["effect_instance_id"] for event in saves] == exact_ids
        assert [
            roll["effect_instance_id"]
            for roll in sm.get_command_rolls(sid, command.command_id, package, context=context)[
                "rolls"
            ]
            if roll["type"] == "save_rolled"
        ] == exact_ids
        if seed == 5 and poison_dc == 1 and not poison_first:
            assert seen_saves == [
                ("wis", {"paralyzed", "poisoned"}),
                ("con", {"poisoned"}),
            ]
            assert [
                (event["type"], event.get("ability", event.get("effect_id")))
                for event in events
                if event["type"] in ("save_rolled", "effect_expired")
            ] == [
                ("save_rolled", "wis"),
                ("effect_expired", "effect:paralyzed"),
                ("save_rolled", "con"),
                ("effect_expired", poison.id),
            ]
        after = sm.read_combat_snapshot(sid, package, context=context)
        retained = {
            ("effect:paralyzed" if save["ability"] == "wis" else poison.id)
            for save in saves
            if not save["succeeded"]
        }
        assert {effect.id for effect in after.effect_states} == retained
        target = next(actor for actor in after.character_states if actor.entity_id == NPC)
        assert {condition.condition for condition in target.conditions} == (
            {
                "paralyzed" if effect_id == "effect:paralyzed" else "poisoned"
                for effect_id in retained
            }
        )
        assert {clock.identity[1] for clock in after.combat_state.effect_lifecycles} == retained
        assert {link.identity[1] for link in after.combat_state.conditions_by_effect} == retained
        assert [
            identity[1] for identity in after.combat_state.concentration_chain.get(caster, [])
        ] == (["effect:paralyzed"] if "effect:paralyzed" in retained else [])
        assert _effect_counts(sm, sid) == (int("effect:paralyzed" in retained), len(retained))
        assert after.world_version == before.world_version + 3 == receipt.world_version
        assert after.combat_state.round_number == before.combat_state.round_number + 1
        assert after.combat_state.turn_serial == before.combat_state.turn_serial + 1
        assert [
            (event.world_version, event.payload["engine_event"]["type"])
            for event in sm.read_events(sid, package, context=context)
            if event.event_seq in receipt.event_seqs
            and event.payload.get("engine_event", {}).get("type")
            in {"save_rolled", "turn_ended", "round_ended", "round_started", "turn_started"}
        ] == [
            (before.world_version + 1, "save_rolled"),
            (before.world_version + 1, "save_rolled"),
            (before.world_version + 1, "turn_ended"),
            (before.world_version + 1, "round_ended"),
            (before.world_version + 2, "round_started"),
            (before.world_version + 3, "turn_started"),
        ]
        final_rng = sm.read_rng_context(sid, package, context=context)
        assert final_rng.version == old_rng.version + 1 and final_rng.state != old_rng.state
        assert sm.submit_command(command, package, context=context) == receipt
        assert sm.read_combat_snapshot(sid, package, context=context) == after
    with StateMachine(db, dnd_loader=loader) as reopened:
        assert reopened.read_combat_snapshot(sid, package, context=context) == after
        assert reopened.read_rng_context(sid, package, context=context) == final_rng
        assert (
            reopened.get_command_receipt(sid, command.command_id, package, context=context)
            == receipt
        )


def test_public_pass_keeps_the_last_poison_source_after_three_eligible_effects(tmp_path, context):
    """Resolve three actual TurnEnd entries and keep the still-active exact source."""
    sm, sid, package, _, _ = hold_world(
        tmp_path, context, seed=5, two_targets=True, poison_assets=True
    )
    with sm:
        _, before, first_poison = _seed_pair(
            sm,
            sid,
            package,
            context,
            poison_first=False,
            poison_dc=1,
            later_poisons=((SECOND_TARGET, 17),),
        )
        last_poison = before.effect_states[-1]
        assert last_poison.id == first_poison.id and last_poison.origin != first_poison.origin
        command = pass_command(sid, before, "three-effect-turn-end")
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "committed", receipt
        events = _engine_events(sm, sid, package, context, receipt)
        saves = [event for event in events if event["type"] == "save_rolled"]
        assert [(save["ability"], save["dc"], save["succeeded"]) for save in saves] == [
            ("wis", 15, True),
            ("con", 1, True),
            ("con", 17, False),
        ]
        assert not any(
            event["type"] == "condition_removed" and event["condition"] == "poisoned"
            for event in events
        )
        after = sm.read_combat_snapshot(sid, package, context=context)
        assert after.effect_states == (last_poison,)
        target = next(actor for actor in after.character_states if actor.entity_id == NPC)
        assert [condition.condition for condition in target.conditions] == ["poisoned"]
        identity = (last_poison.target_id, last_poison.id, last_poison.origin)
        assert [record.identity for record in after.combat_state.effect_lifecycles] == [identity]
        assert [record.identity for record in after.combat_state.conditions_by_effect] == [identity]
        assert sm.submit_command(command, package, context=context) == receipt


def committed_saves_before_start_failure(
    sm, sid, package, context, command, before, old_rng, old_events
):
    """Verify this command's End and round time survived its failed Start and receipt."""
    saved = sm.read_combat_snapshot(sid, package, context=context)
    assert saved.world_version == before.world_version + 2
    assert saved.combat_state.round_number == before.combat_state.round_number + 1
    assert saved.combat_state.turn_serial == before.combat_state.turn_serial + 1
    assert saved.resource_state == before.resource_state
    assert [a.hp_current for a in saved.character_states] == [
        a.hp_current for a in before.character_states
    ]
    progress = sm._combat_records.turn_progress(sid)
    assert (progress["command_id"], progress["phase"], progress["execution_version"]) == (
        command.command_id,
        "turn_start",
        saved.world_version,
    )
    all_events = sm.read_events(sid, package, context=context)
    assert all_events[: len(old_events)] == old_events
    committed = all_events[len(old_events) :]
    assert all(e.source_command_id == command.command_id for e in committed)
    assert not any(
        e.payload.get("engine_event", {}).get("type") == "turn_started" for e in committed
    )
    (time_advance,) = [e for e in committed if e.event_type == "game.time_advanced"]
    assert time_advance.payload["game_tick"] - time_advance.payload["previous_tick"] == 6
    assert time_advance.world_version == saved.world_version
    rng = sm.read_rng_context(sid, package, context=context)
    assert rng.version == old_rng.version + 1 and rng.state != old_rng.state
    assert sm.get_command_receipt(sid, command.command_id, package, context=context) is None
    saves = [
        e.payload["engine_event"]
        for e in committed
        if e.payload.get("engine_event", {}).get("type") == "save_rolled"
    ]
    return saved, rng, tuple(e.event_seq for e in committed), saves


def test_pair_pass_late_receipt_failure_rolls_back_and_retries(tmp_path, context):
    """A failed final Start retains both committed saves, expiries, and Round time."""
    sm, sid, package, loader, db = hold_world(tmp_path, context, seed=5, poison_assets=True)
    with sm:
        _seed_pair(sm, sid, package, context, poison_first=False, poison_dc=1)
        before = sm.read_combat_snapshot(sid, package, context=context)
        old_rng = sm.read_rng_context(sid, package, context=context)
        old_events = sm.read_events(sid, package, context=context)
        command = pass_command(sid, before, "pair.pass.rollback")
        sm._conn.execute(
            "CREATE TEMP TRIGGER fail_pair_receipt BEFORE INSERT ON command_receipts "
            "WHEN NEW.command_id='pair.pass.rollback' "
            "BEGIN SELECT RAISE(ABORT,'injected pair receipt failure'); END"
        )
        with pytest.raises(StateMachineError) as failure:
            sm.submit_command(command, package, context=context)
        assert failure.value.code == "storage_error"
        assert "injected pair receipt failure" in str(failure.value.__cause__)
        saved, saved_rng, event_seqs, saves = committed_saves_before_start_failure(
            sm, sid, package, context, command, before, old_rng, old_events
        )
        assert [(e["ability"], e["succeeded"]) for e in saves] == [("wis", True), ("con", True)]
        assert not saved.effect_states and not saved.combat_state.effect_lifecycles
        assert _effect_counts(sm, sid) == (0, 0)
        sm._conn.execute("DROP TRIGGER fail_pair_receipt")
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "committed", receipt
        assert receipt.world_version == saved.world_version + 1
        assert receipt.event_seqs[: len(event_seqs)] == event_seqs
        assert [
            e
            for e in _engine_events(sm, sid, package, context, receipt)
            if e["type"] == "save_rolled"
        ] == saves
        after = sm.read_combat_snapshot(sid, package, context=context)
        assert not after.effect_states
        assert _effect_counts(sm, sid) == (0, 0)
        final_rng = sm.read_rng_context(sid, package, context=context)
        assert final_rng == saved_rng
        assert sm._combat_records.turn_progress(sid) is None
    with StateMachine(db, dnd_loader=loader) as reopened:
        assert reopened.read_combat_snapshot(sid, package, context=context) == after
        assert reopened.read_rng_context(sid, package, context=context) == final_rng
        assert reopened.submit_command(command, package, context=context) == receipt


def test_pair_pass_rejects_a_saved_repeat_in_the_next_actual_start(tmp_path, context, monkeypatch):
    """Reject foreign phase evidence while retaining the adopted End and Round time."""
    sm, sid, package, _, _ = hold_world(tmp_path, context, seed=5, poison_assets=True)
    with sm:
        _seed_pair(sm, sid, package, context, poison_first=False, poison_dc=1)
        before = sm.read_combat_snapshot(sid, package, context=context)
        rng = sm.read_rng_context(sid, package, context=context)
        events = sm.read_events(sid, package, context=context)
        command = pass_command(sid, before, "pair.pass.forged.start")
        evaluate = evaluation_turn.evaluate_turn_phase
        save = None

        def reuse_prior_save(snapshot, **kwargs):
            """Present the preceding phase's exact instance as new evidence."""
            nonlocal save
            result = evaluate(snapshot, **kwargs)
            proposed = result.evaluation["proposed_events"]
            if kwargs["phase"] == "turn_end":
                save = next(event for event in proposed if event.type == "save_rolled")
                return result
            assert save is not None
            return replace(
                result,
                evaluation={
                    **result.evaluation,
                    "proposed_events": (*proposed, save),
                },
            )

        with monkeypatch.context() as patch:
            patch.setattr(evaluation_turn, "evaluate_turn_phase", reuse_prior_save)
            with pytest.raises(StateMachineError) as error:
                sm.submit_command(command, package, context=context)
        assert error.value.code == "invalid_rule_result"
        saved, saved_rng, event_seqs, saves = committed_saves_before_start_failure(
            sm, sid, package, context, command, before, rng, events
        )
        assert len(saves) == 2
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.world_version == saved.world_version + 1
        assert receipt.event_seqs[: len(event_seqs)] == event_seqs
        assert sm.read_rng_context(sid, package, context=context) == saved_rng
        assert sm.submit_command(command, package, context=context) == receipt


@pytest.mark.parametrize(
    "tamper", ["before_turn_end", "other_target", "missing_id", "unknown_id", "malformed_roll"]
)
def test_pair_pass_rejects_evidence_outside_fixed_phase_scope(
    tmp_path, context, monkeypatch, tamper
):
    """Reject invalid references and types before adopting state, RNG or evidence."""
    sm, sid, package, _, db = hold_world(tmp_path, context, seed=0, poison_assets=True)
    with sm:
        caster, before, _ = _seed_pair(sm, sid, package, context, poison_first=False)
        rng = sm.read_rng_context(sid, package, context=context)
        events = sm.read_events(sid, package, context=context)
        persisted = stored_state(db)
        command = pass_command(sid, before, f"pair.pass.{tamper}")
        evaluate = evaluation_turn.evaluate_turn_phase

        def forge_evidence(snapshot, **kwargs):
            """Keep mechanical results while forging the reported reference or representation."""
            result = evaluate(snapshot, **kwargs)
            if kwargs["phase"] != "turn_end" or kwargs["actor_id"] != NPC:
                return result
            assert result.evaluation["status"] == "accepted"
            proposed = list(result.evaluation["proposed_events"])
            index = next(i for i, event in enumerate(proposed) if event.type == "save_rolled")
            save = proposed[index]
            assert save.target_id == NPC and save.effect_instance_id is not None
            if tamper == "before_turn_end":
                proposed.insert(0, proposed.pop(index))
            elif tamper == "other_target":
                proposed[index] = save.model_copy(update={"target_id": caster})
            elif tamper == "missing_id":
                proposed[index] = save.model_copy(update={"effect_instance_id": None})
            elif tamper == "unknown_id":
                proposed[index] = save.model_copy(update={"effect_instance_id": "unknown:effect"})
            else:
                detail = save.roll_detail.model_copy(update={"d20": {"faces": [13]}})
                proposed[index] = save.model_copy(update={"roll_detail": detail})
            return replace(
                result, evaluation={**result.evaluation, "proposed_events": tuple(proposed)}
            )

        with monkeypatch.context() as patch:
            patch.setattr(evaluation_turn, "evaluate_turn_phase", forge_evidence)
            with pytest.raises(StateMachineError) as error:
                sm.submit_command(command, package, context=context)
        assert error.value.code == "invalid_rule_result"
        assert sm.read_combat_snapshot(sid, package, context=context) == before
        assert sm.read_rng_context(sid, package, context=context) == rng
        assert sm.read_events(sid, package, context=context) == events
        assert stored_state(db) == persisted
        assert sm.get_command_receipt(sid, command.command_id, package, context=context) is None
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "committed", receipt
        assert sm.submit_command(command, package, context=context) == receipt


def test_pair_pass_persists_rule_proposal_order_and_replays_once(tmp_path, context, monkeypatch):
    """Persist the RE sequence even when it differs from the effect storage order."""
    sm, sid, package, _, _ = hold_world(tmp_path, context, seed=0, poison_assets=True)
    with sm:
        _, before, _ = _seed_pair(sm, sid, package, context, poison_first=False)
        command = pass_command(sid, before, "pair.pass.supplied.order")
        evaluate = evaluation_turn.evaluate_turn_phase
        supplied = []
        successors = []

        def alternate_sequence(snapshot, **kwargs):
            """Supply a deliberately distinct engine audit order for an adoption test."""
            result = evaluate(snapshot, **kwargs)
            if kwargs["phase"] != "turn_end" or kwargs["actor_id"] != NPC:
                return result
            events = list(result.evaluation["proposed_events"])
            left, right = [i for i, event in enumerate(events) if event.type == "save_rolled"]
            assert [events[left].ability, events[right].ability] == ["wis", "con"]
            events[left], events[right] = events[right], events[left]
            supplied.append(tuple(event.model_dump(mode="json") for event in events))
            successors.append(result.evaluation["rng_transition"].next_state)
            return replace(
                result, evaluation={**result.evaluation, "proposed_events": tuple(events)}
            )

        monkeypatch.setattr(evaluation_turn, "evaluate_turn_phase", alternate_sequence)
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "committed"
        (phase_events,) = supplied
        persisted = _engine_events(sm, sid, package, context, receipt)
        start = persisted.index(phase_events[0])
        end = persisted.index(phase_events[-1], start)
        assert tuple(persisted[start : end + 1]) == phase_events
        (successor,) = successors
        assert sm.read_rng_context(sid, package, context=context).state == successor
        committed = sm.read_events(sid, package, context=context)
        assert sm.submit_command(command, package, context=context) == receipt
        assert sm.read_events(sid, package, context=context) == committed
        assert supplied == [phase_events]


def test_pass_distinguishes_same_source_and_dc_repeats_by_persisted_identity(tmp_path, context):
    """Publish a distinct exact identity for both otherwise equivalent save labels."""
    sm, sid, package, _, _ = hold_world(tmp_path, context, seed=0, poison_assets=True)
    with sm:
        caster = sm.read_session(sid, package, context=context).pc_actor_id
        exact_ids = ("exact:poison:first", "exact:poison:second")
        _, before, _ = _seed_pair(
            sm,
            sid,
            package,
            context,
            poison_first=False,
            later_poisons=((caster, 17),),
            exact_poison_ids=exact_ids,
        )
        command = pass_command(sid, before, "pair.pass.same.dc")
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "committed"
        assert [
            (event["effect_instance_id"], event["dc"])
            for event in _engine_events(sm, sid, package, context, receipt)
            if event["type"] == "save_rolled" and event["ability"] == "con"
        ] == [(instance_id, 17) for instance_id in exact_ids]
        assert sm.submit_command(command, package, context=context) == receipt


def test_poison_peer_can_continue_after_hold_expires(tmp_path, context):
    """The surviving Poison graph remains playable on the next public Pass."""
    sm, sid, package, _, _ = hold_world(tmp_path, context, seed=5, poison_assets=True)
    with sm:
        _seed_pair(sm, sid, package, context, poison_first=False, poison_dc=17)
        paired = sm.read_combat_snapshot(sid, package, context=context)
        first = sm.submit_command(
            pass_command(sid, paired, "pair.hold.expire"), package, context=context
        )
        assert first.status == "committed", first
        surviving = sm.read_combat_snapshot(sid, package, context=context)
        assert [effect.id for effect in surviving.effect_states] == [
            "effect:cunning_strike:_poisoned"
        ]
        assert not surviving.combat_state.concentration_chain
        second = sm.submit_command(
            pass_command(sid, surviving, "poison.caster.pass"), package, context=context
        )
        assert second.status == "committed", second
        due = sm.read_combat_snapshot(sid, package, context=context)
        old_rng = sm.read_rng_context(sid, package, context=context)
        old_events = sm.read_events(sid, package, context=context)
        repeat_command = pass_command(sid, due, "poison.target.repeat")
        sm._conn.execute(
            "CREATE TEMP TRIGGER fail_poison_receipt BEFORE INSERT ON command_receipts "
            "WHEN NEW.command_id='poison.target.repeat' "
            "BEGIN SELECT RAISE(ABORT,'injected poison receipt failure'); END"
        )
        with pytest.raises(StateMachineError) as failure:
            sm.submit_command(repeat_command, package, context=context)
        assert failure.value.code == "storage_error"
        assert "injected poison receipt failure" in str(failure.value.__cause__)
        saved, saved_rng, event_seqs, saved_saves = committed_saves_before_start_failure(
            sm, sid, package, context, repeat_command, due, old_rng, old_events
        )
        (save,) = saved_saves
        assert save["ability"] == "con"
        assert bool(saved.effect_states) != save["succeeded"]
        assert _effect_counts(sm, sid) == (0, int(not save["succeeded"]))
        sm._conn.execute("DROP TRIGGER fail_poison_receipt")
        third = sm.submit_command(repeat_command, package, context=context)
        assert third.status == "committed", third
        assert third.world_version == saved.world_version + 1
        assert third.event_seqs[: len(event_seqs)] == event_seqs
        assert sm.read_rng_context(sid, package, context=context) == saved_rng
        assert sm.submit_command(repeat_command, package, context=context) == third
        saves = [
            event
            for event in _engine_events(sm, sid, package, context, third)
            if event["type"] == "save_rolled"
        ]
        assert saves == saved_saves
        after = sm.read_combat_snapshot(sid, package, context=context)
        assert bool(after.effect_states) != saves[0]["succeeded"]
        assert bool(after.combat_state.effect_lifecycles) != saves[0]["succeeded"]
        for index in range(2, 9):
            if not after.effect_states:
                break
            caster_pass = sm.submit_command(
                pass_command(sid, after, f"poison.caster.{index}"),
                package,
                context=context,
            )
            assert caster_pass.status == "committed", caster_pass
            due = sm.read_combat_snapshot(sid, package, context=context)
            repeat = sm.submit_command(
                pass_command(sid, due, f"poison.target.{index}"),
                package,
                context=context,
            )
            assert repeat.status == "committed", repeat
            saves = [
                event
                for event in _engine_events(sm, sid, package, context, repeat)
                if event["type"] == "save_rolled"
            ]
            assert len(saves) == 1 and saves[0]["ability"] == "con"
            after = sm.read_combat_snapshot(sid, package, context=context)
            if saves[0]["succeeded"]:
                assert not after.effect_states
                assert not after.combat_state.effect_lifecycles
                assert not after.combat_state.conditions_by_effect
                assert not next(
                    actor for actor in after.character_states if actor.entity_id == NPC
                ).conditions
                assert _effect_counts(sm, sid) == (0, 0)
                break
        else:
            pytest.fail("Poison did not end on a repeated Constitution save")

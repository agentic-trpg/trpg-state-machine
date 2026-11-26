"""Public Pass adoption of canonical Hold and independent Poison effects."""

import pytest
from dnd5e_engine import evaluation_effect_turn
from dnd5e_engine.activities.effects import bind_effect_lifecycle, passive_effect_to_active_effect
from dnd5e_engine.effect_lifecycle import OngoingEffectLifecycle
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


def _seed_pair(sm, sid, package, context, *, poison_first, poison_dc=17, later_poisons=()):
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
            identity = (poison.target_id, poison.id, poison.origin)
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
        resolve_save = evaluation_effect_turn.resolve_snapshot_save

        def observe_save(actor, payload, rng):
            """Observe the candidate actor without replacing the real save calculation."""
            seen_saves.append((payload.ability, {c.condition for c in actor.conditions}))
            return resolve_save(actor, payload, rng)

        if seed == 5 and poison_dc == 1 and not poison_first:
            monkeypatch.setattr(evaluation_effect_turn, "resolve_snapshot_save", observe_save)
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "committed", receipt
        events = _engine_events(sm, sid, package, context, receipt)
        saves = [event for event in events if event["type"] == "save_rolled"]
        assert [event["ability"] for event in saves] == (
            ["con", "wis"] if poison_first else ["wis", "con"]
        )
        if seen_saves:
            assert seen_saves == [
                ("wis", {"paralyzed", "poisoned"}),
                ("con", {"poisoned"}),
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
        assert after.world_version == before.world_version + 1
        final_rng = sm.read_rng_context(sid, package, context=context)
        assert final_rng != old_rng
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


def test_pair_pass_late_receipt_failure_rolls_back_and_retries(tmp_path, context):
    """A receipt write fault restores both owners, clock facts, RNG and evidence."""
    sm, sid, package, loader, db = hold_world(tmp_path, context, seed=5, poison_assets=True)
    with sm:
        _seed_pair(sm, sid, package, context, poison_first=False, poison_dc=1)
        before = sm.read_combat_snapshot(sid, package, context=context)
        old_rng = sm.read_rng_context(sid, package, context=context)
        old_events = sm.read_events(sid, package, context=context)
        old_store = stored_state(db)
        command = pass_command(sid, before, "pair.pass.rollback")
        sm._conn.execute(
            "CREATE TEMP TRIGGER fail_pair_receipt BEFORE INSERT ON command_receipts "
            "WHEN NEW.command_id='pair.pass.rollback' "
            "BEGIN SELECT RAISE(ABORT,'injected pair receipt failure'); END"
        )
        with pytest.raises(StateMachineError):
            sm.submit_command(command, package, context=context)
        assert sm.read_combat_snapshot(sid, package, context=context) == before
        assert sm.read_rng_context(sid, package, context=context) == old_rng
        assert sm.read_events(sid, package, context=context) == old_events
        assert stored_state(db) == old_store
        assert _effect_counts(sm, sid) == (1, 2)
        assert sm.get_command_receipt(sid, command.command_id, package, context=context) is None
        sm._conn.execute("DROP TRIGGER fail_pair_receipt")
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "committed", receipt
        after = sm.read_combat_snapshot(sid, package, context=context)
        assert not after.effect_states
        assert _effect_counts(sm, sid) == (0, 0)
        final_rng = sm.read_rng_context(sid, package, context=context)
    with StateMachine(db, dnd_loader=loader) as reopened:
        assert reopened.read_combat_snapshot(sid, package, context=context) == after
        assert reopened.read_rng_context(sid, package, context=context) == final_rng
        assert reopened.submit_command(command, package, context=context) == receipt


@pytest.mark.parametrize("tamper", ["order", "before_turn_end"])
def test_pair_pass_rejects_reordered_save_evidence(tmp_path, context, monkeypatch, tamper):
    """Forged order or phase cannot adopt the real lifecycle delta."""
    sm, sid, package, _, db = hold_world(tmp_path, context, seed=0, poison_assets=True)
    with sm:
        _seed_pair(sm, sid, package, context, poison_first=False)
        before = sm.read_combat_snapshot(sid, package, context=context)
        rng = sm.read_rng_context(sid, package, context=context)
        events = sm.read_events(sid, package, context=context)
        persisted = stored_state(db)
        command = pass_command(sid, before, "pair.pass.reordered")
        evaluate = sm._rules._evaluate_dnd

        async def reorder(request):
            """Keep real RE calculation but forge only the proposed save order."""
            result = await evaluate(request)
            assert result.status == "accepted"
            proposed = list(result.proposed_events)
            positions = [i for i, event in enumerate(proposed) if event.type == "save_rolled"]
            assert len(positions) == 2
            if tamper == "order":
                proposed[positions[0]], proposed[positions[1]] = (
                    proposed[positions[1]],
                    proposed[positions[0]],
                )
            else:
                first_save = proposed.pop(positions[0])
                end_phase = next(
                    i
                    for i, event in enumerate(proposed)
                    if event.type == "turn_phase" and event.phase == "turn_end"
                )
                proposed.insert(end_phase, first_save)
            return result.model_copy(update={"proposed_events": tuple(proposed)})

        monkeypatch.setattr(sm._rules, "_evaluate_dnd", reorder)
        with pytest.raises(StateMachineError) as error:
            sm.submit_command(command, package, context=context)
        assert error.value.code == "invalid_rule_result"
        assert sm.read_combat_snapshot(sid, package, context=context) == before
        assert sm.read_rng_context(sid, package, context=context) == rng
        assert sm.read_events(sid, package, context=context) == events
        assert stored_state(db) == persisted
        assert sm.get_command_receipt(sid, command.command_id, package, context=context) is None


def test_poison_peer_can_continue_after_hold_expires(tmp_path, context):
    """The surviving Poison graph remains playable on the next public Pass."""
    sm, sid, package, _, db = hold_world(tmp_path, context, seed=5, poison_assets=True)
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
        persisted = stored_state(db)
        repeat_command = pass_command(sid, due, "poison.target.repeat")
        sm._conn.execute(
            "CREATE TEMP TRIGGER fail_poison_receipt BEFORE INSERT ON command_receipts "
            "WHEN NEW.command_id='poison.target.repeat' "
            "BEGIN SELECT RAISE(ABORT,'injected poison receipt failure'); END"
        )
        with pytest.raises(StateMachineError):
            sm.submit_command(repeat_command, package, context=context)
        assert sm.read_combat_snapshot(sid, package, context=context) == due
        assert sm.read_rng_context(sid, package, context=context) == old_rng
        assert sm.read_events(sid, package, context=context) == old_events
        assert stored_state(db) == persisted
        assert _effect_counts(sm, sid) == (0, 1)
        sm._conn.execute("DROP TRIGGER fail_poison_receipt")
        third = sm.submit_command(repeat_command, package, context=context)
        assert third.status == "committed", third
        saves = [
            event
            for event in _engine_events(sm, sid, package, context, third)
            if event["type"] == "save_rolled"
        ]
        assert len(saves) == 1 and saves[0]["ability"] == "con"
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

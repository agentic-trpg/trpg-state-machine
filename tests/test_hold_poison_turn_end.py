"""Public Pass adoption of one target's canonical Hold and Poison effects."""

import pytest
from dnd5e_engine import evaluation_effect_turn
from dnd5e_engine.activities.effects import bind_effect_lifecycle, passive_effect_to_active_effect
from dnd5e_engine.effect_lifecycle import OngoingEffectLifecycle
from dnd5e_engine.evaluation_effects import effect_state
from dnd5e_engine.evaluation_state import LifecycleRecord
from dnd5e_srd_data import BundledAssetLoader
from item_support import NPC
from test_dnd_ledger_scope import stored_state
from test_hold_effect_atomicity import _effect_counts
from test_hold_effect_candidate import (
    hold_cast_command,
    hold_world,
    pass_after_hold_cast,
    pass_command,
)
from test_hold_multiple_targets import _engine_events

from trpg_state_machine import StateMachine, StateMachineError


def _seed_pair(sm, sid, package, context, *, poison_first, poison_dc=17):
    """Store Poison beside a publicly cast Hold with the requested owner ordinal."""
    cast = hold_cast_command(sm, sid, package, context)
    assert sm.submit_command(cast, package, context=context).status == "committed"
    before = pass_after_hold_cast(sm, sid, package, context)
    feature = BundledAssetLoader().get_feature("cunning-strike")
    binding = feature.attack_riders["n64fvJMT9fPUy7DH"].effects[0]
    definition = next(p for p in feature.passive_effects if p.id == binding.effect_id)
    active = bind_effect_lifecycle(
        passive_effect_to_active_effect(definition, target_id=NPC, caster_id=cast.actor_id),
        binding.lifecycle,
        source_id=cast.actor_id,
        source_kind="feature",
        source_slug="cunning-strike",
        activity_id="n64fvJMT9fPUy7DH",
        save_ability="con",
        save_dc=poison_dc,
        is_magical=False,
    )
    poison = effect_state(active)
    identity = (poison.target_id, poison.id, poison.origin)
    clock = OngoingEffectLifecycle.from_application(
        identity,
        poison.lifecycle,
        before.combat_state.turn_serial,
        before.combat_state.round_number,
    )
    with sm._transaction(write=True):
        if poison_first:
            sm._conn.execute("UPDATE ongoing_effects SET ordinal=2 WHERE session_id=?", (sid,))
        sm._characters.effects.add_effect(
            sid,
            poison.model_dump(mode="json"),
            ordinal=0 if poison_first else 1,
            conditions=["poisoned"],
            lifecycle=LifecycleRecord(identity=identity, state=clock).model_dump(mode="json")[
                "state"
            ],
        )
    paired = sm.read_combat_snapshot(sid, package, context=context)
    assert [effect.id for effect in paired.effect_states] == (
        [poison.id, "effect:paralyzed"] if poison_first else ["effect:paralyzed", poison.id]
    )
    return cast, paired, poison


@pytest.mark.parametrize(
    ("seed", "poison_dc", "poison_first"),
    [(0, 17, False), (0, 17, True), (0, 1, False), (1, 1, True), (1, 1, False)],
)
def test_public_pass_resolves_both_effects_in_owner_order(
    tmp_path, context, monkeypatch, seed, poison_dc, poison_first
):
    """Both ordinals, retained peers and two expiries follow real save results."""
    sm, sid, package, loader, db = hold_world(tmp_path, context, seed=seed, poison_assets=True)
    with sm:
        cast, before, poison = _seed_pair(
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

        if seed == 1 and poison_dc == 1 and not poison_first:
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
            identity[1]
            for identity in after.combat_state.concentration_chain.get(cast.actor_id, [])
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


def test_pair_pass_late_receipt_failure_rolls_back_and_retries(tmp_path, context):
    """A receipt write fault restores both owners, clock facts, RNG and evidence."""
    sm, sid, package, loader, db = hold_world(tmp_path, context, seed=1, poison_assets=True)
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


def test_pair_pass_rejects_reordered_save_evidence(tmp_path, context, monkeypatch):
    """A forged second save cannot adopt the real ordered lifecycle delta."""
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
            proposed[positions[0]], proposed[positions[1]] = (
                proposed[positions[1]],
                proposed[positions[0]],
            )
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

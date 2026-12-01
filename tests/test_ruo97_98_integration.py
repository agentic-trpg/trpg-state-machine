"""Exercise real initiative, withdrawal and encounter closure."""

from dataclasses import replace

import pytest
from dnd5e_engine.activities.effects import passive_effect_to_active_effect
from dnd5e_engine.evaluation_effects import effect_state
from dnd5e_engine.evaluation_ruleset import get_default_ruleset
from dnd5e_engine.types.conditions import ActiveCondition
from dnd_support import NPC, create
from test_combat_closure import close_command
from test_combat_start import opening_data, start_command
from test_combat_turn_start_effect import ALCHEMISTS_FIRE, actor, receipt_events, turn_assets
from test_combat_withdrawal import OTHER, leave, withdrawal_package
from test_hold_effect_candidate import pass_command
from test_timed_spell_cast import cast_command
from test_timed_spell_cast import timed_spell_world as timed_spell_world

from trpg_state_machine import StateMachine
from trpg_state_machine.package import _validate


@pytest.mark.parametrize(
    ("distance", "hp", "ends"),
    [(15, 1, True), (15, 12, False), (20, 1, False)],
    ids=["last-enemy-dies", "last-enemy-lives", "withdrawal-distance-denied"],
)
def test_distance_withdrawal_precedes_the_remaining_enemys_start(
    tmp_path, package_data, context, monkeypatch, distance, hp, ends
):
    """Use the adopted roster before advancing, with survival and denial controls."""
    monkeypatch.setattr("test_combat_withdrawal.modern_loader", turn_assets)
    package, assets = withdrawal_package(package_data, third=True, npc_at_passage=True)
    host = replace(context, can_start_combat=True)
    with StateMachine(tmp_path / "withdrawal-and-burning.sqlite", dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        pc = sm.read_session(sid, package, context=host).pc_actor_id
        opening = start_command(
            sm,
            sid,
            package,
            host,
            participant_ids=(pc, NPC, OTHER),
            fixture_order=(NPC, OTHER, pc),
            opening_cell=None,
            withdrawal_distance_ft=distance,
            opponent_profiles=(),
        )
        assert sm.submit_command(opening, package, context=host).status == "committed"
        passive = assets.get_item(ALCHEMISTS_FIRE).passive_effects[0]
        active = passive_effect_to_active_effect(passive, target_id=OTHER, caster_id=pc)
        burning = effect_state(active.model_copy(update={"origin": f"item:{ALCHEMISTS_FIRE}:{pc}"}))
        with sm._transaction(write=True):
            sm._characters.set_hp(sid, OTHER, hp)
            sm._characters.effects.add_effect(sid, burning.model_dump(mode="json"))

        before = sm.read_combat_snapshot(sid, package, context=host)
        assert before.combat_state.initiative_ids == (NPC, OTHER, pc)
        tick = sm.world_time.read(sid, package, context=host).game_tick
        rng = sm.read_rng_context(sid, package, context=host)
        departure = leave(sm, sid, package, host, "retreat", "0,0", actor=NPC)
        receipt = sm.submit_command(departure, package, context=host)
        after = sm.read_combat_snapshot(sid, package, context=host)
        if distance == 20:
            assert (receipt.status, receipt.error_code) == (
                "rejected",
                "combat.withdrawal_distance",
            )
            assert after == before
            assert sm.read_rng_context(sid, package, context=host) == rng
            assert sm.world_time.read(sid, package, context=host).game_tick == tick
            return

        combat = after.combat_state
        assert combat.encounter_ids == {OTHER} and NPC not in combat.initiative_ids
        assert combat.ended is ends
        events = receipt_events(sm, sid, package, host, receipt)
        phases = [
            (event["phase"], event["actor_id"]) for event in events if event["type"] == "turn_phase"
        ]
        assert phases == [("turn_end", NPC), ("turn_start", OTHER)] + (
            [("turn_end", OTHER)] if ends else []
        )
        (damage,) = [event for event in events if event["type"] == "damage_applied"]
        assert damage["target_id"] == OTHER
        assert actor(after, OTHER).hp_current == max(0, hp - damage["amount"])
        expected_rng = rng.state.restore()
        assert damage["amount"] == expected_rng.randint(1, 4)
        after_rng = sm.read_rng_context(sid, package, context=host)
        assert after_rng.state.restore().getstate() == expected_rng.getstate()
        assert combat.dead_ids == ({OTHER} if ends else set())
        assert [record.target_id for record in combat.deaths_recorded] == ([OTHER] if ends else [])
        assert sum(event["type"] == "round_ended" for event in events) == int(ends)
        assert [event["reason"] for event in events if event["type"] == "combat_ended"] == (
            ["victory"] if ends else []
        )
        expected_tick = tick + (6 if ends else 0)
        assert sm.world_time.read(sid, package, context=host).game_tick == expected_tick
        assert sm.submit_command(departure, package, context=host) == receipt
        assert sm.world_time.read(sid, package, context=host).game_tick == expected_tick
        assert sm.read_rng_context(sid, package, context=host) == after_rng


def test_public_turn_admits_a_bound_condition_without_turn_hooks(tmp_path, package_data, context):
    """An ordinary poisoned participant can start and finish a real Turn."""
    assets = get_default_ruleset()
    package = _validate(opening_data(package_data, assets))
    host = replace(context, can_start_combat=True)
    with StateMachine(tmp_path / "bound-condition-opening.sqlite", dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        pc = sm.read_session(sid, package, context=host).pc_actor_id
        with sm._transaction(write=True):
            sm._characters.add_condition(
                sid,
                pc,
                ActiveCondition(condition="poisoned", source_entity_id=NPC, scope="session"),
            )
        opening = start_command(
            sm, sid, package, host, fixture_order=(pc, NPC), opponent_profiles=()
        )
        assert sm.submit_command(opening, package, context=host).status == "committed"
        status = sm.read_combat_turn_status(sid, package, context=host)
        assert (status.actor_id, status.phase) == (pc, "action")
        started = sm.read_combat_snapshot(sid, package, context=host)

        handoff = pass_command(sid, started, "poisoned-actor-pass")
        receipt = sm.submit_command(handoff, package, context=host)
        assert receipt.status == "committed", receipt
        after = sm.read_combat_snapshot(sid, package, context=host)
        assert actor(after, pc).conditions == actor(started, pc).conditions
        assert {condition.condition for condition in actor(after, pc).conditions} == {"poisoned"}
        status = sm.read_combat_turn_status(sid, package, context=host)
        assert (status.actor_id, status.phase) == (NPC, "action")


def test_public_closure_preserves_an_active_world_timed_effect(timed_spell_world):
    """A registered close leaves the already-cast effect with the world clock."""
    condition = "test.objective-completed"
    sm, sid, package, context = timed_spell_world(combat_end_conditions={condition: lambda _: True})
    host = replace(context, can_start_combat=True)
    with sm:
        cast = cast_command((sm, sid, package, host))
        assert sm.submit_command(cast, package, context=host).status == "committed"
        (effect,) = sm.read_noncombat_snapshot(sid, package, context=host).effect_states
        assert effect.id == "effect:longstrider"
        opening = start_command(
            sm,
            sid,
            package,
            host,
            fixture_order=(cast.actor_id, NPC),
            opponent_profiles=(),
            end_condition_id=condition,
        )
        opened = sm.submit_command(opening, package, context=host)
        assert opened.status == "committed", opened
        before = sm.read_combat_snapshot(sid, package, context=host)
        assert before.effect_states == (effect,)
        assert not before.duration_clocks
        tick = sm.read_time_sync(sid, package, context=host).committed_tick
        rng = sm.read_rng_context(sid, package, context=host)

        close = close_command(sm, sid, package, host)
        receipt = sm.submit_command(close, package, context=host)

        assert receipt.status == "committed", receipt
        assert sm.read_session(sid, package, context=host).phase == "exploration"
        assert sm.read_noncombat_snapshot(sid, package, context=host).effect_states == (effect,)
        assert sm.read_time_sync(sid, package, context=host).committed_tick == tick + 6
        assert sm.read_rng_context(sid, package, context=host) == rng
        events = receipt_events(sm, sid, package, host, receipt)
        assert [event["type"] for event in events] == [
            "turn_phase",
            "turn_ended",
            "round_ended",
            "combat_ended",
        ]
        assert events[-1]["condition_id"] == condition
        assert sm.submit_command(close, package, context=host) == receipt
        assert sm.read_time_sync(sid, package, context=host).committed_tick == tick + 6

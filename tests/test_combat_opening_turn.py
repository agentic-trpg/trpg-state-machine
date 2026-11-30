"""Exercise verified actual TurnStart through the public encounter-open command."""

from dataclasses import replace
from random import Random

import pytest
from dnd5e_engine.activities.effects import passive_effect_to_active_effect
from dnd5e_engine.evaluation_contracts import CombatIntentPayload
from dnd5e_engine.evaluation_effects import effect_state
from dnd5e_engine.evaluation_rng import RNGState, RNGTransition
from dnd5e_engine.evaluation_ruleset import RulesetOverlay
from dnd5e_engine.types.conditions import ActiveCondition
from dnd5e_srd_data import BundledAssetLoader
from dnd_support import NPC, create
from test_combat_converted_effect_clock import _clock_overlay
from test_combat_start import start_command
from test_combat_turn_start_effect import (
    ALCHEMISTS_FIRE,
    actor,
    receipt_events,
    seed_burning,
    turn_assets,
    turn_package,
)
from test_session_time_coordination import submit
from test_timed_spell_cast import OTHER_ENEMY, cast_command
from test_timed_spell_cast import timed_spell_world as timed_spell_world

from trpg_state_machine import (
    AdvanceSessionTime,
    CombatOpponent,
    StateMachine,
    StateMachineError,
    TypedCommand,
    combat_handler,
)


def seed_entry_life(sm, sid, pc, *, hp, failures=0, seed=5):
    """Set exact development-fixture entry life and random stream through the owners."""
    with sm._transaction(write=True):
        sm._characters.set_hp(sid, pc, hp)
        if hp == 0:
            sm._characters.add_condition(
                sid,
                pc,
                ActiveCondition(
                    condition="unconscious", source_entity_id="implied:event", scope="combat"
                ),
            )
            if failures:
                sm._characters.update_rule_metadata(
                    sid,
                    pc,
                    "death_saves",
                    {"successes": 0, "failures": failures, "is_stable": False},
                )
        rng = sm._session_runtime.rng_context({"session_id": sid})
        sm._session_runtime.advance_rule_rng(sid, RNGTransition.between(rng, Random(seed)), rng)


@pytest.mark.parametrize("entry_hp", [1, 0])
def test_actual_opening_burning_and_its_ordered_handoff(
    tmp_path, package_data, context, monkeypatch, entry_hp
):
    assets = turn_assets()
    package = turn_package(package_data, assets)
    host = replace(context, can_start_combat=True)
    path = tmp_path / "opening.db"
    with StateMachine(path, dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        pc = sm.read_session(sid, package, context=host).pc_actor_id
        seed_entry_life(sm, sid, pc, hp=entry_hp)
        burning = seed_burning(sm, sid, pc, assets)
        before = sm.read_noncombat_snapshot(sid, package, context=host)
        rng_before = sm.read_rng_context(sid, package, context=host)
        command = start_command(sm, sid, package, host, initiative_order=(pc, NPC))
        original = combat_handler.evaluate_opening_turn
        evaluations = []

        def observe_scope(*args, **kwargs):
            assert not sm._conn.in_transaction
            evaluations.append(kwargs["rng_context"])
            return original(*args, **kwargs)

        monkeypatch.setattr(combat_handler, "evaluate_opening_turn", observe_scope)
        sm._conn.execute(
            "CREATE TEMP TRIGGER fail_opening_receipt BEFORE INSERT ON command_receipts "
            "BEGIN SELECT RAISE(ABORT,'late opening failure'); END"
        )
        with pytest.raises(StateMachineError) as fault:
            sm.submit_command(command, package, context=host)
        assert fault.value.code == "storage_error"
        assert sm.read_noncombat_snapshot(sid, package, context=host) == before
        assert sm.read_rng_context(sid, package, context=host) == rng_before
        assert sm.get_command_receipt(sid, command.command_id, package, context=host) is None
        assert sm.read_combat_region(sid, package, context=host) is None
        sm._conn.execute("DROP TRIGGER fail_opening_receipt")

        receipt = sm.submit_command(command, package, context=host)
        events = receipt_events(sm, sid, package, host, receipt)
        assert [event["type"] for event in events[:4]] == [
            "round_started",
            "turn_phase",
            "turn_started",
            "turn_phase",
        ]
        assert (events[1]["phase"], events[2]["actor_id"], events[3]["phase"]) == (
            "round_start",
            pc,
            "turn_start",
        )
        assert [
            event["type"]
            for event in events
            if event["type"] in {"death_save_rolled", "damage_applied"}
        ] == (["death_save_rolled", "damage_applied"] if entry_hp == 0 else ["damage_applied"])
        assert [event["actor_id"] for event in events if event["type"] == "turn_ended"] == [pc]
        assert [event["actor_id"] for event in events if event["type"] == "turn_started"] == [
            pc,
            NPC,
        ]
        assert not any(event["type"] in {"round_ended", "intent_submitted"} for event in events)
        assert sm.read_time_sync(sid, package, context=host).committed_tick == 0
        combat = sm.read_combat_snapshot(sid, package, context=host)
        state = combat.combat_state
        assert (state.turn_serial, state.current_turn_index, state.last_ended_turn) == (
            2,
            1,
            (1, pc),
        )
        assert combat.effect_states == (burning,)
        assert actor(combat, pc).is_alive and actor(combat, pc).hp_current == 0
        expected = rng_before.state.restore()
        if entry_hp == 0:
            assert sm.get_command_rolls(sid, command.command_id, package, context=host)["rolls"][0][
                "natural"
            ] == expected.randint(1, 20)
        damage = next(event for event in events if event["type"] == "damage_applied")
        assert damage["amount"] == expected.randint(1, 4)
        rng = sm.read_rng_context(sid, package, context=host)
        assert rng.version == rng_before.version + 1
        assert rng.state == RNGState.capture(expected)
        assert sm.submit_command(command, package, context=host) == receipt
        assert evaluations == [rng_before, rng_before]

    with StateMachine(path, dnd_loader=assets) as reopened:
        assert reopened.submit_command(command, package, context=host) == receipt
        assert reopened.read_rng_context(sid, package, context=host) == rng
        assert evaluations == [rng_before, rng_before]


def test_terminal_first_death_save_closes_only_the_started_round(
    tmp_path, package_data, context, monkeypatch
):
    assets = turn_assets()
    package = turn_package(package_data, assets)
    host = replace(context, can_start_combat=True)
    with StateMachine(tmp_path / "opening-terminal.db", dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        pc = sm.read_session(sid, package, context=host).pc_actor_id
        seed_entry_life(sm, sid, pc, hp=0, failures=2, seed=2)
        command = start_command(sm, sid, package, host, initiative_order=(pc, NPC))
        before = sm.read_noncombat_snapshot(sid, package, context=host)
        rng = sm.read_rng_context(sid, package, context=host)
        real_opening = combat_handler.evaluate_opening_turn

        def wrong_death_attribution(*args, **kwargs):
            proposal = real_opening(*args, **kwargs)
            candidate = proposal.candidate_state
            state = candidate.combat_state
            (death,) = state.deaths_recorded
            forged = state.model_copy(
                update={"deaths_recorded": [death.model_copy(update={"killer_id": NPC})]}
            )
            return replace(
                proposal, candidate_state=candidate.model_copy(update={"combat_state": forged})
            )

        with monkeypatch.context() as patch:
            patch.setattr(combat_handler, "evaluate_opening_turn", wrong_death_attribution)
            with pytest.raises(StateMachineError, match="Opening candidate differs") as fault:
                sm.submit_command(command, package, context=host)
            assert fault.value.code == "invalid_rule_result"
        assert sm.read_noncombat_snapshot(sid, package, context=host) == before
        assert sm.read_rng_context(sid, package, context=host) == rng
        assert sm.get_command_receipt(sid, command.command_id, package, context=host) is None

        receipt = sm.submit_command(command, package, context=host)
        events = receipt_events(sm, sid, package, host, receipt)
        assert [event["actor_id"] for event in events if event["type"] == "turn_started"] == [pc]
        assert [event["round_number"] for event in events if event["type"] == "round_ended"] == [1]
        assert events[-1]["type"] == "combat_ended"
        assert events[-1]["reason"] == "defeat_tpk"
        assert sm.read_time_sync(sid, package, context=host).committed_tick == 6
        state = sm.read_combat_snapshot(sid, package, context=host).combat_state
        assert state.ended and state.dead_ids == {pc} and state.round_number == 1
        (death,) = state.deaths_recorded
        assert (death.target_id, death.target_kind, death.reason, death.killer_id) == (
            pc,
            "character",
            "death_saves",
            None,
        )
        assert sm.submit_command(command, package, context=host) == receipt


def _seed_burning_sources(sm, sid, assets, sources):
    """Admit separately identified applications in authoritative list order."""
    definition = assets.get_item(ALCHEMISTS_FIRE).passive_effects[0]
    applications = []
    with sm._transaction(write=True):
        for ordinal, (source, target) in enumerate(sources):
            active = passive_effect_to_active_effect(definition, target_id=target, caster_id=source)
            application = effect_state(active).model_copy(
                update={
                    "origin": f"item:{ALCHEMISTS_FIRE}:{source}",
                    "effect_instance_id": f"opening-fire-{ordinal}",
                }
            )
            sm._characters.effects.add_effect(sid, application.model_dump(mode="json"))
            applications.append(application)
    return applications


@pytest.mark.parametrize("entry", ["opening", "pass"])
@pytest.mark.parametrize("repeat_target", [False, True], ids=["distinct-targets", "shared-target"])
def test_multi_burning_follows_actual_entries(
    tmp_path, package_data, context, monkeypatch, entry, repeat_target
):
    """Multiple targets burn on their own entries and repeated ignition never doubles the tick."""
    assets = turn_assets()
    package = turn_package(package_data, assets)
    host = replace(context, can_start_combat=True)
    with StateMachine(tmp_path / "opening-multiple-fires.db", dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        pc = sm.read_session(sid, package, context=host).pc_actor_id
        seed_entry_life(sm, sid, pc, hp=1)
        if entry == "pass":
            initial = start_command(sm, sid, package, host, initiative_order=(NPC, pc))
            assert sm.submit_command(initial, package, context=host).status == "committed"

        sources = [(pc, pc)] if repeat_target else []
        sources.extend(((NPC, pc), (pc, NPC)))
        applications = _seed_burning_sources(sm, sid, assets, sources)

        read_snapshot = sm.read_combat_snapshot if entry == "pass" else sm.read_noncombat_snapshot
        before = read_snapshot(sid, package, context=host)
        npc_hp = actor(before, NPC).hp_current
        rng_before = sm.read_rng_context(sid, package, context=host)
        before_events = sm.read_events(sid, package, context=host)
        if entry == "pass":
            command = TypedCommand(
                sid,
                "advance-two-burning-turns",
                NPC,
                "combat.intent",
                CombatIntentPayload(intent_type="pass"),
                before.world_version,
            )
        else:
            command = start_command(sm, sid, package, host, initiative_order=(pc, NPC))

        if repeat_target:

            def substitute_older_source(events):
                return tuple(
                    event.model_copy(
                        update={"source_actor_id": pc, "damage_instance_id": f"damage:1:{pc}:{pc}"}
                    )
                    if event.type == "damage_applied" and event.target_id == pc
                    else event
                    for event in events
                )

            with monkeypatch.context() as tamper:
                if entry == "opening":
                    evaluate_opening = combat_handler.evaluate_opening_turn

                    def forged_opening(*args, **kwargs):
                        proposal = evaluate_opening(*args, **kwargs)
                        evaluation = proposal.evaluation
                        return replace(
                            proposal,
                            evaluation={
                                **evaluation,
                                "proposed_events": substitute_older_source(
                                    evaluation["proposed_events"]
                                ),
                            },
                        )

                    tamper.setattr(combat_handler, "evaluate_opening_turn", forged_opening)
                else:
                    evaluate_pass = sm._rules._evaluate_dnd

                    async def forged_pass(request):
                        proposal = await evaluate_pass(request)
                        return proposal.model_copy(
                            update={
                                "proposed_events": substitute_older_source(proposal.proposed_events)
                            }
                        )

                    tamper.setattr(sm._rules, "_evaluate_dnd", forged_pass)
                with pytest.raises(StateMachineError) as incorrect_source:
                    sm.submit_command(command, package, context=host)
                assert incorrect_source.value.code == "invalid_rule_result"
            assert read_snapshot(sid, package, context=host) == before
            assert sm.read_rng_context(sid, package, context=host) == rng_before

        sm._conn.execute(
            "CREATE TEMP TRIGGER fail_multiple_fires BEFORE INSERT ON command_receipts "
            "BEGIN SELECT RAISE(ABORT,'late multiple-fires failure'); END"
        )
        with pytest.raises(StateMachineError) as failure:
            sm.submit_command(command, package, context=host)
        assert failure.value.code == "storage_error", failure.value
        assert read_snapshot(sid, package, context=host) == before
        assert sm.read_rng_context(sid, package, context=host) == rng_before
        assert sm.read_events(sid, package, context=host) == before_events
        assert sm.get_command_receipt(sid, command.command_id, package, context=host) is None
        sm._conn.execute("DROP TRIGGER fail_multiple_fires")

        receipt = sm.submit_command(command, package, context=host)
        events = receipt_events(sm, sid, package, host, receipt)
        assert [event["actor_id"] for event in events if event["type"] == "turn_started"] == [
            pc,
            NPC,
        ]
        assert not any(event["type"] == "death_save_rolled" for event in events)
        expected = rng_before.state.restore()
        pc_damage, npc_damage = expected.randint(1, 4), expected.randint(1, 4)
        assert [
            (
                event["target_id"],
                event["source_actor_id"],
                event["amount"],
                event["damage_instance_id"],
            )
            for event in events
            if event["type"] == "damage_applied"
        ] == [
            (pc, NPC, pc_damage, f"damage:1:{NPC}:{pc}"),
            (NPC, pc, npc_damage, f"damage:2:{pc}:{NPC}"),
        ]
        after = sm.read_combat_snapshot(sid, package, context=host)
        assert actor(after, pc).hp_current == 0 and actor(after, pc).is_alive
        assert actor(after, NPC).hp_current == npc_hp - npc_damage
        assert tuple(after.effect_states) == tuple(before.effect_states)
        assert {effect.effect_instance_id for effect in after.effect_states} == {
            effect.effect_instance_id for effect in applications
        }
        assert sm.read_time_sync(sid, package, context=host).committed_tick == (
            6 if entry == "pass" else 0
        )
        rng_after = sm.read_rng_context(sid, package, context=host)
        assert rng_after.version == rng_before.version + 1
        assert rng_after.state == RNGState.capture(expected)
        assert sm.submit_command(command, package, context=host) == receipt
        assert sm.read_rng_context(sid, package, context=host) == rng_after


def test_pass_skips_burning_when_no_affected_actor_enters(tmp_path, package_data, context):
    """Already-active and later actors retain Burning without drawing damage RNG."""
    assets = turn_assets()
    package = turn_package(package_data, assets)
    host = replace(context, can_start_combat=True)
    with StateMachine(tmp_path / "no-eligible-burning.db", dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        pc = sm.read_session(sid, package, context=host).pc_actor_id
        opening = start_command(
            sm,
            sid,
            package,
            host,
            participant_ids=(pc, NPC, OTHER_ENEMY),
            initiative_order=(NPC, OTHER_ENEMY, pc),
            opponent_profiles=(
                CombatOpponent(NPC, "bandit"),
                CombatOpponent(OTHER_ENEMY, "bandit"),
            ),
        )
        assert sm.submit_command(opening, package, context=host).status == "committed"
        _seed_burning_sources(sm, sid, assets, ((NPC, pc), (pc, NPC)))
        before = sm.read_combat_snapshot(sid, package, context=host)
        rng = sm.read_rng_context(sid, package, context=host)
        command = TypedCommand(
            sid,
            "pass-to-unaffected-actor",
            NPC,
            "combat.intent",
            CombatIntentPayload(intent_type="pass"),
            before.world_version,
        )
        receipt = sm.submit_command(command, package, context=host)
        events = receipt_events(sm, sid, package, host, receipt)
        assert [event["actor_id"] for event in events if event["type"] == "turn_started"] == [
            OTHER_ENEMY
        ]
        assert not any(event["type"] == "damage_applied" for event in events)
        after = sm.read_combat_snapshot(sid, package, context=host)
        assert after.effect_states == before.effect_states
        assert [actor(after, entity).hp_current for entity in (pc, NPC, OTHER_ENEMY)] == [
            actor(before, entity).hp_current for entity in (pc, NPC, OTHER_ENEMY)
        ]
        assert sm.read_rng_context(sid, package, context=host) == rng
        assert sm.submit_command(command, package, context=host) == receipt


def test_pass_keeps_converted_expiry_order_with_more_than_one_burning_target(timed_spell_world):
    """An earlier independent expiry precedes the first fire without consuming the second."""
    overlay = _clock_overlay().model_dump()
    overlay["spell_turn_clocks"]["longstrider"]["phase"] = "turn_start"
    item = BundledAssetLoader().get_item(ALCHEMISTS_FIRE)
    sm, sid, package, context = timed_spell_world(
        additional_items=(item,), ruleset_overlay=RulesetOverlay.model_validate(overlay)
    )
    host = replace(context, can_start_combat=True)
    with sm:
        session = (sm, sid, package, host)
        cast = cast_command(session, command_id="expiring-longstrider")
        assert sm.submit_command(cast, package, context=host).status == "committed"
        advance = submit(session, AdvanceSessionTime(59), "one-second-left")
        assert advance.status == "committed"
        pc = sm.read_session(sid, package, context=host).pc_actor_id
        seed_entry_life(sm, sid, pc, hp=1)
        opening = start_command(
            sm, sid, package, host, initiative_order=(NPC, pc), opponent_profiles=()
        )
        assert sm.submit_command(opening, package, context=host).status == "committed"
        _seed_burning_sources(sm, sid, sm._rules.loader, ((NPC, pc), (pc, NPC)))
        before = sm.read_combat_snapshot(sid, package, context=host)
        (clock,) = before.duration_clocks
        assert clock.remaining_rounds == 1 and clock.last_consumed_turn_serial is None
        command = TypedCommand(
            sid,
            "pass-across-two-burns",
            NPC,
            "combat.intent",
            CombatIntentPayload(intent_type="pass"),
            before.world_version,
        )
        receipt = sm.submit_command(command, package, context=host)
        events = receipt_events(sm, sid, package, host, receipt)
        assert [
            (event["type"], event["target_id"])
            for event in events
            if event["type"] in {"effect_expired", "damage_applied"}
        ] == [("effect_expired", pc), ("damage_applied", pc), ("damage_applied", NPC)]
        after = sm.read_combat_snapshot(sid, package, context=host)
        assert not after.duration_clocks
        assert after.effect_states == tuple(
            e for e in before.effect_states if e.id != "effect:longstrider"
        )
        assert actor(after, pc).hp_current == 0
        amount = next(
            e["amount"] for e in events if e["type"] == "damage_applied" and e["target_id"] == NPC
        )
        assert actor(after, NPC).hp_current == actor(before, NPC).hp_current - amount
        assert sm.submit_command(command, package, context=host) == receipt


@pytest.mark.parametrize(
    ("clock_phase", "cast_count", "expiry_order"),
    [
        (None, 1, None),
        ("turn_end", 1, None),
        ("turn_start", 2, None),
        ("turn_start", 1, "burning-first"),
        ("turn_start", 1, "expiry-first"),
    ],
    ids=[
        "world-time",
        "turn-end",
        "two-live-sources-at-turn-start",
        "burning-before-expiry",
        "expiry-before-burning",
    ],
)
def test_opening_composes_burning_and_speed_effects(
    timed_spell_world, clock_phase, cast_count, expiry_order
):
    """A real opening adopts fire damage and each compatible speed instance."""
    overlay = None
    if clock_phase:
        data = _clock_overlay().model_dump()
        data["spell_turn_clocks"]["longstrider"]["phase"] = clock_phase
        overlay = RulesetOverlay.model_validate(data)
    item = BundledAssetLoader().get_item(ALCHEMISTS_FIRE)
    sm, sid, package, context = timed_spell_world(additional_items=(item,), ruleset_overlay=overlay)
    host = replace(context, can_start_combat=True)
    with sm:
        session = (sm, sid, package, host)
        pc = sm.read_session(sid, package, context=host).pc_actor_id
        if clock_phase == "turn_end":
            initial = sm.read_noncombat_snapshot(sid, package, context=host)
            seed_entry_life(sm, sid, pc, hp=actor(initial, pc).hp_current, seed=2)
        if expiry_order == "burning-first":
            burning = seed_burning(sm, sid, pc, sm._rules.loader)
        for index in range(cast_count):
            cast = cast_command(session, command_id=f"speed.{index}")
            assert sm.submit_command(cast, package, context=host).status == "committed"
        if expiry_order != "burning-first":
            burning = seed_burning(sm, sid, pc, sm._rules.loader)
        tick = 59 if expiry_order else 0
        if tick:
            assert submit(session, AdvanceSessionTime(tick), "before-opening").status == "committed"
        before = sm.read_noncombat_snapshot(sid, package, context=host)
        rng = sm.read_rng_context(sid, package, context=host)
        expected_rng = rng.state.restore()
        damage = expected_rng.randint(1, 4)
        opening = start_command(
            sm, sid, package, host, initiative_order=(pc, NPC), opponent_profiles=()
        )
        receipt = sm.submit_command(opening, package, context=host)
        events = receipt_events(sm, sid, package, host, receipt)
        (burn,) = [event for event in events if event["type"] == "damage_applied"]
        assert (burn["target_id"], burn["amount"]) == (pc, damage)
        combat = sm.read_combat_snapshot(sid, package, context=host)
        holder = actor(combat, pc)
        assert holder.hp_current == actor(before, pc).hp_current - damage
        assert holder.movement_remaining == holder.base_speed + (0 if expiry_order else 10)
        assert combat.effect_states == ((burning,) if expiry_order else before.effect_states)
        assert len(before.effect_states) == cast_count + 1
        expected_clocks = cast_count if clock_phase and not expiry_order else 0
        assert len(combat.duration_clocks) == expected_clocks
        expiries = [event for event in events if event["type"] == "effect_expired"]
        if expiry_order:
            (expiry,) = expiries
            assert expiry["effect_id"] == "effect:longstrider"
            assert (events.index(burn) < events.index(expiry)) == (expiry_order == "burning-first")
        else:
            assert not expiries
        for clock in combat.duration_clocks:
            assert clock.remaining_rounds == (9 if clock_phase == "turn_start" else 10)
            assert clock.last_consumed_turn_serial == (1 if clock_phase == "turn_start" else None)
        after_rng = sm.read_rng_context(sid, package, context=host)
        assert after_rng.version == rng.version + 1
        assert after_rng.state == RNGState.capture(expected_rng)
        assert sm.read_time_sync(sid, package, context=host).committed_tick == tick
        assert sm.submit_command(opening, package, context=host) == receipt
        assert sm.read_combat_snapshot(sid, package, context=host) == combat
        assert sm.read_rng_context(sid, package, context=host) == after_rng
        if clock_phase == "turn_end":
            out = TypedCommand(
                sid,
                "pass-to-enemy",
                pc,
                "combat.intent",
                CombatIntentPayload(intent_type="pass"),
                combat.world_version,
            )
            out_receipt = sm.submit_command(out, package, context=host)
            out_events = receipt_events(sm, sid, package, host, out_receipt)
            assert not any(event["type"] == "damage_applied" for event in out_events)
            enemy_turn = sm.read_combat_snapshot(sid, package, context=host)
            (clock,) = enemy_turn.duration_clocks
            assert (clock.remaining_rounds, clock.last_consumed_turn_serial) == (9, 1)
            incoming = TypedCommand(
                sid,
                "pass-back",
                NPC,
                "combat.intent",
                CombatIntentPayload(intent_type="pass"),
                enemy_turn.world_version,
            )
            in_receipt = sm.submit_command(incoming, package, context=host)
            in_events = receipt_events(sm, sid, package, host, in_receipt)
            (second_burn,) = [event for event in in_events if event["type"] == "damage_applied"]
            assert (second_burn["target_id"], second_burn["amount"]) == (
                pc,
                expected_rng.randint(1, 4),
            )
            after = sm.read_combat_snapshot(sid, package, context=host)
            assert after.duration_clocks == (clock,)
            assert after.effect_states == combat.effect_states
            assert actor(after, pc).movement_remaining == holder.base_speed + 10


@pytest.mark.parametrize(("tick", "remaining"), [(53, 1), (59, 0)])
def test_opening_consumes_only_the_bound_actual_start(timed_spell_world, tick, remaining):
    data = _clock_overlay().model_dump()
    data["spell_turn_clocks"]["longstrider"]["phase"] = "turn_start"
    sm, sid, package, context = timed_spell_world(
        ruleset_overlay=RulesetOverlay.model_validate(data)
    )
    host = replace(context, can_start_combat=True)
    with sm:
        session = (sm, sid, package, host)
        cast = cast_command(session)
        assert sm.submit_command(cast, package, context=host).status == "committed"
        assert submit(session, AdvanceSessionTime(tick), "before-opening").status == "committed"
        initial = sm.read_noncombat_snapshot(sid, package, context=host)
        (effect,) = initial.effect_states
        command = start_command(
            sm, sid, package, host, initiative_order=(cast.actor_id, NPC), opponent_profiles=()
        )
        receipt = sm.submit_command(command, package, context=host)
        events = receipt_events(sm, sid, package, host, receipt)
        combat = sm.read_combat_snapshot(sid, package, context=host)
        assert combat.combat_state.turn_serial == 1
        assert sm.read_time_sync(sid, package, context=host).committed_tick == tick
        assert not any(event["type"] in {"turn_ended", "round_ended"} for event in events)
        expiries = [event for event in events if event["type"] == "effect_expired"]
        assert len(expiries) == int(not remaining)
        if remaining:
            (clock,) = combat.duration_clocks
            assert (clock.remaining_rounds, clock.last_consumed_turn_serial) == (remaining, 1)
            assert combat.effect_states == (effect,)
        else:
            assert not combat.duration_clocks and not combat.effect_states
        holder = actor(combat, cast.actor_id)
        assert holder.movement_remaining == holder.base_speed + (10 if remaining else 0)
        assert sm.submit_command(command, package, context=host) == receipt

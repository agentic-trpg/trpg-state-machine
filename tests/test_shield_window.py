"""Exercise the public NPC attack and same-process Shield answer."""

from copy import deepcopy
from dataclasses import asdict, replace

import pytest
from dnd5e_engine import evaluation_turn
from dnd5e_engine.activities import attack as attack_activity
from dnd5e_engine.activities.effects import passive_effect_to_active_effect
from dnd5e_engine.evaluation_burning import burning_turn_input
from dnd5e_engine.evaluation_contracts import CombatIntentPayload
from dnd5e_engine.evaluation_effects import effect_state
from dnd5e_engine.evaluation_rng import RNGState
from dnd5e_engine.evaluation_shield import shield_graph, shield_source_id
from dnd5e_engine.evaluation_shield_delta import ShieldStateTransition
from dnd5e_engine.reaction_effect_rules import shield_effect
from dnd5e_srd_data import BundledAssetLoader
from dnd_support import initialize, pass_turn
from item_support import NPC, item_data
from test_combat_turn_start_effect import receipt_events
from test_dnd_ledger_scope import stored_state
from test_npc_evaluation_tasks import create_task
from test_timed_spell_cast import OTHER_ENEMY, cast_command, first_level_balance, move_command
from test_timed_spell_cast import timed_spell_world as timed_spell_world

from trpg_state_machine import (
    ChoiceRespondOperationPayload,
    StateMachine,
    StateMachineError,
    TypedCommand,
    combat_turn_flow,
    shield_window,
)
from trpg_state_machine.npc_results import NPCCombatIntent, NPCEvaluationResult
from trpg_state_machine.perception import NPCContext

LATER_NPC = "npc.later"
FALLEN_NPC = "npc.fallen"


def _prepare(
    timed_spell_world,
    *,
    immediate_expiry=False,
    extra_before_owner=False,
    consecutive_ogres=False,
    legacy_clock=False,
    hp=None,
    **options,
):
    """Place the bound Ogre adjacent to a Wizard with a prepared Shield."""

    def adjacent(data):
        """Move the attacker and its authored mechanical placement together."""
        data["actors"][0]["initial_cell"] = "1,0"
        combat = data["rule_bindings"]["combat_foundation"]["snapshot"]["combat_state"]
        combat["actor_zone"][NPC] = "1,0"
        pc = data["pc_templates"][0]["pc_template_id"]
        if hp is not None:
            data["pc_templates"][0]["character"]["hp"] = {"current": hp[0], "max": hp[1]}
            for foundation in data["rule_bindings"].values():
                actor = next(
                    a for a in foundation["snapshot"]["character_states"] if a["entity_id"] == pc
                )
                actor.update(hp_current=hp[0], hp_max=hp[1])
        combat["initiative_ids"] = (
            [NPC, pc, OTHER_ENEMY] if immediate_expiry else [NPC, OTHER_ENEMY, pc]
        )
        if legacy_clock:
            data.pop("time_binding")
            data["actors"][0]["npc_state"] = item_data()["actors"][0]["npc_state"]
        if consecutive_ogres:
            data["actors"][1]["initial_cell"] = "0,1"
            combat["actor_zone"][OTHER_ENEMY] = "0,1"
            combat["monster_slug_by_entity"][OTHER_ENEMY] = combat["monster_slug_by_entity"][NPC]
        for identity, cell in (
            ((LATER_NPC, "3,1"), (FALLEN_NPC, "4,1"))
            if consecutive_ogres
            else ((LATER_NPC, "3,1"),)
            if extra_before_owner
            else ()
        ):
            other = deepcopy(data["actors"][1])
            other.update(actor_id=identity, name=identity, initial_cell=cell)
            data["actors"].append(other)
            data["scenes"][0]["actor_ids"].append(identity)
            data["navigation"]["actor_grants"].append(
                {"actor_id": identity, "region_ids": ["region.public"]}
            )
            for foundation in data["rule_bindings"].values():
                snapshot = foundation["snapshot"]
                state = next(
                    a for a in snapshot["character_states"] if a["entity_id"] == OTHER_ENEMY
                )
                snapshot["character_states"].append(
                    {**deepcopy(state), "entity_id": identity, "name": identity}
                )
                if "combat_state" in snapshot:
                    combat["initiative_ids"].insert(2, identity)
                    combat["encounter_ids"].append(identity)
                    combat["actor_zone"][identity] = cell
                    combat["movement_ledgers"][identity] = deepcopy(
                        combat["movement_ledgers"][OTHER_ENEMY]
                    )
                    combat["xp_value_by_entity"][identity] = 0
                else:
                    foundation["xp"][identity] = 0
        if consecutive_ogres:
            for foundation in data["rule_bindings"].values():
                actors = foundation["snapshot"]["character_states"]
                first = next(a for a in actors if a["entity_id"] == NPC)
                second = next(a for a in actors if a["entity_id"] == OTHER_ENEMY)
                second.update({**deepcopy(first), "entity_id": OTHER_ENEMY, "name": "Attendant"})

    return timed_spell_world(
        walking=True,
        attack_after_walk=True,
        hit_rider="ray-of-frost",
        additional_spells=("shield",),
        additional_conditions=tuple(
            BundledAssetLoader().get_condition(condition)
            for condition in ("unconscious", "incapacitated", "prone")
        ),
        configure=adjacent,
        **options,
    )


@pytest.mark.parametrize(
    ("option", "seed", "natural", "immediate_expiry"),
    [
        ("accept", 3, 8, False),
        ("decline", 3, 8, False),
        ("accept", 5, 20, False),
        ("accept", 3, 8, True),
    ],
)
def test_public_shield_response(
    timed_spell_world, option, seed, natural, immediate_expiry, monkeypatch
):
    sm, sid, package, context = _prepare(
        timed_spell_world, seed=seed, immediate_expiry=immediate_expiry, hp=(80, 100)
    )
    with sm:
        defender_context = replace(context, controlled_npc_ids=())
        assert initialize(sm, sid, package, context).status == "committed"
        cast = cast_command((sm, sid, package, context))
        pc = cast.actor_id

        def snapshot():
            return sm.read_combat_snapshot(sid, package, context=context)

        start = snapshot()
        rng = sm.read_rng_context(sid, package, context=context)
        attack = TypedCommand(
            sid,
            "npc-attack",
            NPC,
            "combat.intent",
            CombatIntentPayload(
                intent_type="attack", target_id=pc, stat_block_action_id="greatclub"
            ),
            start.world_version,
        )

        def unexpected_damage(*args, **kwargs):
            """A pending decision must stop before any damage roll or application."""
            pytest.fail("Shield prompt evaluated damage before the answer")

        with monkeypatch.context() as probe:
            probe.setattr(attack_activity, "_apply_on_hit_damage", unexpected_damage)
            pending = sm.submit_command(attack, package, context=context)
        assert (pending.status, pending.error_code) == ("pending_choice", None), pending
        assert pending.pending_choice.choice_kind == "combat.shield_reaction"
        assert pending.pending_choice.authorized_responder == pc
        assert pending.pending_choice.expires_at_tick is None
        assert set(asdict(pending.pending_choice)) == {
            "pending_operation_id",
            "authorized_responder",
            "choice_kind",
            "allowed_options",
            "expires_at_tick",
        }
        assert pending.event_seqs == ()
        assert snapshot() == start
        assert sm.read_rng_context(sid, package, context=context) == rng
        assert sm.submit_command(attack, package, context=context) == pending
        advance = replace(
            attack, command_id="competing-pass", payload=CombatIntentPayload(intent_type="pass")
        )
        with pytest.raises(StateMachineError, match="Resolve the current combat choice"):
            sm.submit_command(advance, package, context=context)
        answer = TypedCommand(
            sid,
            "shield-answer",
            pc,
            "choice.respond",
            ChoiceRespondOperationPayload(pending.pending_choice.pending_operation_id, option),
            start.world_version,
        )
        with pytest.raises(StateMachineError, match="Choice belongs to another actor"):
            sm.submit_command(replace(answer, actor_id=NPC), package, context=context)
        stale = sm.submit_command(
            replace(answer, command_id="stale-answer", expected_world_version=0),
            package,
            context=context,
        )
        assert (stale.status, stale.error_code) == ("conflict", "version_conflict")
        with monkeypatch.context() as restarted:
            restarted.setattr(shield_window, "process_id", lambda: "foreign-process")
            interrupted = sm.submit_command(
                replace(answer, command_id="interrupted-answer"), package, context=context
            )
        assert (interrupted.status, interrupted.error_code) == ("rejected", "combat_unrestorable")
        if option == "accept":
            replace_receipt = sm._session_runtime.replace_receipt
            events = sm.read_events(sid, package, context=context)

            def fail_after_receipt(*args):
                """Fail after staging the attack receipt alongside RNG, effects and events."""
                replace_receipt(*args)
                raise RuntimeError("injected Shield response failure")

            with monkeypatch.context() as failure:
                failure.setattr(sm._session_runtime, "replace_receipt", fail_after_receipt)
                with pytest.raises(RuntimeError, match="injected Shield response failure"):
                    sm.submit_command(answer, package, context=context)
            assert snapshot() == start
            assert sm.read_rng_context(sid, package, context=context) == rng
            assert first_level_balance(sm, cast) == 4
            assert sm.read_events(sid, package, context=context) == events
            assert (
                sm.get_command_receipt(sid, attack.command_id, package, context=context) == pending
            )
            assert sm.get_command_receipt(sid, answer.command_id, package, context=context) is None
        receipt = sm.submit_command(answer, package, context=defender_context)
        assert receipt.status == "committed", receipt
        assert sm.submit_command(answer, package, context=defender_context) == receipt
        completed = sm.submit_command(attack, package, context=context)
        assert completed == replace(
            pending,
            status="committed",
            world_version=receipt.world_version,
            event_seqs=receipt.event_seqs,
            pending_choice=None,
            historical_choice=pending.pending_choice,
            resolution_command_id=receipt.command_id,
        )
        rolls = [
            event.payload["engine_event"]
            for event in sm.read_events(sid, package, context=context)
            if event.event_seq in receipt.event_seqs
            and event.payload.get("engine_event", {}).get("type") == "attack_rolled"
        ]
        assert len(rolls) == 1
        assert rolls[0]["natural"] == natural
        assert rolls[0]["is_crit"] is (natural == 20)
        result = snapshot()
        before = next(a for a in start.character_states if a.entity_id == pc)
        after = next(a for a in result.character_states if a.entity_id == pc)
        published_rng = sm.read_rng_context(sid, package, context=context)
        assert published_rng.version == rng.version + 1
        if option == "accept":
            assert first_level_balance(sm, cast) == 3
            if natural == 20:
                assert rolls[0]["is_hit"]
                assert before.hp_current > after.hp_current
                return
            assert not rolls[0]["is_hit"]
            expected_rng = rng.state.restore()
            assert expected_rng.randint(1, 20) == natural
            assert published_rng.state == RNGState.capture(expected_rng)
            assert before.hp_current == after.hp_current
            assert not after.reaction_available
            assert len(result.effect_states) == 1
            ac = sm.read_character_ac(sid, pc, package, context=context)
            assert ac.effective == ac.base + 5
            first_pass = sm.submit_command(
                replace(
                    advance, command_id="first-pass", expected_world_version=result.world_version
                ),
                package,
                context=context,
            )
            assert first_pass.status == "committed", first_pass
            after_pass = snapshot()
            if immediate_expiry:
                assert after_pass.effect_states == ()
                assert next(
                    a for a in after_pass.character_states if a.entity_id == pc
                ).reaction_available
                return
            assert after_pass.effect_states == result.effect_states
            turn = sm.submit_command(
                replace(
                    advance, actor_id=OTHER_ENEMY, expected_world_version=after_pass.world_version
                ),
                package,
                context=context,
            )
            assert turn.status == "committed", turn
            refreshed = snapshot()
            assert refreshed.effect_states == ()
            assert next(
                a for a in refreshed.character_states if a.entity_id == pc
            ).reaction_available
        else:
            assert first_level_balance(sm, cast) == 4
            assert before.hp_current > after.hp_current
            assert after.reaction_available
            assert result.effect_states == ()


@pytest.mark.parametrize(("seed", "slots"), [(1, 4), (3, 0)])
def test_npc_attack_without_eligible_hit_never_pauses(timed_spell_world, seed, slots):
    """A miss or the lack of a usable first-level slot keeps the ordinary command path."""
    sm, sid, package, context = _prepare(timed_spell_world, seed=seed, first_level_slots=slots)
    with sm:
        version = initialize(sm, sid, package, context).world_version
        pc = cast_command((sm, sid, package, context)).actor_id
        command = TypedCommand(
            sid,
            "npc-attack",
            NPC,
            "combat.intent",
            CombatIntentPayload(
                intent_type="attack", target_id=pc, stat_block_action_id="greatclub"
            ),
            version,
        )
        result = sm.submit_command(command, package, context=context)
        assert result.status == "committed"
        assert result.pending_choice is None


def _shield_attack(session):
    """Prepare an adjacent public stat-block attack at the current version."""
    sm, sid, package, context = session
    pc = cast_command(session).actor_id
    snapshot = sm.read_combat_snapshot(sid, package, context=context)
    return TypedCommand(
        sid,
        "npc-attack",
        NPC,
        "combat.intent",
        CombatIntentPayload(intent_type="attack", target_id=pc, stat_block_action_id="greatclub"),
        snapshot.world_version,
    )


def _shield_answer(attack, pending, option="accept"):
    """Use the authorized defender as the answer actor."""
    return TypedCommand(
        attack.session_id,
        "shield-answer",
        attack.payload.target_id,
        "choice.respond",
        ChoiceRespondOperationPayload(pending.pending_choice.pending_operation_id, option),
        pending.world_version,
    )


@pytest.mark.parametrize("burning_first", [True, False])
@pytest.mark.parametrize("starting_hp", [80, 1])
def test_public_pass_settles_shield_and_burning_in_persisted_order(
    timed_spell_world, tmp_path, monkeypatch, burning_first, starting_hp
):
    """The Effects owner's fixed order controls two consequences at one TurnStart."""
    item = BundledAssetLoader().get_item("alchemists-fire")
    filename = f"shield-burning-{burning_first}-{starting_hp}.sqlite"
    session = _prepare(
        timed_spell_world,
        seed=3,
        immediate_expiry=True,
        hp=(starting_hp, 100),
        additional_items=(item,),
        database=filename,
    )
    sm, sid, package, context = session
    with sm:
        assert initialize(sm, sid, package, context).status == "committed"
        owner = cast_command(session).actor_id
        shield = effect_state(shield_effect(BundledAssetLoader().get_spell("shield"), owner))
        active = passive_effect_to_active_effect(
            item.passive_effects[0], target_id=owner, caster_id=NPC
        )
        burning = effect_state(active.model_copy(update={"origin": f"item:alchemists-fire:{NPC}"}))
        with sm._transaction(write=True):
            if burning_first:
                sm._characters.effects.add_effect(sid, burning.model_dump(mode="json"))
                sm._characters.effects.add_effect(
                    sid, shield.model_dump(mode="json"), conditions=[]
                )
            else:
                sm._characters.effects.add_effect(
                    sid, shield.model_dump(mode="json"), conditions=[]
                )
                sm._characters.effects.add_effect(sid, burning.model_dump(mode="json"))
        before = sm.read_combat_snapshot(sid, package, context=context)
        assert before.effect_states == ((burning, shield) if burning_first else (shield, burning))
        without_burning, _ = burning_turn_input(before, sm._rules.loader)
        assert shield_graph(without_burning).effect == shield
        assert before.combat_state.reaction_effects_pending_expiry == {
            owner: [(shield.target_id, shield.id, shield.origin)]
        }
        assert (
            next(a for a in before.character_states if a.entity_id == owner).hp_current
            == starting_hp
        )
        rng_before = sm.read_rng_context(sid, package, context=context)
        tick_before = sm.world_time.read(sid, package, context=context).game_tick
        saved = stored_state(tmp_path / filename)
        command = TypedCommand(
            sid,
            f"pass-shield-burning-{burning_first}-{starting_hp}",
            NPC,
            "combat.intent",
            CombatIntentPayload(intent_type="pass"),
            before.world_version,
        )
        evaluate = evaluation_turn.evaluate_turn_phase
        proposals = []
        requests = []

        def observe(snapshot, **kwargs):
            requests.append((snapshot, kwargs))
            result = evaluate(snapshot, **kwargs)
            proposals.append(result)
            return result

        monkeypatch.setattr(evaluation_turn, "evaluate_turn_phase", observe)
        stage_outcome = sm._session_runtime.stage_outcome

        def fail_after_staging(*args, **kwargs):
            stage_outcome(*args, **kwargs)
            raise RuntimeError("injected late Shield-Burning failure")

        with monkeypatch.context() as failure:
            failure.setattr(sm._session_runtime, "stage_outcome", fail_after_staging)
            with pytest.raises(RuntimeError, match="injected late Shield-Burning failure"):
                sm.submit_command(command, package, context=context)
        prior_proposals = tuple(proposals)
        prior_requests = tuple(requests)
        assert prior_proposals and all(
            p.evaluation["status"] == "accepted" for p in prior_proposals
        )
        assert stored_state(tmp_path / filename) == saved
        assert sm.read_combat_snapshot(sid, package, context=context) == before
        assert sm.read_rng_context(sid, package, context=context) == rng_before
        assert sm.world_time.read(sid, package, context=context).game_tick == tick_before

        receipt = sm.submit_command(command, package, context=context)
        events = receipt_events(sm, sid, package, context, receipt)
        assert len(prior_proposals) == len(prior_requests) == 1
        assert proposals[1] == prior_proposals[0]
        assert requests[1] == prior_requests[0]
        assert [request[1]["phase"] for request in requests[1:]] == (
            ["turn_end", "turn_start", "turn_end", "turn_start"]
            if starting_hp == 1
            else ["turn_end", "turn_start"]
        )
        assert [
            event
            for event in events
            if event["type"] not in ("intent_submitted", "round_ended", "round_started")
            and event.get("phase") != "round_start"
        ] == [
            event.model_dump(mode="json")
            for proposal in proposals[1:]
            for event in proposal.evaluation["proposed_events"]
        ]
        start = next(
            i
            for i, e in enumerate(events)
            if e["type"] == "turn_phase" and e["phase"] == "turn_start" and e["actor_id"] == owner
        )
        damage = next(i for i, e in enumerate(events) if e["type"] == "damage_applied")
        expiry = next(i for i, e in enumerate(events) if e["type"] == "effect_expired")
        assert (start < damage < expiry) if burning_first else (start < expiry < damage)
        assert events[expiry]["effect_id"] == shield.id
        assert (events[expiry]["target_id"], events[expiry]["origin"]) == (
            shield.target_id,
            shield.origin,
        )
        assert events[damage]["damage_type"] == "fire"
        roll = rng_before.state.restore()
        assert events[damage]["amount"] == roll.randint(1, 4)
        rng_after = sm.read_rng_context(sid, package, context=context)
        assert rng_after.version == rng_before.version + 1
        assert rng_after.state == RNGState.capture(roll)
        after = sm.read_combat_snapshot(sid, package, context=context)
        assert after.effect_states == (burning,)
        assert not after.combat_state.conditions_by_effect
        assert not after.combat_state.active_reaction_responses
        assert not after.combat_state.reaction_effects_pending_expiry
        assert next(a for a in after.character_states if a.entity_id == owner).hp_current == max(
            0, starting_hp - events[damage]["amount"]
        )
        assert sm.world_time.read(sid, package, context=context).game_tick == tick_before
        assert after.combat_state.turn_serial == before.combat_state.turn_serial + (
            2 if starting_hp == 1 else 1
        )
        if starting_hp == 1:
            assert any(
                e["type"] == "condition_applied" and e["condition"] == "unconscious" for e in events
            )
            assert any(
                e["type"] == "turn_phase" and e["phase"] == "turn_end" and e["actor_id"] == owner
                for e in events
            )
            assert not any(e["type"] == "death_save_rolled" for e in events)
        committed = stored_state(tmp_path / filename)
        assert sm.submit_command(command, package, context=context) == receipt
        assert stored_state(tmp_path / filename) == committed
        if starting_hp == 80 and burning_first:
            (snapshot, facts), proposal = next(
                (request, proposal)
                for request, proposal in zip(requests[1:], proposals[1:], strict=True)
                if request[1]["phase"] == "turn_start" and request[1]["actor_id"] == owner
            )
            events = list(proposal.evaluation["proposed_events"])
            expiry_index = next(
                i for i, event in enumerate(events) if event.type == "effect_expired"
            )
            events.insert(1, events.pop(expiry_index))
            forged = replace(
                proposal, evaluation={**proposal.evaluation, "proposed_events": tuple(events)}
            )
            with monkeypatch.context() as tamper:
                tamper.setattr(evaluation_turn, "evaluate_turn_phase", lambda *_args, **_kw: forged)
                with pytest.raises(StateMachineError) as malformed:
                    combat_turn_flow._phase(
                        snapshot,
                        owner,
                        "turn_start",
                        facts["started_turn_serial"],
                        facts["rng_context"],
                        facts["ruleset_binding"],
                        facts["loader"],
                        opening=False,
                    )
                assert malformed.value.code == "invalid_rule_result"
    with StateMachine(tmp_path / filename, dnd_loader=sm._rules.loader) as reopened:
        assert reopened.read_combat_snapshot(sid, package, context=context) == after
        assert reopened.read_rng_context(sid, package, context=context) == rng_after
        assert reopened.submit_command(command, package, context=context) == receipt


@pytest.mark.parametrize("shield_first", [False, True], ids=["burning-first", "shield-first"])
def test_public_pass_settles_shield_and_burning_on_different_actors(
    timed_spell_world, shield_first
):
    """Each effect settles on its own actor's actual TurnStart."""
    item = BundledAssetLoader().get_item("alchemists-fire")
    session = _prepare(
        timed_spell_world,
        seed=3,
        immediate_expiry=shield_first,
        hp=(80, 100),
        additional_items=(item,),
    )
    sm, sid, package, context = session
    with sm:
        assert initialize(sm, sid, package, context).status == "committed"
        attack = _shield_attack(session)
        owner = attack.payload.target_id
        pending = sm.submit_command(attack, package, context=context)
        shield_receipt = sm.submit_command(
            _shield_answer(attack, pending), package, context=context
        )
        assert shield_receipt.status == "committed"
        active = passive_effect_to_active_effect(
            item.passive_effects[0], target_id=OTHER_ENEMY, caster_id=owner
        )
        origin = f"item:alchemists-fire:{owner}"
        burning = effect_state(active.model_copy(update={"origin": origin}))
        with sm._transaction(write=True):
            sm._characters.effects.add_effect(sid, burning.model_dump(mode="json"))
        before = sm.read_combat_snapshot(sid, package, context=context)
        plain, _ = burning_turn_input(before, sm._rules.loader)
        shield = shield_graph(plain).effect
        original = next(a for a in before.character_states if a.entity_id == OTHER_ENEMY)
        rng = sm.read_rng_context(sid, package, context=context)
        expected_rng = rng.state.restore()
        damage = expected_rng.randint(1, 4)
        departures = (NPC, owner if shield_first else OTHER_ENEMY)
        for index, outgoing in enumerate(departures):
            shield_turn = (index == 0) == shield_first
            command = TypedCommand(
                sid,
                f"pass-separate-effects.{index}",
                outgoing,
                "combat.intent",
                CombatIntentPayload(intent_type="pass"),
                before.world_version,
            )
            receipt = sm.submit_command(command, package, context=context)
            events = receipt_events(sm, sid, package, context, receipt)
            starts = [e["actor_id"] for e in events if e["type"] == "turn_started"]
            assert starts == [owner if shield_turn else OTHER_ENEMY]
            expiries = [e for e in events if e["type"] == "effect_expired"]
            burns = [e for e in events if e["type"] == "damage_applied"]
            expected_hp = original.hp_current
            if index != 0 or not shield_turn:
                expected_hp -= damage
            before = sm.read_combat_snapshot(sid, package, context=context)
            burned_actor = next(a for a in before.character_states if a.entity_id == OTHER_ENEMY)
            assert burned_actor.hp_current == expected_hp
            if shield_turn:
                (expiry,) = expiries
                assert (expiry["target_id"], expiry["effect_id"]) == (owner, shield.id)
                assert not burns
            else:
                (fire,) = burns
                assert (fire["target_id"], fire["amount"]) == (OTHER_ENEMY, damage)
                assert not expiries
            assert before.effect_states == (
                (shield, burning) if index == 0 and not shield_turn else (burning,)
            )
            assert sm.submit_command(command, package, context=context) == receipt
        after_rng = sm.read_rng_context(sid, package, context=context)
        assert after_rng.version == rng.version + 1
        assert after_rng.state == RNGState.capture(expected_rng)


def test_retained_shield_leaves_attackers_movement_available(timed_spell_world):
    """A retained Shield changes AC while the attacking Ogre can still walk."""
    session = _prepare(timed_spell_world, seed=3, immediate_expiry=True, hp=(80, 100))
    sm, sid, package, context = session
    with sm:
        assert initialize(sm, sid, package, context).status == "committed"
        attack = _shield_attack(session)
        owner = attack.payload.target_id
        pending = sm.submit_command(attack, package, context=context)
        settle = sm.submit_command(_shield_answer(attack, pending), package, context=context)
        assert settle.status == "committed", settle
        before = sm.read_combat_snapshot(sid, package, context=context)
        shield = shield_graph(before)
        assert shield.expiry_owner_id == owner
        rng = sm.read_rng_context(sid, package, context=context)
        ac = sm.read_character_ac(sid, owner, package, context=context)
        assert ac.effective == ac.base + 5

        step = move_command(session, "1,1", "ogre-walk-after-shield")
        assert step.actor_id == NPC
        receipt = sm.submit_command(step, package, context=context)
        assert receipt.status == "committed", receipt
        after = sm.read_combat_snapshot(sid, package, context=context)
        assert after.combat_state.actor_zone[NPC] == "1,1"
        assert after.combat_state.movement_ledgers[NPC].spent_ft == 5
        assert before.combat_state.turn_serial == after.combat_state.turn_serial
        assert before.effect_states == after.effect_states
        assert shield_graph(after) == shield
        assert sm.read_character_ac(sid, owner, package, context=context) == ac
        assert sm.read_rng_context(sid, package, context=context) == rng
        assert sm.submit_command(step, package, context=context) == receipt

        pass_turn(sm, sid, package, context, "ogre-pass-after-shield")
        ended = sm.read_combat_snapshot(sid, package, context=context)
        assert ended.combat_state.initiative_ids[ended.combat_state.current_turn_index] == owner
        assert not ended.effect_states
        assert next(a for a in ended.character_states if a.entity_id == owner).reaction_available


@pytest.mark.parametrize("fake_death", [False, True])
def test_active_shield_rejects_premature_graph_change(timed_spell_world, monkeypatch, fake_death):
    """An actual handoff to another NPC cannot expire Shield or remove its response."""
    session = _prepare(timed_spell_world, seed=3, extra_before_owner=True)
    sm, sid, package, context = session
    with sm:
        assert initialize(sm, sid, package, context).status == "committed"
        attack = _shield_attack(session)
        pending = sm.submit_command(attack, package, context=context)
        assert (
            sm.submit_command(_shield_answer(attack, pending), package, context=context).status
            == "committed"
        )
        pass_turn(sm, sid, package, context, "attack-owner-pass")
        before = sm.read_combat_snapshot(sid, package, context=context)
        rng = sm.read_rng_context(sid, package, context=context)
        events = sm.read_events(sid, package, context=context)
        old = shield_graph(before)
        evaluate = evaluation_turn.evaluate_turn_phase

        def alter_graph(snapshot, **kwargs):
            """Append a schema-valid graph edit to an otherwise genuine handoff."""
            result = evaluate(snapshot, **kwargs)
            assert result.evaluation["status"] == "accepted"
            value = (
                old.model_copy(update={"owner_dead": True, "response": None})
                if fake_death
                else None
            )
            change = ShieldStateTransition(
                kind="combat.shield_state_transition",
                combat_id=before.combat_state.combat_id,
                owner_id=old.expiry_owner_id,
                spell_source_id=shield_source_id(before, old.expiry_owner_id),
                actor_ids=before.combat_state.initiative_ids,
                expected=old,
                value=value,
            )
            delta = result.evaluation["state_delta"]
            return replace(
                result,
                evaluation={
                    **result.evaluation,
                    "state_delta": delta.model_copy(
                        update={"operations": (*delta.operations, change)}
                    ),
                },
            )

        handoff = TypedCommand(
            sid,
            "other-pass",
            OTHER_ENEMY,
            "combat.intent",
            CombatIntentPayload(intent_type="pass"),
            before.world_version,
        )
        with monkeypatch.context() as invalid:
            invalid.setattr(evaluation_turn, "evaluate_turn_phase", alter_graph)
            with pytest.raises(StateMachineError) as error:
                sm.submit_command(handoff, package, context=context)
            assert error.value.code == "invalid_rule_result"
        assert sm.read_combat_snapshot(sid, package, context=context) == before
        assert sm.read_rng_context(sid, package, context=context) == rng
        assert sm.read_events(sid, package, context=context) == events
        assert sm.submit_command(handoff, package, context=context).status == "committed"
        assert (
            sm.read_combat_snapshot(sid, package, context=context).effect_states
            == before.effect_states
        )


@pytest.mark.parametrize("revoke_after_evaluation", [False, True])
def test_revoked_npc_handoff_releases_shield_window(
    timed_spell_world, monkeypatch, revoke_after_evaluation
):
    """A revoked source invalidates the attack while the defender owns the stale reply."""
    session = _prepare(timed_spell_world, seed=3, legacy_clock=True)
    sm, sid, package, context = session
    with sm:
        assert initialize(sm, sid, package, context).status == "committed"
        sm.grant_npc_access(sid, NPC, "agent:ogre", package, context=context)
        npc = NPCContext("agent:ogre", sid, NPC)
        attack = _shield_attack(session)
        task = create_task(sm, sid, package, npc)
        proposal = NPCEvaluationResult(
            action_intents=(NPCCombatIntent(attack.payload, attack.expected_world_version),)
        )
        sm.submit_npc_evaluation_result(task.evaluation_id, proposal, package, context=npc)
        pending = sm.dispatch_npc_output(
            task.evaluation_id, 0, package, context=context
        ).command_receipt
        assert pending.status == "pending_choice", pending
        before = sm.read_combat_snapshot(sid, package, context=context)
        rng = sm.read_rng_context(sid, package, context=context)
        events = sm.read_events(sid, package, context=context)

        def revoke():
            """Replace the NPC's controller without a legacy-clock World mutation."""
            sm.grant_npc_access(sid, NPC, "agent:replacement", package, context=context)

        if revoke_after_evaluation:
            from trpg_state_machine import rule_execution

            evaluate = rule_execution.answer_shield

            async def revoke_between_scopes(*args, **kwargs):
                result = await evaluate(*args, **kwargs)
                revoke()
                return result

            monkeypatch.setattr(rule_execution, "answer_shield", revoke_between_scopes)
        else:
            revoke()
        answer = _shield_answer(attack, pending, "decline" if revoke_after_evaluation else "accept")
        with pytest.raises(StateMachineError, match="Choice belongs to another actor"):
            sm.submit_command(replace(answer, actor_id=NPC), package, context=context)
        receipt = sm.submit_command(answer, package, context=context)
        assert (receipt.status, receipt.error_code) == ("rejected", "choice_stale")
        assert sm.submit_command(answer, package, context=context) == receipt
        assert sm.read_combat_snapshot(sid, package, context=context) == before
        assert sm.read_rng_context(sid, package, context=context) == rng
        assert sm.read_events(sid, package, context=context) == events
        handoff = replace(
            attack, command_id="next-pass", payload=CombatIntentPayload(intent_type="pass")
        )
        assert sm.submit_command(handoff, package, context=context).status == "committed"


def test_dying_shield_owner_saves_before_shield_expires(timed_spell_world):
    """Continue a real initiative handoff to the dying Shield owner."""
    session = _prepare(timed_spell_world, seed=5, hp=(1, 100))
    sm, sid, package, context = session
    with sm:
        assert initialize(sm, sid, package, context).status == "committed"
        attack = _shield_attack(session)
        pc = attack.payload.target_id
        pending = sm.submit_command(attack, package, context=context)
        accepted = sm.submit_command(_shield_answer(attack, pending), package, context=context)
        assert accepted.status == "committed", accepted
        pass_turn(sm, sid, package, context, "attack-owner-pass")
        before = sm.read_combat_snapshot(sid, package, context=context)
        dying = next(actor for actor in before.character_states if actor.entity_id == pc)
        assert dying.hp_current == 0 and dying.is_alive and before.effect_states
        handoff = TypedCommand(
            sid,
            "dying-pass",
            OTHER_ENEMY,
            "combat.intent",
            CombatIntentPayload(intent_type="pass"),
            before.world_version,
        )
        receipt = sm.submit_command(handoff, package, context=context)
        assert receipt.status == "committed", receipt
        after = sm.read_combat_snapshot(sid, package, context=context)
        assert not after.effect_states
        events = tuple(
            event.payload["engine_event"]["type"]
            for event in sm.read_events(sid, package, context=context)
            if event.event_seq in receipt.event_seqs and event.event_type == "combat.engine_event"
        )
        assert events.index("death_save_rolled") < events.index("effect_expired")


def test_dying_shield_owner_rejects_another_actors_save(timed_spell_world, monkeypatch):
    """A save for the wrong actor cannot consume the Shield graph or command RNG."""
    session = _prepare(timed_spell_world, seed=5, hp=(1, 100))
    sm, sid, package, context = session
    with sm:
        assert initialize(sm, sid, package, context).status == "committed"
        attack = _shield_attack(session)
        pending = sm.submit_command(attack, package, context=context)
        assert (
            sm.submit_command(_shield_answer(attack, pending), package, context=context).status
            == "committed"
        )
        pass_turn(sm, sid, package, context, "attack-owner-pass")
        before = sm.read_combat_snapshot(sid, package, context=context)
        rng = sm.read_rng_context(sid, package, context=context)
        events = sm.read_events(sid, package, context=context)
        handoff = TypedCommand(
            sid,
            "dying-pass-wrong-save-owner",
            OTHER_ENEMY,
            "combat.intent",
            CombatIntentPayload(intent_type="pass"),
            before.world_version,
        )
        evaluate = evaluation_turn.evaluate_turn_phase

        def wrong_save_owner(snapshot, **kwargs):
            result = evaluate(snapshot, **kwargs)
            assert result.evaluation["status"] == "accepted"
            proposed = tuple(
                event.model_copy(update={"target_id": OTHER_ENEMY})
                if event.type == "death_save_rolled"
                else event
                for event in result.evaluation["proposed_events"]
            )
            return replace(result, evaluation={**result.evaluation, "proposed_events": proposed})

        with monkeypatch.context() as invalid:
            invalid.setattr(evaluation_turn, "evaluate_turn_phase", wrong_save_owner)
            with pytest.raises(StateMachineError) as error:
                sm.submit_command(handoff, package, context=context)
            assert error.value.code == "invalid_rule_result"
        waiting = sm.read_combat_snapshot(sid, package, context=context)
        assert waiting.character_states == before.character_states
        assert waiting.effect_states == before.effect_states
        assert sm._combat_records.turn_progress(sid)["phase"] == "turn_start"
        assert sm.read_rng_context(sid, package, context=context) == rng
        current_events = sm.read_events(sid, package, context=context)
        assert current_events[: len(events)] == events
        assert any(
            event.payload.get("engine_event", {}).get("type") == "turn_ended"
            for event in current_events[len(events) :]
        )
        assert not any(
            event.payload.get("engine_event", {}).get("type") == "effect_expired"
            for event in current_events[len(events) :]
        )
        receipt = sm.submit_command(handoff, package, context=context)
        assert receipt.status == "committed"
        phase_events = receipt_events(sm, sid, package, context, receipt)
        assert [
            event["target_id"] for event in phase_events if event["type"] == "death_save_rolled"
        ] == [attack.payload.target_id]
        assert len([event for event in phase_events if event["type"] == "effect_expired"]) == 1
        committed_events = sm.read_events(sid, package, context=context)
        assert sm.submit_command(handoff, package, context=context) == receipt
        assert sm.read_events(sid, package, context=context) == committed_events


def test_terminal_shield_accept_pays_and_expires_on_death(timed_spell_world):
    """A terminal hit consumes the chosen reaction before immediately ending its effect."""
    session = _prepare(timed_spell_world, seed=5, hp=(1, 1))
    sm, sid, package, context = session
    with sm:
        assert initialize(sm, sid, package, context).status == "committed"
        attack = _shield_attack(session)
        pending = sm.submit_command(attack, package, context=context)
        cast = cast_command(session)
        accept = _shield_answer(attack, pending)
        receipt = sm.submit_command(accept, package, context=context)
        assert receipt.status == "committed", receipt
        after = sm.read_combat_snapshot(sid, package, context=context)
        assert not after.effect_states
        assert attack.payload.target_id in after.combat_state.dead_ids
        assert after.combat_state.ended
        assert first_level_balance(sm, cast) == 3
        events = receipt_events(sm, sid, package, context, receipt)
        (expiry,) = [event for event in events if event["type"] == "effect_expired"]
        assert expiry["reason"] == "source_dead"
        assert sum(event["type"] == "turn_ended" for event in events) == 1
        assert sm.submit_command(accept, package, context=context) == receipt
        assert first_level_balance(sm, cast) == 3


def _record_prior_npc_death(session, victim, killer):
    """Set up a previously committed death without consuming the attack fixture's RNG."""
    sm, sid, package, context = session
    initial = sm.read_combat_snapshot(sid, package, context=context)
    previous_victim = next(a for a in initial.character_states if a.entity_id == victim)
    with sm._transaction(write=True):
        sm._characters.set_hp(sid, victim, 0)
        sm._characters.update_rule_metadata(sid, victim, "is_alive", False)
        sm._combat_records.update_rule_state(sid, "dead_ids", [victim])
        sm._combat_records.update_rule_state(
            sid,
            "deaths_recorded",
            [
                {
                    "target_id": victim,
                    "target_kind": previous_victim.entity_type.lower(),
                    "location_id": initial.scene_state.scene_id,
                    "reason": "damage",
                    "killer_id": killer,
                }
            ],
        )


def test_shield_accept_applies_knockout_with_prior_npc_death(timed_spell_world):
    """Adopt the paid reaction and legal knockout while preserving prior death facts."""
    session = _prepare(timed_spell_world, seed=5, hp=(1, 100), extra_before_owner=True)
    sm, sid, package, context = session
    with sm:
        assert initialize(sm, sid, package, context).status == "committed"
        attack = _shield_attack(session)
        _record_prior_npc_death(session, LATER_NPC, attack.payload.target_id)
        pending = sm.submit_command(attack, package, context=context)
        assert pending.status == "pending_choice", pending
        before = sm.read_combat_snapshot(sid, package, context=context)
        rng = sm.read_rng_context(sid, package, context=context)
        cast = cast_command(session)
        accept = _shield_answer(attack, pending)
        wrong_actor = replace(accept, actor_id=attack.actor_id, command_id="wrong-shield-answer")
        with pytest.raises(StateMachineError) as denied:
            sm.submit_command(wrong_actor, package, context=context)
        assert denied.value.code == "unauthorized"
        assert sm.read_combat_snapshot(sid, package, context=context) == before
        assert sm.read_rng_context(sid, package, context=context) == rng
        assert first_level_balance(sm, cast) == 4
        receipt = sm.submit_command(accept, package, context=context)
        assert receipt.status == "committed", receipt
        after = sm.read_combat_snapshot(sid, package, context=context)
        owner = next(a for a in after.character_states if a.entity_id == attack.payload.target_id)
        assert owner.hp_current == 0 and owner.is_alive and after.effect_states
        assert LATER_NPC in after.combat_state.dead_ids
        assert after.combat_state.turn_serial == before.combat_state.turn_serial
        assert first_level_balance(sm, cast) == 3
        assert sm.read_rng_context(sid, package, context=context) != rng
        assert sm.submit_command(accept, package, context=context) == receipt
        assert first_level_balance(sm, cast) == 3


def test_active_shield_allows_later_knockout_with_prior_npc_death(timed_spell_world):
    """A later attack can knock a Shield owner to zero before actual expiry."""
    session = _prepare(timed_spell_world, seed=3, hp=(1, 100), consecutive_ogres=True)
    sm, sid, package, context = session
    with sm:
        assert initialize(sm, sid, package, context).status == "committed"
        attack = _shield_attack(session)
        _record_prior_npc_death(session, FALLEN_NPC, attack.payload.target_id)
        pending = sm.submit_command(attack, package, context=context)
        accepted = sm.submit_command(_shield_answer(attack, pending), package, context=context)
        assert accepted.status == "committed", accepted
        pass_turn(sm, sid, package, context, "attack-owner-pass")
        before = sm.read_combat_snapshot(sid, package, context=context)
        rng = sm.read_rng_context(sid, package, context=context)
        events = sm.read_events(sid, package, context=context)
        owner = next(
            actor
            for actor in before.character_states
            if actor.entity_id == attack.payload.target_id
        )
        assert owner.hp_current == 1 and owner.is_alive and before.effect_states
        assert first_level_balance(sm, cast_command(session)) == 3
        later = replace(
            attack,
            command_id="second-npc-attack",
            actor_id=OTHER_ENEMY,
            expected_world_version=before.world_version,
        )
        receipt = sm.submit_command(later, package, context=context)
        assert receipt.status == "committed", receipt
        assert sm.submit_command(later, package, context=context) == receipt
        reduced = sm.read_combat_snapshot(sid, package, context=context)
        defender = next(
            actor
            for actor in reduced.character_states
            if actor.entity_id == attack.payload.target_id
        )
        assert defender.hp_current == 0 and defender.is_alive and reduced.effect_states
        assert FALLEN_NPC in reduced.combat_state.dead_ids
        assert reduced.combat_state.turn_serial == before.combat_state.turn_serial
        assert sm.read_rng_context(sid, package, context=context) != rng
        assert sm.read_events(sid, package, context=context)[: len(events)] == events
        assert first_level_balance(sm, cast_command(session)) == 3
        handoff = replace(
            later,
            command_id="second-npc-pass",
            payload=CombatIntentPayload(intent_type="pass"),
            expected_world_version=reduced.world_version,
        )
        turn = sm.submit_command(handoff, package, context=context)
        assert turn.status == "committed", turn
        before_expiry = sm.read_combat_snapshot(sid, package, context=context)
        expiry = replace(
            handoff,
            actor_id=LATER_NPC,
            command_id="expiry-pass",
            expected_world_version=before_expiry.world_version,
        )
        controller = replace(context, controlled_npc_ids=(*context.controlled_npc_ids, LATER_NPC))
        turn = sm.submit_command(expiry, package, context=controller)
        assert turn.status == "committed", turn
        assert not sm.read_combat_snapshot(sid, package, context=context).effect_states

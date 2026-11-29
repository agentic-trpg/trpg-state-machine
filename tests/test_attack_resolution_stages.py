"""Public staged attack adoption, pending save evidence and replay."""

from copy import deepcopy
from dataclasses import replace
from random import Random

from dnd5e_engine.evaluation import AttackStageFactError
from dnd5e_engine.evaluation_actor import combatant
from dnd5e_engine.evaluation_contracts import CombatIntentPayload
from dnd5e_engine.evaluation_environmental_contracts import (
    VisualTargetEffect,
    WorldVisualEffectCreate,
)
from dnd5e_engine.evaluation_pre_attack import sanctuary_application
from dnd5e_engine.evaluation_rng import RNGState
from dnd5e_engine.evaluation_ruleset import get_default_ruleset, ruleset_binding
from dnd5e_srd_data import MemoryAssetLoader
from dnd_support import initialize
from item_support import DAGGER, item_loader
from spatial_support import create
from test_container_admission import authority
from test_equipment_instance_bindings import combat_equipment_data

from trpg_state_machine import StateMachine, TypedCommand
from trpg_state_machine.choice_models import ChoiceRespondOperationPayload
from trpg_state_machine.package import _validate

SECOND_TARGET = "npc.attendant"


def _warded_attack_world(
    tmp_path,
    context,
    *,
    two_targets=False,
    warded=True,
    outlined=False,
    rng_seed=2,
    ward_instance_id=None,
    second_cell="0,1",
):
    """Start a real weapon encounter with one reviewed, currently applied ward."""
    data = combat_equipment_data(version="engine-snapshot/20")
    if two_targets:
        first = next(actor for actor in data["actors"] if actor["actor_id"] == "npc.caretaker")
        other = deepcopy(first)
        other.update(actor_id=SECOND_TARGET, name="Attendant", initial_cell=second_cell)
        other["npc_state"].update(
            initial_knowledge_ids=[], memories=[], beliefs=[], relationships=[], goals=[], plans=[]
        )
        data["actors"].append(other)
        data["scenes"][0]["actor_ids"].append(SECOND_TARGET)
        data["navigation"]["actor_grants"].append(
            {"actor_id": SECOND_TARGET, "region_ids": ["region.public"]}
        )
    base = item_loader()
    canonical = get_default_ruleset()
    loader = MemoryAssetLoader(
        items=[base.get_item(slug) for slug in base.list_slugs("items")],
        monsters=[base.get_monster(slug) for slug in base.list_slugs("monsters")],
        spells=[canonical.get_spell("sanctuary"), canonical.get_spell("faerie-fire")],
    )
    data["manifest"]["ruleset_binding"] = ruleset_binding(loader).model_dump(mode="json")
    for foundation in data["rule_bindings"].values():
        foundation["rng_state"] = RNGState.capture(Random(rng_seed)).model_dump(mode="json")
        if two_targets:
            snapshot = foundation["snapshot"]
            original = next(
                actor
                for actor in snapshot["character_states"]
                if actor["entity_id"] == "npc.caretaker"
            )
            snapshot["character_states"].append(
                {
                    **deepcopy(original),
                    "entity_id": SECOND_TARGET,
                    "name": "Attendant",
                    "initiative": 0,
                }
            )
            if "combat_state" in snapshot:
                combat = snapshot["combat_state"]
                for key in ("initiative_ids", "encounter_ids"):
                    combat[key].append(SECOND_TARGET)
                combat["actor_zone"][SECOND_TARGET] = second_cell
                for key in ("movement_ledgers", "monster_slug_by_entity", "xp_value_by_entity"):
                    combat[key][SECOND_TARGET] = deepcopy(combat[key]["npc.caretaker"])
            else:
                foundation["xp"][SECOND_TARGET] = 0
    package = _validate(data)
    sm = StateMachine(tmp_path / "sanctuary-attack.db", dnd_loader=loader)
    sid = create(sm, package, context)
    assert initialize(sm, sid, package, context).status == "committed"
    if warded:
        caster = next(
            actor
            for actor in sm.read_combat_snapshot(sid, package, context=context).character_states
            if actor.entity_id == "npc.caretaker"
        )
        ward = sanctuary_application(combatant(caster), caster.entity_id, "wis", loader)
        if ward_instance_id is not None:
            ward = ward.model_copy(update={"effect_instance_id": ward_instance_id})
        with sm._transaction(write=True):
            sm._characters.effects.add_effect(sid, ward.model_dump(mode="json"))
    if outlined:
        source_id = sm.read_session(sid, package, context=context).pc_actor_id
        with sm._transaction(write=True):
            sm._characters.effects.add_visual_source(
                sid,
                "fixture-faerie",
                WorldVisualEffectCreate(
                    kind="world.visual_effect_create",
                    source_id=source_id,
                    spell_source_id="class:bard",
                    spell_id="faerie-fire",
                    slot_level=1,
                    duration_seconds=60,
                    concentration=False,
                    targets=(
                        VisualTargetEffect(
                            target_kind="creature",
                            target_id="npc.caretaker",
                            dim_radius_ft=10,
                            suppresses_invisible=True,
                            visible_attack_advantage=True,
                        ),
                    ),
                ),
                expires_tick=60,
            )
    return sm, sid, package


def test_combat_direction_uses_shared_observer_view_and_invalidates(tmp_path, context, monkeypatch):
    """Repeated rule reads reuse the View and a target effect invalidates it."""
    from trpg_state_machine import rule_sight

    sm, sid, package = _warded_attack_world(tmp_path, context, warded=False)
    with sm:
        actor = sm.read_session(sid, package, context=context).pc_actor_id
        original = rule_sight.compute_creature_sight
        calls = []

        def counted(*args):
            calls.append(args[3])
            return original(*args)

        monkeypatch.setattr(rule_sight, "compute_creature_sight", counted)
        first = sm._directed_creature_visibility(sid, actor, ("npc.caretaker",), package)
        assert first == {"npc.caretaker": True}
        assert sm._directed_creature_visibility(sid, actor, ("npc.caretaker",), package) == first
        assert calls == [("npc.caretaker",)]

        with sm._transaction(write=True):
            sm._characters.add_condition(
                sid,
                "npc.caretaker",
                {
                    "condition": "invisible",
                    "source_entity_id": "implied:condition",
                    "scope": "session",
                },
            )
        assert sm._directed_creature_visibility(sid, actor, ("npc.caretaker",), package) == {
            "npc.caretaker": False
        }
        assert calls == [("npc.caretaker",), ("npc.caretaker",)]


def test_failed_sanctuary_save_forgo_keeps_one_rng_and_receipt(tmp_path, context):
    """The pending prefix stays private and a forgo answer adopts it once."""
    sm, sid, package = _warded_attack_world(tmp_path, context)
    with sm:
        before = sm.read_session(sid, package, context=context)
        actor = before.pc_actor_id
        rng_before = sm.read_rng_context(sid, package, context=context)
        rows_before = authority(sm)
        payload = CombatIntentPayload(
            intent_type="attack",
            source_id=actor,
            target_id="npc.caretaker",
            weapon_instance_id=DAGGER,
        )
        attack = TypedCommand(
            sid, "warded.attack", actor, "combat.intent", payload, before.world_version
        )
        pending = sm.submit_command(attack, package, context=context)
        assert pending.status == "pending_choice", pending
        assert pending.pending_choice.allowed_options == ("choose_target", "forgo")
        assert authority(sm) == rows_before
        assert sm.read_rng_context(sid, package, context=context) == rng_before
        assert sm.submit_command(attack, package, context=context) == pending
        pending_rolls = sm.get_command_rolls(sid, attack.command_id, package, context=context)
        (pending_roll,) = pending_rolls["rolls"]
        assert pending_roll["type"] == "save_rolled"
        assert pending_roll["advantage_sources"] == pending_roll["disadvantage_sources"] == []
        assert "sources" not in pending_roll
        answer = TypedCommand(
            sid,
            "warded.forgo",
            actor,
            "choice.respond",
            ChoiceRespondOperationPayload(attack.command_id, "forgo"),
            before.world_version,
        )
        receipt = sm.submit_command(answer, package, context=context)
        assert receipt.status == "committed", receipt
        committed_rolls = sm.get_command_rolls(sid, attack.command_id, package, context=context)
        assert committed_rolls["rolls"] == [
            {**pending_roll, "event_seq": committed_rolls["rolls"][0]["event_seq"]}
        ]
        assert sm.submit_command(answer, package, context=context) == receipt
        assert sm.read_rng_context(sid, package, context=context) != rng_before


def test_duplicate_sanctuary_is_typed_stage103_without_public_instance_ids(
    tmp_path, context, caplog
):
    """A conflicting real fixed roster stops before RNG or candidate publication."""
    sm, sid, package = _warded_attack_world(
        tmp_path, context, ward_instance_id="effect-instance:first-sanctuary"
    )
    with sm:
        ward = next(
            effect
            for effect in sm.read_combat_snapshot(sid, package, context=context).effect_states
            if effect.id == "effect:warded"
        )
        duplicate_id = "effect-instance:second-sanctuary"
        with sm._transaction(write=True):
            sm._characters.effects.add_effect(
                sid,
                ward.model_copy(update={"effect_instance_id": duplicate_id}).model_dump(
                    mode="json"
                ),
            )
        before = sm.read_session(sid, package, context=context)
        rng_before = sm.read_rng_context(sid, package, context=context)
        rows_before = authority(sm)
        command = TypedCommand(
            sid,
            "warded.duplicate.attack",
            before.pc_actor_id,
            "combat.intent",
            CombatIntentPayload(
                intent_type="attack",
                source_id=before.pc_actor_id,
                target_id="npc.caretaker",
                weapon_instance_id=DAGGER,
            ),
            before.world_version,
        )
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "rejected" and receipt.error_code == "attack.stage103_facts"
        assert duplicate_id not in str(receipt)
        assert duplicate_id in caplog.text
        assert sm.read_rng_context(sid, package, context=context) == rng_before
        assert authority(sm) == rows_before


def test_failed_sanctuary_save_retargets_without_reroll(tmp_path, context):
    """A new target uses the fixed save prefix and its own current attack facts."""
    sm, sid, package = _warded_attack_world(tmp_path, context, two_targets=True)
    with sm:
        before = sm.read_session(sid, package, context=context)
        actor = before.pc_actor_id
        attack = TypedCommand(
            sid,
            "warded.retarget.attack",
            actor,
            "combat.intent",
            CombatIntentPayload(
                intent_type="attack",
                source_id=actor,
                target_id="npc.caretaker",
                weapon_instance_id=DAGGER,
            ),
            before.world_version,
        )
        pending = sm.submit_command(attack, package, context=context)
        assert pending.status == "pending_choice", pending
        original_save = sm.get_command_rolls(sid, attack.command_id, package, context=context)[
            "rolls"
        ][0]
        reply = TypedCommand(
            sid,
            "warded.retarget.answer",
            actor,
            "choice.respond",
            ChoiceRespondOperationPayload(attack.command_id, "choose_target", SECOND_TARGET),
            before.world_version,
        )
        receipt = sm.submit_command(reply, package, context=context)
        assert receipt.status == "committed", receipt
        rolls = sm.get_command_rolls(sid, attack.command_id, package, context=context)["rolls"]
        assert [roll["type"] for roll in rolls] == ["save_rolled", "attack_rolled"]
        assert {key: value for key, value in rolls[0].items() if key != "event_seq"} == {
            key: value for key, value in original_save.items() if key != "event_seq"
        }
        assert rolls[1]["target_id"] == SECOND_TARGET
        assert sm.submit_command(reply, package, context=context) == receipt


def test_successful_sanctuary_then_missing_104_discards_save_and_rng(
    tmp_path, context, monkeypatch
):
    """A later fact failure cannot publish a successful pre-roll save prefix."""
    sm, sid, package = _warded_attack_world(tmp_path, context, rng_seed=5)
    with sm:
        before = sm.read_session(sid, package, context=context)
        actor = before.pc_actor_id
        rng_before = sm.read_rng_context(sid, package, context=context)
        rows_before = authority(sm)

        def missing(*_args):
            raise AttackStageFactError("104", "required attack roll facts remain unavailable")

        monkeypatch.setattr(sm._rules, "with_attack_resolution_facts", missing)
        attack = TypedCommand(
            sid,
            "warded.save.then.missing",
            actor,
            "combat.intent",
            CombatIntentPayload(
                intent_type="attack",
                source_id=actor,
                target_id="npc.caretaker",
                weapon_instance_id=DAGGER,
            ),
            before.world_version,
        )
        receipt = sm.submit_command(attack, package, context=context)
        assert receipt.status == "rejected", receipt
        assert receipt.error_code == "attack.stage104_facts"
        assert authority(sm) == rows_before
        assert sm.read_rng_context(sid, package, context=context) == rng_before
        assert sm.get_command_rolls(sid, attack.command_id, package, context=context)["rolls"] == []


def test_empty_position_attack_is_paid_miss_without_entity_disclosure(tmp_path, context):
    """An authorized guessed cell can miss while concealing occupant identity."""
    sm, sid, package = _warded_attack_world(tmp_path, context, warded=False)
    with sm:
        before = sm.read_session(sid, package, context=context)
        actor = before.pc_actor_id
        before_snapshot = sm.read_combat_snapshot(sid, package, context=context)
        rng_before = sm.read_rng_context(sid, package, context=context)
        payload = CombatIntentPayload(
            intent_type="attack",
            source_id=actor,
            target_cell="0,1",
            weapon_instance_id=DAGGER,
        )
        preview = sm.query_action_availability(sid, actor, payload, package, context=context)
        assert preview.status == "available", preview
        assert preview.hit_preview.status == "unknown"
        assert sm.read_rng_context(sid, package, context=context) == rng_before
        attack = TypedCommand(
            sid, "empty.aim", actor, "combat.intent", payload, before.world_version
        )
        receipt = sm.submit_command(attack, package, context=context)
        assert receipt.status == "committed", receipt
        assert sm.get_command_rolls(sid, attack.command_id, package, context=context)["rolls"] == []
        misses = [
            event.payload["engine_event"]
            for event in sm.read_events(sid, package, context=context)
            if event.source_command_id == attack.command_id
            and event.payload.get("engine_event", {}).get("type") == "attack_missed_position"
        ]
        assert len(misses) == 1
        assert misses[0]["target_cell"] == "0,1"
        assert misses[0]["roll_detail"] is None
        assert misses[0]["natural"] is None
        after_snapshot = sm.read_combat_snapshot(sid, package, context=context)
        before_actor = next(a for a in before_snapshot.character_states if a.entity_id == actor)
        after_actor = next(a for a in after_snapshot.character_states if a.entity_id == actor)
        assert after_actor.attack_rolls_made_this_turn == before_actor.attack_rolls_made_this_turn
        assert not after_actor.action_available
        assert sm.submit_command(attack, package, context=context) == receipt
        assert sm.read_rng_context(sid, package, context=context) == rng_before


def test_faerie_outline_source_is_used_by_public_attack(tmp_path, context):
    """An applied World outline supplies the same source to preview and attack."""
    sm, sid, package = _warded_attack_world(tmp_path, context, warded=False, outlined=True)
    with sm:
        before = sm.read_session(sid, package, context=context)
        actor = before.pc_actor_id
        payload = CombatIntentPayload(
            intent_type="attack",
            source_id=actor,
            target_id="npc.caretaker",
            weapon_instance_id=DAGGER,
        )
        privileged = replace(context, can_preview_attack_mechanics=True)
        preview = sm.query_action_availability(sid, actor, payload, package, context=privileged)
        assert preview.hit_preview.status == "known", preview
        assert preview.hit_preview.mode == "advantage"
        assert "effect" in preview.hit_preview.advantage_reasons
        command = TypedCommand(
            sid, "outlined.attack", actor, "combat.intent", payload, before.world_version
        )
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "committed", receipt
        attack = next(
            event.payload["engine_event"]
            for event in sm.read_events(sid, package, context=context)
            if event.source_command_id == command.command_id
            and event.payload.get("engine_event", {}).get("type") == "attack_rolled"
        )
        assert attack["advantage"] == "advantage"
        assert attack["visual_effect_instances"] == [["visual:fixture-faerie", "outlined"]]


def test_npc_cell_aim_checks_actual_warded_occupant_before_attack_roll(tmp_path, context):
    """The stat-block Shield hook cannot bypass the ward on a cell occupant."""
    sm, sid, package = _warded_attack_world(tmp_path, context, warded=False)
    with sm:
        opening = sm.read_combat_snapshot(sid, package, context=context)
        pc = sm.read_session(sid, package, context=context).pc_actor_id
        owner = next(a for a in opening.character_states if a.entity_id == pc)
        if opening.combat_state.initiative_ids[opening.combat_state.current_turn_index] == pc:
            pass_command = TypedCommand(
                sid,
                "npc.cell.ward.pass",
                pc,
                "combat.intent",
                CombatIntentPayload(intent_type="pass"),
                opening.world_version,
            )
            passed = sm.submit_command(pass_command, package, context=context)
            assert passed.status == "committed", passed
        ward = sanctuary_application(combatant(owner), pc, "wis", sm._rules.loader)
        with sm._transaction(write=True):
            sm._characters.effects.add_effect(sid, ward.model_dump(mode="json"))
        before = sm.read_combat_snapshot(sid, package, context=context)
        attack = TypedCommand(
            sid,
            "npc.cell.ward.attack",
            "npc.caretaker",
            "combat.intent",
            CombatIntentPayload(
                intent_type="attack",
                target_cell=before.combat_state.actor_zone[pc],
                stat_block_action_id="scimitar",
            ),
            before.world_version,
        )
        receipt = sm.submit_command(attack, package, context=context)
        assert receipt.status in {"committed", "pending_choice"}, receipt
        rolls = sm.get_command_rolls(sid, attack.command_id, package, context=context)["rolls"]
        assert [entry["type"] for entry in rolls][0] == "save_rolled"


def test_npc_attack_can_target_same_side_combatant(tmp_path, context):
    """The real submit path accepts an adjacent living creature on the same side."""
    sm, sid, package = _warded_attack_world(
        tmp_path, context, warded=False, two_targets=True, second_cell="2,1"
    )
    with sm:
        opening = sm.read_combat_snapshot(sid, package, context=context)
        pc = sm.read_session(sid, package, context=context).pc_actor_id
        if opening.combat_state.initiative_ids[opening.combat_state.current_turn_index] == pc:
            passed = sm.submit_command(
                TypedCommand(
                    sid,
                    "same.side.pass",
                    pc,
                    "combat.intent",
                    CombatIntentPayload(intent_type="pass"),
                    opening.world_version,
                ),
                package,
                context=context,
            )
            assert passed.status == "committed", passed
        before = sm.read_combat_snapshot(sid, package, context=context)
        assert {"npc.caretaker", SECOND_TARGET} <= set(before.combat_state.encounter_ids)
        attack = TypedCommand(
            sid,
            "same.side.attack",
            "npc.caretaker",
            "combat.intent",
            CombatIntentPayload(
                intent_type="attack", target_id=SECOND_TARGET, stat_block_action_id="scimitar"
            ),
            before.world_version,
        )
        receipt = sm.submit_command(attack, package, context=context)
        assert receipt.status == "committed", receipt
        rolls = sm.get_command_rolls(sid, attack.command_id, package, context=context)["rolls"]
        assert len(rolls) == 1
        assert rolls[0]["target_id"] == SECOND_TARGET

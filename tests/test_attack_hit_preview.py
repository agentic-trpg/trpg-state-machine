"""Public authorization and read-only hit preview for current combat attacks."""

from dataclasses import replace

import pytest
from dnd5e_engine.evaluation_contracts import CombatIntentPayload
from dnd5e_engine.evaluation_ruleset import get_default_ruleset, ruleset_binding
from dnd5e_srd_data import MemoryAssetLoader
from dnd_support import initialize
from item_support import DAGGER, item_loader
from spatial_support import create
from test_container_admission import authority
from test_equipment_instance_bindings import combat_equipment_data

from trpg_state_machine import StateMachine, StateMachineError, TypedCommand
from trpg_state_machine.package import _validate


@pytest.mark.parametrize(
    "target_prone,target_dodging,heavy_weapon,expected_mode,expected_fraction,advantage,disadvantage",
    [
        (False, False, False, "normal", (3, 5), (), ()),
        (True, False, False, "advantage", (21, 25), ("target:Prone",), ()),
        (False, True, False, "disadvantage", (9, 25), (), ("dodge",)),
        (True, True, False, "normal", (3, 5), ("target:Prone",), ("dodge",)),
        (False, False, True, "disadvantage", (4, 25), (), ("weapon:Heavy",)),
    ],
)
def test_preview_requires_trusted_mechanics_grant_and_submit_revalidates(
    tmp_path,
    context,
    target_prone,
    target_dodging,
    heavy_weapon,
    expected_mode,
    expected_fraction,
    advantage,
    disadvantage,
):
    data = combat_equipment_data(version="engine-snapshot/20")
    old_loader = item_loader()
    canonical = get_default_ruleset()
    loader = MemoryAssetLoader(
        items=[old_loader.get_item(slug) for slug in old_loader.list_slugs("items")]
        + ([canonical.get_item("greatsword")] if heavy_weapon else []),
        monsters=[old_loader.get_monster(slug) for slug in old_loader.list_slugs("monsters")],
        conditions=[canonical.get_condition("prone")],
    )
    data["manifest"]["ruleset_binding"] = ruleset_binding(loader).model_dump(mode="json")
    if heavy_weapon:
        next(transfer for transfer in data["item_transfers"] if transfer["instance_id"] == DAGGER)[
            "item_slug"
        ] = "greatsword"
        inventory = data["pc_templates"][0]["character"]["inventory"]
        inventory[inventory.index("rapier")] = "greatsword"
    for foundation in data["rule_bindings"].values():
        target = next(
            actor
            for actor in foundation["snapshot"]["character_states"]
            if actor["entity_id"] == "npc.caretaker"
        )
        target["ac"] = 15
        target["dodging"] = target_dodging
        if heavy_weapon:
            attacker = foundation["snapshot"]["character_states"][0]
            attacker.update(
                strength=10,
                weapon_in_hands="greatsword",
                weapon_grip="two_handed",
                shield_equipped=False,
                equipped_shield_instance_id=None,
                other_hand_occupied=False,
            )
            attacker["carried_item_slugs"][attacker["carried_item_slugs"].index("rapier")] = (
                "greatsword"
            )
            next(
                item
                for item in foundation["snapshot"]["inventory_state"]["entries"]
                if item["instance_id"] == DAGGER
            )["item_slug"] = "greatsword"
    package = _validate(data)
    with StateMachine(tmp_path / "combat.db", dnd_loader=loader) as sm:
        sid = create(sm, package, context)
        assert initialize(sm, sid, package, context).status == "committed"
        if target_prone:
            with sm._transaction(write=True):
                sm._characters.add_condition(
                    sid,
                    "npc.caretaker",
                    {
                        "condition": "prone",
                        "source_entity_id": "implied:event",
                        "scope": "combat",
                        "duration_rounds": None,
                        "save_dc": None,
                        "applied_round": 0,
                        "exhaustion_level": 1,
                        "source_effect_id": None,
                    },
                )
        session = sm.read_session(sid, package, context=context)
        actor = session.pc_actor_id
        fixed = sm.read_combat_snapshot(sid, package, context=context)
        attacker_state = next(a for a in fixed.character_states if a.entity_id == actor)
        target_state = next(a for a in fixed.character_states if a.entity_id == "npc.caretaker")
        assert (attacker_state.dexterity, attacker_state.proficiency_bonus_override) == (18, 2)
        assert attacker_state.attack_bonus is None  # Dex +4 and proficiency +2.
        assert target_state.ac == 15
        payload = CombatIntentPayload(
            intent_type="attack",
            source_id=actor,
            target_id="npc.caretaker",
            weapon_instance_id=DAGGER,
            two_handed=heavy_weapon,
        )
        before_rows = authority(sm)
        before_rng = sm.read_rng_context(sid, package, context=context)
        hidden = sm.query_action_availability(sid, actor, payload, package, context=context)
        assert hidden.status == "available", hidden.reason
        assert hidden.hit_preview.status == "unknown"
        with pytest.raises(StateMachineError):
            sm.query_action_availability(
                sid,
                actor,
                payload,
                package,
                context=replace(
                    context, principal_id="intruder", can_preview_attack_mechanics=True
                ),
            )
        privileged = replace(context, can_preview_attack_mechanics=True)
        visible = sm.query_action_availability(sid, actor, payload, package, context=privileged)
        assert visible.status == "available"
        assert visible.hit_preview.status == "known", visible
        assert visible.hit_preview.mode == expected_mode
        assert visible.hit_preview.advantage_reasons == advantage
        assert visible.hit_preview.disadvantage_reasons == disadvantage
        assert (
            visible.hit_preview.probability_numerator,
            visible.hit_preview.probability_denominator,
        ) == expected_fraction
        assert visible.snapshot_world_version == session.world_version
        assert authority(sm) == before_rows
        assert sm.read_rng_context(sid, package, context=context) == before_rng
        command = TypedCommand(
            sid, "preview.followup", actor, "combat.intent", payload, session.world_version
        )
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "committed"
        attack = next(
            event.payload["engine_event"]
            for event in sm.read_events(sid, package, context=context)
            if event.source_command_id == command.command_id
            and event.payload.get("engine_event", {}).get("type") == "attack_rolled"
        )
        assert attack["advantage"] == visible.hit_preview.mode
        assert tuple(attack["advantage_sources"]) == visible.hit_preview.advantage_reasons
        assert tuple(attack["disadvantage_sources"]) == visible.hit_preview.disadvantage_reasons
        if heavy_weapon:
            (reported,) = sm.get_command_rolls(sid, command.command_id, package, context=context)[
                "rolls"
            ]
            expected_rng = before_rng.state.restore()
            faces = [expected_rng.randint(1, 20) for _ in range(2)]
            assert attack["roll_detail"]["d20"]["faces"] == faces
            assert attack["natural"] == min(faces)
            assert reported["disadvantage_sources"] == ["weapon:Heavy"]
            assert "sources" not in attack and "sources" not in reported
            assert reported["roll_detail"] == attack["roll_detail"]
            assert sm.submit_command(command, package, context=context) == receipt
        no_budget = sm.query_action_availability(sid, actor, payload, package, context=privileged)
        assert no_budget.status == "unavailable"
        assert no_budget.hit_preview.status == "unknown"

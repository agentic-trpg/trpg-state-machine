import sqlite3
from copy import deepcopy
from dataclasses import replace

import pytest
from dnd5e_engine.evaluation_contracts import CombatIntentPayload
from dnd5e_engine.types.conditions import ActiveCondition
from dnd_support import NPC, WEAPON, pass_turn
from spatial_support import spatial_data
from test_dnd_runtime import attack, authority, setup

from trpg_state_machine import SetSceneFlag, StateMachine, StateMachineError, TypedCommand
from trpg_state_machine import rules_adapter as rules_adapter_module


def npc_command(sm, sid, package, context, *, action="scimitar", key="attack.npc"):
    s = sm.read_session(sid, package, context=context)
    payload = (
        CombatIntentPayload(
            intent_type="attack",
            source_id=NPC,
            stat_block_action_id=action,
            target_id=s.pc_actor_id,
        )
        if action
        else CombatIntentPayload(
            intent_type="attack", source_id=NPC, weapon_id=WEAPON, target_id=s.pc_actor_id
        )
    )
    return TypedCommand(sid, key, NPC, "combat.intent", payload, s.world_version)


@pytest.mark.parametrize("adjacent", [True, False])
def test_stat_block_ranged_attack_observes_nearby_enemy(tmp_path, package_data, context, adjacent):
    """A Bandit's crossbow suffers close-combat disadvantage only nearby."""

    package_data = spatial_data(package_data)
    package_data["scenes"][0]["objects"] = [
        obj
        for obj in package_data["scenes"][0]["objects"]
        if obj["object_id"] not in {"object.crate", "object.stool"}
    ]
    package_data["actors"][0]["initial_cell"] = "0,0"
    package_data["pc_templates"][0]["initial_cell"] = "1,0" if adjacent else "2,0"
    scene_grid = deepcopy(package_data["scenes"][0]["grid"])

    def place_target(foundation):
        foundation["snapshot"]["scene_state"]["grid"] = scene_grid
        foundation["snapshot"]["combat_state"]["actor_zone"].update(
            {NPC: "0,0", "pc_template.observer": "1,0" if adjacent else "2,0"}
        )
        foundation["snapshot"]["combat_state"].update(
            current_turn_index=1, turn_serial=2, monster_turn_start_done=[2, NPC]
        )

    sm, sid, package, assets = setup(tmp_path, package_data, context, place_target)
    with sm:
        command = npc_command(sm, sid, package, context, action="light-crossbow")
        before_rng = sm.read_rng_context(sid, package, context=context)
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "committed", receipt
        attacks = [
            e.payload["engine_event"]
            for e in sm.read_events(sid, package, context=context)
            if e.event_type == "combat.engine_event"
            and e.payload["engine_event"]["type"] == "attack_rolled"
        ]
        assert len(attacks) == 1
        assert attacks[0]["advantage"] == ("disadvantage" if adjacent else "normal")
        assert attacks[0]["disadvantage_sources"] == (["ranged_in_melee"] if adjacent else [])
        expected = before_rng.state.restore()
        faces = [expected.randint(1, 20) for _ in range(2 if adjacent else 1)]
        kept = min(faces) if adjacent else faces[0]
        assert attacks[0]["roll_detail"]["d20"] == {
            "faces": faces,
            "kept_index": faces.index(kept),
            "origin": "rng",
        }
        assert attacks[0]["natural"] == kept
        assert attacks[0]["roll_detail"]["modifiers"] == []
        projected = sm.get_command_rolls(sid, command.command_id, package, context=context)
        (public_roll,) = projected["rolls"]
        assert public_roll["roll_detail"] == attacks[0]["roll_detail"]
        assert public_roll["advantage_sources"] == attacks[0]["advantage_sources"]
        assert public_roll["disadvantage_sources"] == attacks[0]["disadvantage_sources"]
        with pytest.raises(StateMachineError, match="control grant"):
            sm.get_command_rolls(
                sid,
                command.command_id,
                package,
                context=replace(context, controlled_npc_ids=()),
            )
        saved = authority(sm, sid)
        assert sm.submit_command(command, package, context=context) == receipt
        assert authority(sm, sid) == saved
    with StateMachine(tmp_path / "dnd.db", dnd_loader=assets) as reopened:
        assert (
            reopened.get_command_receipt(sid, command.command_id, package, context=context)
            == receipt
        )
        assert reopened.submit_command(command, package, context=context) == receipt
        assert authority(reopened, sid) == saved
        assert (
            reopened.get_command_rolls(sid, command.command_id, package, context=context)
            == projected
        )
    with sqlite3.connect(tmp_path / "dnd.db") as conn:
        conn.execute(
            "UPDATE events SET payload_json="
            "json_remove(payload_json, '$.engine_event.roll_detail') "
            "WHERE session_id=? AND event_seq=?",
            (sid, public_roll["event_seq"]),
        )
    with StateMachine(tmp_path / "dnd.db", dnd_loader=assets) as older:
        (legacy,) = older.get_command_rolls(sid, command.command_id, package, context=context)[
            "rolls"
        ]
        assert legacy["roll_detail"] is None
        assert legacy["natural"] == kept
        assert legacy["advantage"] == attacks[0]["advantage"]


@pytest.mark.parametrize("distance_ft", [80, 85, 320, 325])
def test_npc_crossbow_two_band_preview_submit_and_replay(
    tmp_path, package_data, context, monkeypatch, distance_ft
):
    """A stat-block crossbow uses its typed embedded item's long band."""
    import test_dnd_runtime
    from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader
    from dnd_support import loader as base_loader

    bundled = BundledAssetLoader()
    base = base_loader()
    assets = MemoryAssetLoader(
        items=[base.get_weapon(WEAPON), bundled.get_weapon("light-crossbow")],
        monsters=[bundled.get_monster("bandit")],
    )
    monkeypatch.setattr(test_dnd_runtime, "loader", lambda: assets)
    package_data = spatial_data(package_data)
    package_data["scenes"][0]["objects"] = [
        obj
        for obj in package_data["scenes"][0]["objects"]
        if obj["object_id"] not in {"object.crate", "object.stool"}
    ]
    package_data["scenes"][0]["grid"]["width"] = 70
    package_data["actors"][0]["initial_cell"] = "0,0"
    package_data["pc_templates"][0]["initial_cell"] = f"{distance_ft // 5},0"

    def place_target(foundation):
        snapshot = foundation["snapshot"]
        snapshot["snapshot_schema_version"] = "engine-snapshot/20"
        for actor in snapshot["character_states"]:
            actor.pop("spells_known", None)
            if actor["entity_id"] == "pc_template.observer":
                actor["held_weapon_instance_id"] = "inventory.lantern_blade"
        snapshot["scene_state"]["grid"] = deepcopy(package_data["scenes"][0]["grid"])
        snapshot["combat_state"]["actor_zone"].update(
            {NPC: "0,0", "pc_template.observer": f"{distance_ft // 5},0"}
        )
        snapshot["combat_state"].update(
            current_turn_index=1, turn_serial=2, monster_turn_start_done=[2, NPC]
        )

    sm, sid, package, _ = setup(tmp_path, package_data, context, place_target)
    privileged = replace(context, can_preview_attack_mechanics=True)
    with sm:
        command = npc_command(sm, sid, package, context, action="light-crossbow")
        before = authority(sm, sid)
        before_rng = sm.read_rng_context(sid, package, context=context)
        before_snapshot = sm.read_combat_snapshot(sid, package, context=context)
        preview = sm.query_action_availability(
            sid, NPC, command.payload, package, context=privileged
        )
        assert authority(sm, sid) == before
        assert sm.read_rng_context(sid, package, context=context) == before_rng
        receipt = sm.submit_command(command, package, context=context)
        if distance_ft > 320:
            assert preview.status == "unavailable"
            assert receipt.status == "rejected"
            assert receipt.error_code == "out_of_range"
            assert sm.read_combat_snapshot(sid, package, context=context) == before_snapshot
            assert sm.read_rng_context(sid, package, context=context) == before_rng
            assert (
                sm.get_command_rolls(sid, command.command_id, package, context=context)["rolls"]
                == []
            )
        else:
            expected_mode = "normal" if distance_ft <= 80 else "disadvantage"
            assert preview.status == "available"
            assert preview.hit_preview.status == "known"
            assert preview.hit_preview.mode == expected_mode
            assert ("range:long" in preview.hit_preview.disadvantage_reasons) == (distance_ft > 80)
            assert receipt.status == "committed", receipt
            (roll,) = sm.get_command_rolls(sid, command.command_id, package, context=context)[
                "rolls"
            ]
            assert roll["advantage"] == expected_mode
            assert ("range:long" in roll["disadvantage_sources"]) == (distance_ft > 80)
            expected_rng = before_rng.state.restore()
            faces = [expected_rng.randint(1, 20) for _ in range(1 if distance_ft <= 80 else 2)]
            assert roll["roll_detail"]["d20"]["faces"] == faces
            assert roll["roll_detail"]["d20"]["kept_index"] == (
                faces.index(min(faces)) if distance_ft > 80 else 0
            )
            saved = authority(sm, sid)
            assert sm.submit_command(command, package, context=context) == receipt
            assert authority(sm, sid) == saved
    with StateMachine(tmp_path / "dnd.db", dnd_loader=assets) as reopened:
        assert reopened.submit_command(command, package, context=context) == receipt


def test_controlled_npc_can_attack_empty_position_without_disclosing_target(
    tmp_path, package_data, context, monkeypatch
):
    """A normally controlled NPC pays for a legal guessed cell through public submit."""
    import test_dnd_runtime
    from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader
    from dnd_support import loader as base_loader

    bundled = BundledAssetLoader()
    base = base_loader()
    assets = MemoryAssetLoader(
        items=[base.get_weapon(WEAPON), bundled.get_weapon("light-crossbow")],
        monsters=[bundled.get_monster("bandit")],
    )
    monkeypatch.setattr(test_dnd_runtime, "loader", lambda: assets)
    package_data = spatial_data(package_data)
    package_data["scenes"][0]["objects"] = [
        obj
        for obj in package_data["scenes"][0]["objects"]
        if obj["object_id"] not in {"object.crate", "object.stool"}
    ]
    package_data["actors"][0]["initial_cell"] = "0,0"
    package_data["pc_templates"][0]["initial_cell"] = "4,0"

    def npc_turn(foundation):
        snapshot = foundation["snapshot"]
        snapshot["snapshot_schema_version"] = "engine-snapshot/20"
        for actor in snapshot["character_states"]:
            actor.pop("spells_known", None)
            if actor["entity_id"] == "pc_template.observer":
                actor["held_weapon_instance_id"] = "inventory.lantern_blade"
        snapshot["scene_state"]["grid"] = deepcopy(package_data["scenes"][0]["grid"])
        snapshot["combat_state"]["actor_zone"].update({NPC: "0,0", "pc_template.observer": "4,0"})
        snapshot["combat_state"].update(
            current_turn_index=1, turn_serial=2, monster_turn_start_done=[2, NPC]
        )

    sm, sid, package, _ = setup(tmp_path, package_data, context, npc_turn)
    with sm:
        base_command = npc_command(sm, sid, package, context, action="light-crossbow")
        empty = replace(
            base_command,
            command_id="npc.guessed.empty",
            payload=base_command.payload.model_copy(
                update={"target_id": None, "target_cell": "1,0"}
            ),
        )
        before = sm.read_combat_snapshot(sid, package, context=context)
        rng_before = sm.read_rng_context(sid, package, context=context)
        invalid = replace(
            empty,
            command_id="npc.guessed.invalid",
            payload=empty.payload.model_copy(update={"target_cell": "9,0"}),
        )
        denied = sm.submit_command(invalid, package, context=context)
        assert denied.status == "rejected", denied
        assert denied.error_code == "target_cell_invalid"
        assert (
            sm.get_command_rolls(sid, invalid.command_id, package, context=context)["rolls"] == []
        )
        assert sm.read_combat_snapshot(sid, package, context=context) == before
        assert sm.read_rng_context(sid, package, context=context) == rng_before
        revoked = replace(context, controlled_npc_ids=())
        with pytest.raises(StateMachineError):
            sm.submit_command(empty, package, context=revoked)
        with pytest.raises(StateMachineError):
            sm.query_action_availability(sid, NPC, empty.payload, package, context=revoked)
        assert sm.get_command_receipt(sid, empty.command_id, package, context=context) is None
        preview = sm.query_action_availability(sid, NPC, empty.payload, package, context=context)
        assert preview.status == "available", preview
        assert preview.hit_preview.status == "unknown"
        assert sm.read_rng_context(sid, package, context=context) == rng_before
        receipt = sm.submit_command(empty, package, context=context)
        assert receipt.status == "committed", receipt
        assert sm.get_command_rolls(sid, empty.command_id, package, context=context)["rolls"] == []
        events = [
            event.payload["engine_event"]
            for event in sm.read_events(sid, package, context=context)
            if event.source_command_id == empty.command_id and "engine_event" in event.payload
        ]
        (miss,) = [event for event in events if event["type"] == "attack_missed_position"]
        assert miss["target_cell"] == "1,0" and "target_id" not in miss
        assert not any(event["type"] == "damage_applied" for event in events)
        after = sm.read_combat_snapshot(sid, package, context=context)
        npc_before = next(actor for actor in before.character_states if actor.entity_id == NPC)
        npc_after = next(actor for actor in after.character_states if actor.entity_id == NPC)
        assert npc_before.action_available and not npc_after.action_available
        assert npc_after.action_taken_this_turn
        assert npc_after.attack_rolls_made_this_turn == npc_before.attack_rolls_made_this_turn
        assert next(
            actor.hp_current for actor in after.character_states if actor.entity_id != NPC
        ) == next(actor.hp_current for actor in before.character_states if actor.entity_id != NPC)
        assert sm.submit_command(empty, package, context=context) == receipt
        assert sm.read_rng_context(sid, package, context=context) == rng_before
    with StateMachine(tmp_path / "dnd.db", dnd_loader=assets) as reopened:
        assert reopened.submit_command(empty, package, context=context) == receipt


@pytest.mark.parametrize(
    "weapon_slug,distance_ft,expected_status,expected_mode",
    [
        ("item.training_bow", 85, "committed", "disadvantage"),
        ("item.training_bow", 325, "rejected", None),
        (WEAPON, 5, "committed", "normal"),
        (WEAPON, 10, "rejected", None),
    ],
)
def test_held_weapon_range_and_single_range_contrast(
    tmp_path,
    package_data,
    context,
    monkeypatch,
    weapon_slug,
    distance_ft,
    expected_status,
    expected_mode,
):
    """Held two-band weapons retain their own resolver and single-range reach stays fixed."""
    import test_dnd_runtime
    from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader
    from dnd5e_srd_data.schema.common import Range
    from dnd_support import loader as base_loader

    bundled = BundledAssetLoader()
    base = base_loader()
    training_bow = base.get_weapon(WEAPON).model_copy(
        update={
            "slug": "item.training_bow",
            "weapon_category": "simple_ranged",
            "range": Range(kind="ranged", value=80, long=320, units="ft"),
        }
    )
    assets = MemoryAssetLoader(
        items=[base.get_weapon(WEAPON), training_bow],
        monsters=[bundled.get_monster("bandit")],
    )
    monkeypatch.setattr(test_dnd_runtime, "loader", lambda: assets)

    def equip_and_place(foundation):
        snapshot = foundation["snapshot"]
        snapshot["scene_state"]["grid"]["width"] = 70
        snapshot["combat_state"]["actor_zone"].update(
            {NPC: "0,0", "pc_template.observer": f"{distance_ft // 5},0"}
        )
        snapshot["combat_state"].update(
            current_turn_index=1, turn_serial=2, monster_turn_start_done=[2, NPC]
        )
        npc = snapshot["character_states"][1]
        npc.update(
            carried_item_slugs=[weapon_slug],
            weapon_in_hands=weapon_slug,
            weapon_grip="one_handed",
        )
        snapshot["inventory_state"]["entries"].append(
            {
                "instance_id": "inventory.npc.weapon",
                "owner_id": NPC,
                "item_slug": weapon_slug,
                "quantity": 1,
                "charges_remaining_per_unit": 0,
                "accessible": True,
            }
        )

    sm, sid, package, _ = setup(tmp_path, package_data, context, equip_and_place)
    with sm:
        session = sm.read_session(sid, package, context=context)
        payload = CombatIntentPayload(
            intent_type="attack",
            source_id=NPC,
            weapon_id=weapon_slug,
            target_id=session.pc_actor_id,
        )
        command = TypedCommand(
            sid, "held.range", NPC, "combat.intent", payload, session.world_version
        )
        before_rng = sm.read_rng_context(sid, package, context=context)
        query = sm.query_action_availability(sid, NPC, payload, package, context=context)
        assert query.status == ("available" if expected_status == "committed" else "unavailable"), (
            query.status,
            query.reason.code,
        )
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == expected_status, receipt
        if expected_mode is None:
            assert sm.read_rng_context(sid, package, context=context) == before_rng
        else:
            (roll,) = sm.get_command_rolls(sid, command.command_id, package, context=context)[
                "rolls"
            ]
            assert roll["advantage"] == expected_mode
            assert ("range:long" in roll["disadvantage_sources"]) == (distance_ft == 85)


@pytest.mark.parametrize("visible", [True, False, None])
@pytest.mark.parametrize("remote_count", [0, 3])
def test_public_frightened_attack_uses_exact_source_sight(
    tmp_path, package_data, context, monkeypatch, visible, remote_count
):
    """The public attack reads a distinct fear source and rejects missing sight."""
    import test_dnd_runtime
    from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader

    bundled = BundledAssetLoader()
    base = test_dnd_runtime.loader()
    assets = MemoryAssetLoader(
        items=list(base._items.values()),
        monsters=list(base._monsters.values()),
        conditions=[bundled.get_condition(slug) for slug in ("frightened", "invisible")],
    )
    monkeypatch.setattr(test_dnd_runtime, "loader", lambda: assets)
    data = spatial_data(package_data)
    data["scenes"][0]["objects"] = [
        obj
        for obj in data["scenes"][0]["objects"]
        if obj["object_id"] not in {"object.crate", "object.stool"}
    ]
    data["pc_templates"][0]["initial_cell"] = "0,0"
    data["actors"][0]["initial_cell"] = "1,0"
    source = "npc.fear_source"
    bystander = deepcopy(data["actors"][0])
    bystander.update(actor_id=source, initial_cell="2,0")
    data["actors"].append(bystander)
    data["scenes"][0]["actor_ids"].append(source)
    for index in range(remote_count):
        remote_id = f"npc.remote_{index}"
        remote = deepcopy(data["actors"][1])
        remote.update(actor_id=remote_id, initial_cell=f"0,{index}")
        data["actors"].append(remote)
        data["scenes"][1]["actor_ids"].append(remote_id)
    scene_grid = deepcopy(data["scenes"][0]["grid"])

    def place(foundation):
        foundation["snapshot"]["scene_state"]["grid"] = scene_grid
        snapshot = foundation["snapshot"]
        combat = snapshot["combat_state"]
        combat["actor_zone"].update({"pc_template.observer": "0,0", NPC: "1,0", source: "2,0"})
        combat["initiative_ids"].append(source)
        combat["encounter_ids"].append(source)
        combat["movement_ledgers"][source] = deepcopy(combat["movement_ledgers"][NPC])
        combat["monster_slug_by_entity"][source] = "bandit"
        combat["xp_value_by_entity"][source] = 0
        participant = deepcopy(snapshot["character_states"][1])
        participant.update(entity_id=source, name="Fear source", initiative=0)
        snapshot["character_states"].append(participant)

    sm, sid, package, _ = setup(tmp_path, data, context, place)
    with sm:
        sight_reads = []
        read_sight = rules_adapter_module.read_creature_sight

        def record_sight(world, session_id, observer, source_ids, bound_package):
            source_ids = tuple(source_ids)
            sight_reads.append((observer, source_ids))
            return read_sight(world, session_id, observer, source_ids, bound_package)

        monkeypatch.setattr(rules_adapter_module, "read_creature_sight", record_sight)
        actor = sm.read_session(sid, package, context=context).pc_actor_id
        with sm._store.transaction(write=True):
            sm._characters.add_condition(
                sid,
                actor,
                ActiveCondition(
                    condition="frightened",
                    source_entity_id=source if visible is not None else "npc.missing_source",
                    scope="combat",
                ),
            )
            if visible is False:
                sm._characters.add_condition(
                    sid,
                    source,
                    ActiveCondition(
                        condition="invisible", source_entity_id="implied:event", scope="session"
                    ),
                )
        command = attack(sm, sid, package, context)
        before_rng = sm.read_rng_context(sid, package, context=context)
        before_combat = sm.read_combat_snapshot(sid, package, context=context)
        receipt = sm.submit_command(command, package, context=context)
        assert sight_reads == (
            [] if visible is False else [(actor, (source if visible else "npc.missing_source",))]
        )
        if visible is not True:
            assert sm.read_combat_snapshot(sid, package, context=context) == before_combat
        if visible is False:
            # The public ordinary-attack profile still rejects Invisible on a
            # combatant before resolving this otherwise known false sight pair.
            assert receipt.status == "rejected"
            assert receipt.error_code == "snapshot.capability"
            assert sm.read_rng_context(sid, package, context=context) == before_rng
        elif visible is None:
            assert receipt.status == "rejected"
            assert receipt.error_code == "attack.sight"
            assert sm.read_rng_context(sid, package, context=context) == before_rng
        else:
            assert receipt.status == "committed", receipt
            (roll,) = sm.get_command_rolls(sid, command.command_id, package, context=context)[
                "rolls"
            ]
            assert roll["advantage"] == "disadvantage"
            assert "attacker:Frightened" in roll["disadvantage_sources"]
            assert sm.submit_command(command, package, context=context) == receipt
            pass_turn(sm, sid, package, context, command_id="fear.pass")
            counter = npc_command(sm, sid, package, context, action="scimitar", key="fear.counter")
            assert sm.submit_command(counter, package, context=context).status == "committed"
            after_handoff = sm.read_combat_snapshot(sid, package, context=context)
            original = next(a for a in after_handoff.character_states if a.entity_id == actor)
            assert any(
                condition.condition == "frightened" and condition.source_entity_id == source
                for condition in original.conditions
            )


@pytest.mark.parametrize("action", [None, "scimitar", "light-crossbow"])
def test_pc_and_npc_share_real_attack_commit_and_replay(tmp_path, package_data, context, action):
    if action == "light-crossbow":
        # The adjacent PC needs an actual World position for the Bandit's sight fact.
        package_data = spatial_data(package_data)
        package_data["scenes"][0]["objects"] = [
            obj
            for obj in package_data["scenes"][0]["objects"]
            if obj["object_id"] not in {"object.crate", "object.stool"}
        ]
        package_data["pc_templates"][0]["initial_cell"] = "0,0"
        package_data["actors"][0]["initial_cell"] = "1,0"

    def equip_weapon(foundation):
        if action == "light-crossbow":
            foundation["snapshot"]["scene_state"]["grid"] = package_data["scenes"][0]["grid"]
        if action is None:
            npc = foundation["snapshot"]["character_states"][1]
            npc.update(
                carried_item_slugs=[WEAPON], weapon_in_hands=WEAPON, weapon_grip="one_handed"
            )
            foundation["snapshot"]["inventory_state"]["entries"].append(
                {
                    "instance_id": "inventory.npc.lantern",
                    "owner_id": NPC,
                    "item_slug": WEAPON,
                    "quantity": 1,
                    "charges_remaining_per_unit": 0,
                    "accessible": True,
                }
            )

    sm, sid, package, assets = setup(tmp_path, package_data, context, equip_weapon)
    with sm:
        pc_command = attack(sm, sid, package, context)
        pc_rng = sm.read_rng_context(sid, package, context=context).state.restore()
        pc_face = pc_rng.randint(1, 20)
        assert sm.submit_command(pc_command, package, context=context).status == "committed"
        (pc_roll,) = sm.get_command_rolls(sid, pc_command.command_id, package, context=context)[
            "rolls"
        ]
        assert pc_roll["type"] == "attack_rolled"
        assert pc_roll["roll_detail"]["d20"] == {
            "faces": [pc_face],
            "kept_index": 0,
            "origin": "rng",
        }
        pass_turn(sm, sid, package, context)
        before = sm.read_combat_snapshot(sid, package, context=context)
        assert before.combat_state.initiative_ids[before.combat_state.current_turn_index] == NPC
        command = npc_command(sm, sid, package, context, action=action)
        query = sm.query_action_availability(sid, NPC, command.payload, package, context=context)
        assert query.status == "available"
        rng = sm.read_rng_context(sid, package, context=context)
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "committed", receipt
        after = sm.read_combat_snapshot(sid, package, context=context)
        assert after.character_states[0].hp_current <= before.character_states[0].hp_current
        assert sm.read_rng_context(sid, package, context=context).version == rng.version + 1
        rows = authority(sm, sid)
        assert sm.submit_command(command, package, context=context) == receipt
        assert authority(sm, sid) == rows
        assert any(
            e.payload.get("engine_event", {}).get("actor_id") == NPC
            for e in sm.read_events(sid, package, context=context)
        )
    with StateMachine(tmp_path / "dnd.db", dnd_loader=assets) as reopened:
        assert (
            reopened.get_command_receipt(sid, command.command_id, package, context=context)
            == receipt
        )


@pytest.mark.parametrize("principal,grants", [("other", (NPC,)), ("authenticated:alice", ())])
def test_wrong_principal_and_revoked_grant_cannot_submit_or_query(
    tmp_path, package_data, context, principal, grants
):
    sm, sid, package, _ = setup(tmp_path, package_data, context)
    with sm:
        sm.submit_command(attack(sm, sid, package, context), package, context=context)
        pass_turn(sm, sid, package, context)
        command = npc_command(sm, sid, package, context)
        wrong = replace(context, principal_id=principal, controlled_npc_ids=grants)
        before = authority(sm, sid)
        with pytest.raises(StateMachineError) as caught:
            sm.submit_command(command, package, context=wrong)
        assert caught.value.code == "unauthorized"
        with pytest.raises(StateMachineError):
            sm.query_action_availability(sid, NPC, command.payload, package, context=wrong)
        assert authority(sm, sid) == before
        assert sm.get_command_rolls(sid, command.command_id, package, context=context) is None
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "committed"
        with pytest.raises(StateMachineError):
            sm.get_command_receipt(sid, command.command_id, package, context=wrong)
        with pytest.raises(StateMachineError):
            sm.get_command_rolls(sid, command.command_id, package, context=wrong)


def test_npc_budget_exhaustion_is_unavailable_and_rejected(tmp_path, package_data, context):
    def change(data):
        c = data["snapshot"]["combat_state"]
        c.update(current_turn_index=1, turn_serial=2, monster_turn_start_done=[2, NPC])
        data["snapshot"]["character_states"][1].update(
            action_available=False, attacks_remaining=0, attack_action_engaged=True
        )

    sm, sid, package, _ = setup(tmp_path, package_data, context, change)
    with sm:
        command = npc_command(sm, sid, package, context)
        before = sm.read_combat_snapshot(sid, package, context=context)
        rng = sm.read_rng_context(sid, package, context=context)
        query = sm.query_action_availability(sid, NPC, command.payload, package, context=context)
        assert query.status == "unavailable"
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "rejected"
        assert sm.read_combat_snapshot(sid, package, context=context) == before
        assert sm.read_rng_context(sid, package, context=context) == rng


@pytest.mark.parametrize(
    "action", ["unknown-action", "multiattack", "recharge-unreviewed", "spellcasting"]
)
def test_unknown_stat_block_capability_refused_before_evaluation(
    tmp_path, package_data, context, action
):
    sm, sid, package, _ = setup(tmp_path, package_data, context)
    with sm:
        sm.submit_command(attack(sm, sid, package, context), package, context=context)
        command = npc_command(sm, sid, package, context, action=action)

        async def forbidden(_):
            raise AssertionError("unsupported action evaluated")

        sm._rules._evaluate_dnd = forbidden
        before = authority(sm, sid)
        query = sm.query_action_availability(sid, NPC, command.payload, package, context=context)
        assert query.status == "unknown"
        assert authority(sm, sid) == before
        receipt = sm.submit_command(command, package, context=context)
        assert (receipt.status, receipt.error_code) == ("rejected", "unsupported_stat_block_action")
        assert sm.submit_command(command, package, context=context) == receipt
        assert {k: v for k, v in authority(sm, sid).items() if k != "command_receipts"} == {
            k: v for k, v in before.items() if k != "command_receipts"
        }


@pytest.mark.parametrize(
    "kind,status",
    [
        ("ordinary", "available"),
        ("target", "unavailable"),
        ("choice", "unknown"),
        ("dash", "unknown"),
    ],
)
def test_availability_status_filtering_and_no_database_writes(
    tmp_path, package_data, context, kind, status
):
    sm, sid, package, _ = setup(tmp_path, package_data, context)
    with sm:
        command = attack(sm, sid, package, context)
        payload = command.payload
        if kind == "target":
            payload = payload.model_copy(update={"target_id": "secret.nonexistent"})
        if kind == "choice":
            payload = CombatIntentPayload(intent_type="attack", target_id=NPC)
        if kind == "dash":
            payload = CombatIntentPayload(intent_type="dash")
        before = authority(sm, sid)
        changes = sm._conn.total_changes
        result = sm.query_action_availability(
            sid, command.actor_id, payload, package, context=context
        )
        assert result.status == status
        assert result.snapshot_world_version == command.expected_world_version
        assert sm._conn.total_changes == changes
        assert authority(sm, sid) == before
        assert "secret" not in result.reason.reason
        assert NPC not in result.reason.reason
        assert (
            not {"command_id", "rng_context", "state_delta", "proposed_events", "receipt"}
            & result.model_dump().keys()
        )


def test_available_does_not_authorize_stale_execution_or_revoked_control(
    tmp_path, package_data, context
):
    sm, sid, package, _ = setup(tmp_path, package_data, context)
    with sm:
        command = attack(sm, sid, package, context)
        assert (
            sm.query_action_availability(
                sid, command.actor_id, command.payload, package, context=context
            ).status
            == "available"
        )
        other = TypedCommand(
            sid,
            "world.change",
            command.actor_id,
            "set_scene_flag",
            SetSceneFlag("scene.platform", "flag.lamp_checked", True),
            command.expected_world_version,
        )
        assert sm.submit_command(other, package, context=context).status == "committed"
        receipt = sm.submit_command(command, package, context=context)
        assert (receipt.status, receipt.error_code) == ("conflict", "version_conflict")
        command = replace(
            command, command_id="pc.current", expected_world_version=receipt.world_version
        )
        assert sm.submit_command(command, package, context=context).status == "committed"
        pass_turn(sm, sid, package, context)
        npc = npc_command(sm, sid, package, context)
        assert (
            sm.query_action_availability(sid, NPC, npc.payload, package, context=context).status
            == "available"
        )
        revoked = replace(context, controlled_npc_ids=())
        with pytest.raises(StateMachineError):
            sm.submit_command(npc, package, context=revoked)
        assert sm.get_command_receipt(sid, npc.command_id, package, context=context) is None


def test_query_revalidates_source_and_binding(tmp_path, package_data, context):
    from dnd5e_srd_data import MemoryAssetLoader

    sm, sid, package, _ = setup(tmp_path, package_data, context)
    with sm:
        command = attack(sm, sid, package, context)
        before = authority(sm, sid)
        with pytest.raises(StateMachineError) as caught:
            sm.query_action_availability(
                sid,
                command.actor_id,
                command.payload.model_copy(update={"source_id": NPC}),
                package,
                context=context,
            )
        assert caught.value.code == "rule_schema_error"
        sm._rules.loader = MemoryAssetLoader()
        with pytest.raises(StateMachineError) as caught:
            sm.query_action_availability(
                sid, command.actor_id, command.payload, package, context=context
            )
        assert caught.value.code == "ruleset_binding_mismatch"
        assert authority(sm, sid) == before


def test_known_multiattack_is_not_dispatched_as_a_single_attack(
    tmp_path, package_data, context, monkeypatch
):
    import test_dnd_runtime
    from dnd5e_srd_data import MemoryAssetLoader
    from dnd_support import loader

    assets = loader()
    monster = assets.get_monster("bandit")
    # Original variant with a known reserved ID and otherwise typed ordinary activity.
    # Upstream must reject that ID instead of entering its prose-based legacy planner.
    monster = monster.model_copy(
        update={
            "actions": [
                *monster.actions,
                monster.actions[0].model_copy(update={"slug": "multiattack"}),
            ]
        }
    )
    modified = MemoryAssetLoader(items=[assets.get_weapon(WEAPON)], monsters=[monster])
    monkeypatch.setattr(test_dnd_runtime, "loader", lambda: modified)
    sm, sid, package, _ = setup(tmp_path, package_data, context)
    with sm:
        sm.submit_command(attack(sm, sid, package, context), package, context=context)
        pass_turn(sm, sid, package, context)
        command = npc_command(sm, sid, package, context, action="multiattack")
        before = sm.read_combat_snapshot(sid, package, context=context)
        rng = sm.read_rng_context(sid, package, context=context)
        assert (
            sm.query_action_availability(sid, NPC, command.payload, package, context=context).status
            == "unknown"
        )
        receipt = sm.submit_command(command, package, context=context)
        assert (receipt.status, receipt.error_code) == ("rejected", "action.capability")
        assert sm.read_combat_snapshot(sid, package, context=context) == before
        assert sm.read_rng_context(sid, package, context=context) == rng

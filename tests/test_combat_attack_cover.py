"""Independent public checks of static and object cover on a live encounter."""

from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
from itertools import product
from random import Random

import pytest
from dnd5e_engine.evaluation_rng import RNGTransition
from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader
from dnd_support import NPC, create, pass_turn
from modern_support import modern_loader
from spatial_support import spatial_data
from test_combat_start import opening_data, start_command
from test_dnd_npc_availability import npc_command
from test_dnd_runtime import authority

from trpg_state_machine import StateMachine
from trpg_state_machine.package import _validate


@pytest.mark.parametrize(
    "cover,cover_bonus,cover_source",
    [
        (None, 0, "static"),
        ("half", 2, "static"),
        ("three_quarters", 5, "static"),
        ("total", None, "static"),
        ("half", 2, "object"),
        ("three_quarters", 5, "object"),
        ("total", None, "object"),
        ("half", 2, "object_position"),
        ("three_quarters", 5, "static_higher"),
        ("three_quarters", 5, "object_higher"),
    ],
)
def test_dynamic_long_range_attack_uses_cover_in_query_and_submit(
    tmp_path, package_data, context, monkeypatch, cover, cover_bonus, cover_source
):
    """The public attack uses static or live-object cover from the same World scene."""
    bundled = BundledAssetLoader()
    base = modern_loader()
    assets = MemoryAssetLoader(
        items=[base.get_weapon(key) for key in base.list_slugs("items")]
        + [bundled.get_weapon("light-crossbow")],
        monsters=[bundled.get_monster("bandit")],
    )
    data = opening_data(spatial_data(package_data), assets)
    scene = data["scenes"][0]
    scene["objects"] = [
        obj for obj in scene["objects"] if obj["object_id"] not in {"object.crate", "object.stool"}
    ]
    scene["grid"]["width"] = 20
    static_cover = (
        cover
        if cover_source in {"static", "static_higher"}
        else "half"
        if cover_source == "object_higher"
        else None
    )
    if static_cover is not None:
        scene["grid"]["cover_cells"] = {"17,0": static_cover}
    if cover_source != "static":
        from world_support import world_data

        scene["objects"].extend(
            {
                "object_id": identity,
                "state": None,
                "movable": False,
                "blocks_passage": False,
                "initial_cell": cell,
            }
            for identity, cell in (("object.barricade", "8,0"), ("object.screenside", "8,2"))
        )
        data["manifest"]["schema_version"] = "state-machine-foundation/8"
        data["item_transfers"] = []
        data["lockable_doors"] = []
        data["navigation"] = {"regions": [], "actor_grants": [], "pc_template_grants": []}
        objects = {obj["object_id"] for part in data["scenes"] for obj in part["objects"]}
        data["world_objects"] = [
            obj for obj in world_data()["world_objects"] if obj["object_id"] in objects
        ]
        barricade = {
            "object_id": "object.barricade",
            "definition_ref": "definition.barricade",
            "display_name": "Barricade",
            "description_ref": None,
            "material": "wood",
            "size_category": "medium",
            "weight_lb": 40,
            "capabilities": [
                {
                    "kind": "spatial",
                    "footprint": [[0, 0]],
                    "mobility_policy": "fixed",
                    "open_blocks_movement": False,
                    "closed_blocks_movement": False,
                    "destroyed_blocks_movement": False,
                    "open_properties": {
                        "cover": "half" if cover_source == "static_higher" else cover
                    },
                    "closed_properties": {
                        "cover": "half" if cover_source == "static_higher" else cover
                    },
                }
            ],
        }
        data["world_objects"].append(barricade)
        off_ray = deepcopy(barricade)
        off_ray.update(object_id="object.screenside", definition_ref="definition.screenside")
        data["world_objects"].append(off_ray)
    data["actors"][0]["initial_cell"] = "0,0"
    data["pc_templates"][0]["initial_cell"] = "17,0"
    noncombat = data["rule_bindings"]["noncombat_foundation"]
    workshop_grid = data["scenes"][1]["grid"]
    workshop_grid["width"] = 5
    noncombat["additional_scenes"][0]["grid"] = deepcopy(workshop_grid)
    foundation = noncombat["snapshot"]
    foundation["scene_state"]["grid"] = deepcopy(scene["grid"])
    foundation["snapshot_schema_version"] = "engine-snapshot/20"
    for actor in foundation["character_states"]:
        actor.pop("spells_known", None)
        if actor["entity_id"] == "pc_template.observer":
            actor["held_weapon_instance_id"] = "inventory.lantern_blade"
    package = _validate(data)
    host = replace(context, can_start_combat=True, can_preview_attack_mechanics=True)
    with StateMachine(tmp_path / "dynamic-cover.db", dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        # Initiative consumes two draws. The following disadvantage roll keeps
        # 12, which hits base and half cover but misses three-quarters cover.
        with sm._transaction(write=True):
            rng = sm._session_runtime.rng_context({"session_id": sid})
            sm._session_runtime.advance_rule_rng(sid, RNGTransition.between(rng, Random(5)), rng)
        opening = start_command(
            sm, sid, package, host, opening_cell=None, withdrawal_distance_ft=100
        )
        opened = sm.submit_command(opening, package, context=host)
        assert opened.status == "committed", opened
        command = npc_command(sm, sid, package, host, action="light-crossbow")
        if cover_source == "object_position":
            command = replace(
                command,
                payload=command.payload.model_copy(
                    update={"target_id": None, "target_cell": "17,0"}
                ),
            )
        snapshot = sm.read_combat_snapshot(sid, package, context=host)
        before_rng = sm.read_rng_context(sid, package, context=host)
        if cover is None and cover_source == "static":
            outside = replace(
                command,
                command_id="attack.outside.grid",
                payload=command.payload.model_copy(
                    update={"target_id": None, "target_cell": "10000,0"}
                ),
            )

            def no_ray(*_args, **_kwargs):
                raise AssertionError("invalid aim must not read or construct a combat ray")

            with monkeypatch.context() as scope:
                scope.setattr("trpg_state_machine.rules_adapter.cover_ray_cells", no_ray)
                scope.setattr(sm._objects.spatial, "local_cover_contributions", no_ray)
                scope.setattr(sm._world, "closed_combat_passage_cells", no_ray)
                unavailable = sm.query_action_availability(
                    sid, NPC, outside.payload, package, context=host
                )
                assert unavailable.status == "unavailable"
                assert unavailable.reason.code == "target_cell_invalid"
                rejected = sm.submit_command(outside, package, context=host)
                assert rejected.status == "rejected"
                assert rejected.error_code == "target_cell_invalid"
            assert sm.read_rng_context(sid, package, context=host) == before_rng
            assert (
                sm.get_command_rolls(sid, outside.command_id, package, context=host)["rolls"] == []
            )
        before = authority(sm, sid)
        projected_objects = []
        if cover_source != "static":
            original_project = sm._objects.spatial.project

            def record_project(session_id, object_id, current_package, **kwargs):
                projected_objects.append(object_id)
                return original_project(session_id, object_id, current_package, **kwargs)

            monkeypatch.setattr(sm._objects.spatial, "project", record_project)
        preview = sm.query_action_availability(sid, NPC, command.payload, package, context=host)
        assert authority(sm, sid) == before
        if cover_bonus is None:
            assert preview.status == "unavailable", preview
            result = sm.submit_command(command, package, context=host)
            assert result.status == "rejected" and result.error_code == "total_cover", result
            assert sm.read_rng_context(sid, package, context=host) == before_rng
            assert (
                sm.get_command_rolls(sid, command.command_id, package, context=host)["rolls"] == []
            )
            if cover_source != "static":
                assert "object.barricade" in projected_objects
                assert "object.screenside" not in projected_objects
            pass_turn(sm, sid, package, host)
            return
        assert preview.status == "available", preview
        if cover_source == "object_position":
            assert preview.hit_preview.status == "unknown", preview
        else:
            assert preview.hit_preview.status == "known", preview
            assert preview.hit_preview.mode == "disadvantage"
            assert set(preview.hit_preview.disadvantage_reasons) == {"range:long"}

        result = sm.submit_command(command, package, context=host)
        assert result.status == "committed", result
        if cover_source != "static":
            assert "object.barricade" in projected_objects
            assert "object.screenside" not in projected_objects
        event = next(
            entry.payload["engine_event"]
            for entry in sm.read_events(sid, package, context=host)
            if entry.source_command_id == command.command_id
            and entry.payload.get("engine_event", {}).get("type") == "attack_rolled"
        )
        if cover_source == "object_position":
            assert event["target_id"] == next(
                actor_id
                for actor_id, cell in snapshot.combat_state.actor_zone.items()
                if cell == "17,0"
            )
        target = next(
            actor for actor in snapshot.character_states if actor.entity_id == event["target_id"]
        )
        attacker = next(actor for actor in snapshot.character_states if actor.entity_id == NPC)
        effective_ac = target.ac + cover_bonus
        fixed_attack_bonus = attacker.attack_bonus
        assert target.ac == 10 and fixed_attack_bonus == 0
        assert event["modifier"] == fixed_attack_bonus
        expected_successes = sum(
            kept == 20 or (kept != 1 and kept + fixed_attack_bonus >= effective_ac)
            for kept in (min(left, right) for left, right in product(range(1, 21), repeat=2))
        )
        if cover_source != "object_position":
            chance = Fraction(
                preview.hit_preview.probability_numerator,
                preview.hit_preview.probability_denominator,
            )
            assert chance == Fraction(expected_successes, 400)
        expected_rng = before_rng.state.restore()
        expected_faces = [expected_rng.randint(1, 20) for _ in range(2)]
        assert expected_faces == [12, 17]
        kept = min(expected_faces)
        assert event["roll_detail"]["d20"]["faces"] == expected_faces
        assert event["roll_total"] == kept + fixed_attack_bonus
        assert event["is_hit"] == (
            kept == 20 or (kept != 1 and kept + fixed_attack_bonus >= effective_ac)
        )
        after = authority(sm, sid)
        assert sm.submit_command(command, package, context=host) == result
        assert authority(sm, sid) == after
        pass_turn(sm, sid, package, host)
        current = sm.read_combat_snapshot(sid, package, context=host)
        assert current.scene_state.grid.cover_cells == snapshot.scene_state.grid.cover_cells

"""Independent public check of static cover on a live encounter."""

from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
from itertools import product

import pytest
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
    "cover,cover_bonus", [(None, 0), ("half", 2), ("three_quarters", 5), ("total", None)]
)
def test_dynamic_long_range_attack_uses_cover_in_query_and_submit(
    tmp_path, package_data, context, cover, cover_bonus
):
    """The public attack uses the cover authored for the same primary World grid."""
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
    if cover is not None:
        scene["grid"]["cover_cells"] = {"17,0": cover}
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
        opening = start_command(
            sm, sid, package, host, opening_cell=None, withdrawal_distance_ft=100
        )
        opened = sm.submit_command(opening, package, context=host)
        assert opened.status == "committed", opened
        command = npc_command(sm, sid, package, host, action="light-crossbow")
        snapshot = sm.read_combat_snapshot(sid, package, context=host)
        before_rng = sm.read_rng_context(sid, package, context=host)
        before = authority(sm, sid)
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
            pass_turn(sm, sid, package, host)
            return
        assert preview.status == "available", preview
        assert preview.hit_preview.status == "known", preview
        assert preview.hit_preview.mode == "disadvantage"
        assert set(preview.hit_preview.disadvantage_reasons) == {"range:long"}

        result = sm.submit_command(command, package, context=host)
        assert result.status == "committed", result
        event = next(
            entry.payload["engine_event"]
            for entry in sm.read_events(sid, package, context=host)
            if entry.source_command_id == command.command_id
            and entry.payload.get("engine_event", {}).get("type") == "attack_rolled"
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
        chance = Fraction(
            preview.hit_preview.probability_numerator, preview.hit_preview.probability_denominator
        )
        assert chance == Fraction(expected_successes, 400)
        expected_rng = before_rng.state.restore()
        expected_faces = [expected_rng.randint(1, 20) for _ in range(2)]
        assert expected_faces == [13, 14]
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

"""Open dynamic encounters through the public, durable command boundary."""

from copy import deepcopy
from dataclasses import asdict, replace
from random import Random

import pytest
from dnd5e_engine import evaluation_turn
from dnd5e_engine.evaluation_contracts import CombatIntentPayload
from dnd5e_engine.evaluation_initiative import CombatInitiativeRequest, evaluate_combat_initiative
from dnd5e_engine.evaluation_rng import RNGState, RNGTransition
from dnd5e_engine.evaluation_state import NPCStatBlockBinding
from dnd5e_engine.spatial import GridTopology
from dnd5e_engine.types.conditions import ActiveCondition
from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader
from dnd_support import NPC, create
from modern_support import modern_data, modern_loader
from test_dnd_npc_availability import npc_command
from test_scoped_runtime_validation import measure
from test_session_time_coordination import Clock, Scheduler, start, sync
from test_world_daylight import DAYLIGHT_TIME

from trpg_state_machine import (
    CombatOpponent,
    DistanceWithdrawal,
    StartCombat,
    StateMachine,
    StateMachineError,
    StepActor,
    TimeBinding,
    TypedCommand,
    combat_start_rules,
)
from trpg_state_machine.combat import validate_start_combat
from trpg_state_machine.package import _validate

SCENE = "scene.platform"


def opening_data(base, assets, *, extra=0, obstacle=False):
    data = modern_data(base, assets, npc_hp=12, spatial=True)
    data["time_binding"] = asdict(TimeBinding())
    data["rule_bindings"].pop("combat_foundation")
    foundation = data["rule_bindings"]["noncombat_foundation"]
    snapshot = foundation["snapshot"]
    data["scenes"][0]["grid"].update(width=14, height=10)
    if obstacle:
        data["scenes"][0]["grid"]["blocked_cells"] = ["4,4"]
    snapshot["scene_state"]["grid"] = deepcopy(data["scenes"][0]["grid"])
    snapshot["character_states"][0]["hp_current"] = 6
    data["pc_templates"][0]["character"]["hp"]["current"] = 6
    data["actors"][1].update(initial_scene_id=SCENE, initial_cell="3,3")
    data["scenes"][0]["actor_ids"].append("npc.attendant")
    data["scenes"][1]["actor_ids"].remove("npc.attendant")
    bystander = deepcopy(snapshot["character_states"][1])
    bystander.update(entity_id="npc.attendant", name="Platform witness")
    snapshot["character_states"].append(bystander)
    foundation["xp"]["npc.attendant"] = 0
    for index in range(extra):
        actor = f"npc.remote_{index}"
        data["actors"].append(
            {
                "actor_id": actor,
                "name": actor,
                "kind": "npc",
                "controller": {"kind": "scripted_event"},
                "initial_scene_id": "scene.workshop",
                "initial_cell": f"{index},2",
            }
        )
        data["scenes"][1]["actor_ids"].append(actor)
        data["scenes"][1]["objects"].append(
            {
                "object_id": f"object.remote_{index}",
                "state": None,
                "movable": False,
                "blocks_passage": False,
                "initial_cell": f"{index},1",
            }
        )
    data["scenes"][1]["grid"]["width"] = max(3, extra)
    data["rule_bindings"]["noncombat_foundation"]["additional_scenes"][0]["grid"] = deepcopy(
        data["scenes"][1]["grid"]
    )
    return data


def seed_initiative(sm, command, package, *, order, after=None):
    """Prepare real fixture RNG for existing scenarios that depend on a chosen turn order."""
    with sm._transaction():
        row = sm._rules._pinned_row(command.session_id, package)
        if sm._rules.records.active(command.session_id):
            return None
        try:
            validate_start_combat(command.payload)
            facts = sm._combat.prepare_start(row, package, command)
        except StateMachineError:
            return None
    profiles = tuple(
        NPCStatBlockBinding(
            actor_id=profile.actor_id,
            monster_slug=profile.monster_slug,
            data_revision=facts.binding.data_revision,
        )
        for profile in command.payload.opponent_profiles
    )
    rng = facts.rng.state.restore()
    for _ in range(256):
        supplied = facts.rng.model_copy(update={"state": RNGState.capture(rng)})
        request = CombatInitiativeRequest(
            schema_version="engine-evaluation/30",
            session_id=command.session_id,
            command_id=command.command_id,
            state_snapshot=facts.snapshot,
            npc_stat_blocks=profiles,
            ruleset_binding=facts.binding,
            rng_context=supplied,
        )
        result = evaluate_combat_initiative(request, loader=sm._rules.loader)
        if result.initiative_ids == order and (
            after is None or after(result.rng_transition.next_state.restore())
        ):
            if supplied != facts.rng:
                with sm._transaction(write=True):
                    sm._session_runtime.advance_rule_rng(
                        command.session_id, RNGTransition.between(facts.rng, rng), facts.rng
                    )
            return result.rng_transition.next_state
        rng.getrandbits(32)
    raise AssertionError(f"Fixture stream could not establish initiative order {order}")


def start_command(
    sm,
    sid,
    package,
    context,
    command_id="open",
    *,
    fixture_order=None,
    **options,
):
    session = sm.read_session(sid, package, context=context)
    pc = session.pc_actor_id
    params = {
        "participant_ids": (pc, NPC),
        "opening_cell": "0,0",
        "opponent_profiles": (CombatOpponent(NPC, "bandit"),),
        **options,
    }
    command = TypedCommand(
        sid, command_id, pc, "combat.start", StartCombat(**params), session.world_version
    )
    # Existing scenarios choose a reproducible fixture order through the saved RNG.
    # Empty fixture_order uses the original random state, including in rejection tests.
    order = (NPC, pc) if fixture_order is None else fixture_order
    if order and set(order) == set(command.payload.participant_ids):
        seed_initiative(sm, command, package, order=order)
    return command


def test_open_from_exploration_with_clipped_region_and_real_actors(tmp_path, package_data, context):
    assets = modern_loader()
    package = _validate(opening_data(package_data, assets))
    host = replace(context, can_start_combat=True, can_advance_time=True)
    path = tmp_path / "dynamic.db"
    with StateMachine(path, dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        pc = sm.read_session(sid, package, context=host).pc_actor_id
        move = TypedCommand(sid, "move", pc, "world.step_actor", StepActor(SCENE, "0,0", "0,1"), 0)
        motion = sm.submit_command(move, package, context=host)
        assert motion.status == "committed", motion
        before = sm.read_noncombat_snapshot(sid, package, context=host)
        assert sm.read_combat_region(sid, package, context=host) is None
        clock = Clock()
        runtime = (sm, sid, package, host, clock, Scheduler(clock))
        start(runtime)
        clock.advance(10)
        command = start_command(sm, sid, package, host)
        rng = sm.read_rng_context(sid, package, context=host)
        receipt = sm.submit_command(command, package, context=host)
        assert receipt.status == "committed", receipt
        assert sync(runtime).state == "combat" and sync(runtime).committed_tick == 10
        clock.advance(30)
        assert sync(runtime).estimated_target_tick == 10
        area = sm.read_combat_region(sid, package, context=host)
        assert sm.read_combat_withdrawal(sid, package, context=host) == area
        assert area.scene_id == SCENE
        assert area.cells == frozenset(f"{x},{y}" for x in range(7) for y in range(7))
        current = sm.read_combat_snapshot(sid, package, context=host)
        assert current.combat_state.combat_id == area.combat_id
        assert current.combat_state.initiative_ids == (NPC, pc)
        assert current.combat_state.actor_zone == {pc: "0,1", NPC: "1,0"}
        assert current.inventory_state == before.inventory_state
        assert {a.entity_id: a.hp_current for a in current.character_states} == {
            a.entity_id: a.hp_current for a in before.character_states if a.entity_id in (pc, NPC)
        }
        intent = npc_command(sm, sid, package, host)
        npc_action = sm.query_action_availability(sid, NPC, intent.payload, package, context=host)
        assert npc_action.status == "available", npc_action
        assert sm.read_rng_context(sid, package, context=host).version == rng.version + 1
        assert sm.submit_command(command, package, context=host) == receipt
        assert sm.read_combat_snapshot(sid, package, context=host) == current
        assert (
            sm.submit_command(
                replace(command, command_id="different"), package, context=host
            ).status
            == "conflict"
        )
        second = start_command(sm, sid, package, host, "still.active")
        assert (
            sm.submit_command(second, package, context=host).error_code == "combat_already_active"
        )
        pass_command = TypedCommand(
            sid,
            "npc-pass",
            NPC,
            "combat.intent",
            CombatIntentPayload(intent_type="pass", source_id=NPC),
            current.world_version,
        )
        passed = sm.submit_command(pass_command, package, context=host)
        assert passed.status == "committed", passed
        combat = sm.read_combat_snapshot(sid, package, context=host).combat_state
        assert combat.initiative_ids[combat.current_turn_index] == pc

    with StateMachine(path, dnd_loader=assets) as reopened:
        assert reopened.read_combat_region(sid, package, context=host) == area
        assert reopened.submit_command(command, package, context=host) == receipt


def test_exact_region_refuses_bad_requests_and_rolls_back_late_fault(
    tmp_path, package_data, context
):
    assets = modern_loader()
    package = _validate(opening_data(package_data, assets, obstacle=True))
    host = replace(context, can_start_combat=True)
    with StateMachine(tmp_path / "exact.db", dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        good = start_command(sm, sid, package, host, opening_cell=None, area_cells=("0,0", "1,0"))
        before = sm.read_session(sid, package, context=host)
        with pytest.raises(StateMachineError, match="Trusted encounter-start grant"):
            sm.submit_command(good, package, context=context)
        with pytest.raises(StateMachineError, match="unique encounter roster"):
            duplicate = replace(good.payload, participant_ids=(NPC, NPC))
            sm.submit_command(replace(good, payload=duplicate), package, context=host)
        with pytest.raises(TypeError, match="initiative_order"):
            StartCombat(good.payload.participant_ids, initiative_order=(NPC, good.actor_id))
        for cells in (("0,0",), ("0,0", "1,0", "4,4"), ("0,0", "1,0", "99,99")):
            rejected = replace(
                good, command_id=str(cells), payload=replace(good.payload, area_cells=cells)
            )
            assert (
                sm.submit_command(rejected, package, context=host).error_code
                == "invalid_combat_region"
            )
        bad_profile = replace(good.payload, opponent_profiles=(CombatOpponent(NPC, "absent"),))
        assert (
            sm.submit_command(
                replace(good, command_id="bad.profile", payload=bad_profile), package, context=host
            ).error_code
            == "unsupported_combat_foundation"
        )
        assert sm.read_combat_region(sid, package, context=host) is None

        sm._conn.execute(
            "CREATE TEMP TRIGGER fail_open_init BEFORE INSERT ON combats "
            "BEGIN SELECT RAISE(ABORT,'fault'); END"
        )
        with pytest.raises(StateMachineError) as fault:
            sm.submit_command(good, package, context=host)
        assert fault.value.code == "storage_error"
        assert sm.read_session(sid, package, context=host) == before
        assert sm.read_combat_region(sid, package, context=host) is None
        assert sm.get_command_receipt(sid, good.command_id, package, context=host) is None
        sm._conn.execute("DROP TRIGGER fail_open_init")
        assert sm.submit_command(good, package, context=host).status == "committed"
        assert sm.read_combat_region(sid, package, context=host).cells == frozenset(
            good.payload.area_cells
        )


@pytest.mark.parametrize(
    "forgery",
    ["missing_actor", "wrong_command", "stale_world", "wrong_binding", "wrong_rng", "modifier"],
)
def test_combat_start_rejects_inconsistent_initiative(
    tmp_path, package_data, context, monkeypatch, forgery
):
    assets = modern_loader()
    package = _validate(opening_data(package_data, assets))
    host = replace(context, can_start_combat=True)
    with StateMachine(tmp_path / "initiative.db", dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        command = start_command(sm, sid, package, host, fixture_order=())
        before = sm.read_noncombat_snapshot(sid, package, context=host)
        rng = sm.read_rng_context(sid, package, context=host)
        evaluate = combat_start_rules.evaluate_combat_initiative

        def forge(request, *, loader):
            result = evaluate(request, loader=loader)
            if forgery == "missing_actor":
                return result.model_copy(update={"initiative_ids": result.initiative_ids[:1]})
            if forgery == "wrong_command":
                return result.model_copy(update={"command_id": "another.opening"})
            if forgery == "stale_world":
                return result.model_copy(update={"world_version": result.world_version + 1})
            if forgery == "wrong_binding":
                binding = result.ruleset_binding.model_copy(update={"data_revision": "forged"})
                return result.model_copy(update={"ruleset_binding": binding})
            if forgery == "wrong_rng":
                transition = result.rng_transition.model_copy(update={"stream_id": "wrong-stream"})
                return result.model_copy(update={"rng_transition": transition})
            roll, *other = result.rolls
            unowned = "monster:unknown" if roll.modifier_source == "dexterity" else "dexterity"
            return result.model_copy(
                update={"rolls": (roll.model_copy(update={"modifier_source": unowned}), *other)}
            )

        monkeypatch.setattr(combat_start_rules, "evaluate_combat_initiative", forge)
        with pytest.raises(StateMachineError) as invalid:
            sm.submit_command(command, package, context=host)
        assert invalid.value.code == "invalid_rule_result"
        assert sm.read_combat_withdrawal(sid, package, context=host) is None
        assert sm.read_noncombat_snapshot(sid, package, context=host) == before
        assert sm.read_rng_context(sid, package, context=host) == rng
        assert sm.get_command_rolls(sid, command.command_id, package, context=host) is None


@pytest.mark.parametrize("first", [0, 1])
def test_opening_adopts_and_projects_re_tie_order(tmp_path, package_data, context, first):
    assets = modern_loader()
    data = opening_data(package_data, assets)
    for actor in data["rule_bindings"]["noncombat_foundation"]["snapshot"]["character_states"]:
        actor["initiative"] = 99
    package = _validate(data)
    host = replace(context, can_start_combat=True)
    with StateMachine(tmp_path / "initiative-tie.db", dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        command = start_command(sm, sid, package, host, fixture_order=(), opponent_profiles=())
        actor_ids = sorted(command.payload.participant_ids)
        before = sm.read_noncombat_snapshot(sid, package, context=host)
        modifiers = {
            actor.entity_id: (actor.dexterity - 10) // 2
            for actor in before.character_states
            if actor.entity_id in actor_ids
        }
        for seed in range(500):
            random = Random(seed)
            faces = [random.randint(1, 20) for _ in actor_ids]
            totals = [face + modifiers[actor] for face, actor in zip(faces, actor_ids, strict=True)]
            if totals[0] == totals[1] and random.randrange(2) == first:
                break
        else:
            raise AssertionError("Fixture RNG did not produce the required tie")
        with sm._transaction(write=True):
            rng = sm._session_runtime.rng_context({"session_id": sid})
            sm._session_runtime.advance_rule_rng(sid, RNGTransition.between(rng, Random(seed)), rng)
        receipt = sm.submit_command(command, package, context=host)
        assert receipt.status == "committed", receipt
        expected_order = [actor_ids[first], actor_ids[1 - first]]
        combat = sm.read_combat_snapshot(sid, package, context=host)
        assert combat.combat_state.initiative_ids == tuple(expected_order)
        assert {actor.initiative for actor in combat.character_states} == {totals[0]}
        query = sm.get_command_rolls(sid, command.command_id, package, context=host)
        *dice, tie = query["rolls"]
        assert query["status"] == "committed"
        assert [roll["type"] for roll in dice] == ["initiative_rolled"] * len(actor_ids)
        assert [roll["actor_id"] for roll in dice] == actor_ids
        assert [roll["natural"] for roll in dice] == faces
        assert [roll["modifier"] for roll in dice] == [modifiers[a] for a in actor_ids]
        assert [roll["exhaustion_penalty"] for roll in dice] == [0, 0]
        assert [roll["roll_total"] for roll in dice] == totals
        assert tie == {
            "event_seq": tie["event_seq"],
            "type": "initiative_tie_resolved",
            "total": totals[0],
            "actor_ids": actor_ids,
            "ordered_ids": expected_order,
            "selection_indices": [first],
        }
        assert all(roll["event_seq"] in receipt.event_seqs for roll in query["rolls"])
        assert sm.read_rng_context(sid, package, context=host).state == RNGState.capture(random)
        assert sm.submit_command(command, package, context=host) == receipt
        assert sm.get_command_rolls(sid, command.command_id, package, context=host) == query


def test_opening_completes_with_canonical_exhaustion(tmp_path, package_data, context):
    bundled = BundledAssetLoader()
    assets = MemoryAssetLoader(
        items=[
            bundled.get_weapon(slug) for slug in ("rapier", "longsword", "dagger", "greatsword")
        ],
        monsters=[bundled.get_monster("bandit")],
        conditions=[bundled.get_condition("exhaustion")],
    )
    package = _validate(opening_data(package_data, assets))
    host = replace(context, can_start_combat=True)
    with StateMachine(tmp_path / "initiative-exhaustion.db", dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        command = start_command(sm, sid, package, host, fixture_order=(), opponent_profiles=())
        pc = command.actor_id
        condition = ActiveCondition(
            condition="exhaustion",
            source_entity_id=NPC,
            scope="session",
            exhaustion_level=2,
        )
        with sm._transaction(write=True):
            sm._characters.add_condition(sid, pc, condition)
            rng = sm._session_runtime.rng_context({"session_id": sid})
            sm._session_runtime.advance_rule_rng(sid, RNGTransition.between(rng, Random(1)), rng)
        before = sm.read_noncombat_snapshot(sid, package, context=host)
        expected = Random(1)
        expected.randint(1, 20)  # The stable draw order puts the NPC before the PC.
        face = expected.randint(1, 20)
        base_modifier = (
            next(a.dexterity for a in before.character_states if a.entity_id == pc) - 10
        ) // 2

        receipt = sm.submit_command(command, package, context=host)
        assert receipt.status == "committed", receipt
        state = sm.read_combat_turn_status(sid, package, context=host)
        assert state.actor_id == pc and state.phase == "action"
        evidence = sm.get_command_rolls(sid, command.command_id, package, context=host)
        (roll,) = [entry for entry in evidence["rolls"] if entry.get("actor_id") == pc]
        assert (roll["natural"], roll["modifier"], roll["modifier_source"]) == (
            face,
            base_modifier,
            "dexterity",
        )
        assert roll["exhaustion_penalty"] == -4
        assert roll["roll_total"] == face + base_modifier - 4
        adopted_rng = sm.read_rng_context(sid, package, context=host)
        assert adopted_rng.state == RNGState.capture(expected)
        assert sm.submit_command(command, package, context=host) == receipt
        assert sm.get_command_rolls(sid, command.command_id, package, context=host) == evidence
        assert sm.read_rng_context(sid, package, context=host) == adopted_rng
        before_walk = sm.read_combat_snapshot(sid, package, context=host)
        current_pc = next(actor for actor in before_walk.character_states if actor.entity_id == pc)
        assert current_pc.movement_remaining == current_pc.base_speed - 10
        walk = TypedCommand(
            sid,
            "walk-exhausted-turn",
            pc,
            "combat.intent",
            CombatIntentPayload(intent_type="move", target_zone_id="0,1"),
            before_walk.world_version,
        )
        moved = sm.submit_command(walk, package, context=host)
        assert moved.status == "committed", moved
        before_pass = sm.read_combat_snapshot(sid, package, context=host)
        assert before_pass.combat_state.actor_zone[pc] == "0,1"
        walked_pc = next(actor for actor in before_pass.character_states if actor.entity_id == pc)
        assert walked_pc.movement_remaining == current_pc.movement_remaining - 5
        passed = sm.submit_command(
            TypedCommand(
                sid,
                "pass-exhausted-turn",
                pc,
                "combat.intent",
                CombatIntentPayload(intent_type="pass"),
                before_pass.world_version,
            ),
            package,
            context=host,
        )
        assert passed.status == "committed", passed
        assert sm.read_combat_turn_status(sid, package, context=host).actor_id == NPC


def test_public_attack_availability_waits_for_first_turn(
    tmp_path, package_data, context, monkeypatch
):
    """Pending entry and a ready actor expose different availability on the same intent."""
    assets = modern_loader()
    package = _validate(closed_door_opening_data(package_data, assets, "1,0", 0))
    host = replace(context, can_start_combat=True, can_preview_attack_mechanics=True)
    with StateMachine(tmp_path / "opening-availability.db", dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        opening = start_command(sm, sid, package, host)

        def fail_turn_start(*args, **kwargs):
            raise StateMachineError("opening_test_failure", "Injected first TurnStart failure")

        with monkeypatch.context() as patch:
            patch.setattr(evaluation_turn, "evaluate_turn_phase", fail_turn_start)
            with pytest.raises(StateMachineError) as fault:
                sm.submit_command(opening, package, context=host)
            assert fault.value.code == "opening_test_failure"
        pending = sm.read_combat_turn_status(sid, package, context=host)
        assert (pending.actor_id, pending.phase) == (NPC, "turn_start")
        attack = npc_command(sm, sid, package, host, action="light-crossbow")
        with pytest.raises(StateMachineError) as fault:
            sm.submit_command(attack, package, context=host)
        assert fault.value.code == "combat_phase_pending"
        rng = sm.read_rng_context(sid, package, context=host)
        queried = sm.query_action_availability(sid, NPC, attack.payload, package, context=host)
        assert (queried.status, queried.reason.code) == ("unavailable", "combat_phase_pending")
        assert queried.snapshot_world_version == pending.world_version
        assert queried.hit_preview.status == "unknown"
        assert sm.read_rng_context(sid, package, context=host) == rng
        assert sm.read_combat_turn_status(sid, package, context=host) == pending

        assert sm.submit_command(opening, package, context=host).status == "committed"
        ready = sm.query_action_availability(sid, NPC, attack.payload, package, context=host)
        assert ready.status == "available"
        assert sm.get_command_receipt(sid, attack.command_id, package, context=host) is None


def closed_door_opening_data(package_data, assets, npc_cell, door_count):
    data = opening_data(package_data, assets)
    data["actors"][0]["initial_cell"] = npc_cell
    data["passages"][0]["door_object_id"] = "object.platform_gate"
    opening_scene = data["scenes"][0]
    for index in range(door_count):
        room, door, passage = (
            f"scene.remote_room_{index}",
            f"object.remote_door_{index}",
            f"passage.remote_port_{index}",
        )
        x = index + 2
        opening_scene["exits"].append({"to_scene_id": room, "passage_id": passage})
        opening_scene["objects"].append(
            {
                "object_id": door,
                "state": "closed",
                "movable": False,
                "blocks_passage": False,
                "initial_cell": f"{x},6",
            }
        )
        data["world"]["locations"][0]["scene_ids"].append(room)
        data["scenes"].append(
            {
                "scene_id": room,
                "location_id": opening_scene["location_id"],
                "description": "Unused locked side room.",
                "exits": [{"to_scene_id": SCENE, "passage_id": passage}],
                "initial_state": {"local_flags": {}},
                "actor_ids": [],
                "objects": [],
                "event_definition_ids": [],
                "access_policy": "public_interactions",
                "grid": deepcopy(data["scenes"][1]["grid"]),
            }
        )
        data["passages"].append(
            {
                "passage_id": passage,
                "door_object_id": door,
                "endpoints": [
                    {
                        "scene_id": SCENE,
                        "standing_cell": f"{x},5",
                        "threshold_cell": f"{x},6",
                    },
                    {"scene_id": room, "standing_cell": "0,0", "threshold_cell": "0,1"},
                ],
            }
        )
    return data


@pytest.mark.parametrize(
    ("npc_cell", "attack_status"), [("1,0", "available"), ("0,2", "unavailable")]
)
def test_closed_passage_projection_is_local_to_combat_attack_ray(
    tmp_path, package_data, context, monkeypatch, npc_cell, attack_status
):
    assets = modern_loader()
    host = replace(context, can_start_combat=True)
    reads_by_size = []
    for door_count in (0, 12):
        package = _validate(closed_door_opening_data(package_data, assets, npc_cell, door_count))
        with StateMachine(tmp_path / f"door-{door_count}.db", dnd_loader=assets) as sm:
            sid = create(sm, package, host)
            command = start_command(sm, sid, package, host)
            receipt = sm.submit_command(command, package, context=host)
            assert receipt.status == "committed", receipt
            combat = sm.read_combat_snapshot(sid, package, context=host)
            assert set(combat.scene_state.grid.blocked_cells) == {
                "0,1",
                *(f"{i + 2},6" for i in range(door_count)),
            }
            intent = npc_command(sm, sid, package, host, action="light-crossbow")
            door_reads = []
            read_blocker = sm._world._door_blocks_passage

            def count_door_read(
                session, door_id, current_package, *, reads=door_reads, read=read_blocker
            ):
                reads.append(door_id)
                return read(session, door_id, current_package)

            with monkeypatch.context() as patch:
                patch.setattr(sm._world, "_door_blocks_passage", count_door_read)
                no_control = replace(host, controlled_npc_ids=())
                with pytest.raises(StateMachineError, match="NPC control grant"):
                    sm.query_action_availability(
                        sid, NPC, intent.payload, package, context=no_control
                    )
                with pytest.raises(StateMachineError, match="NPC control grant"):
                    sm.submit_command(intent, package, context=no_control)
                assert door_reads == []
                result = sm.query_action_availability(
                    sid, NPC, intent.payload, package, context=host
                )
                assert result.status == attack_status, result
                query_reads = tuple(door_reads)
                door_reads.clear()
                attack = sm.submit_command(intent, package, context=host)
                commit_reads = tuple(door_reads)
            reads_by_size.append((query_reads, commit_reads))
        if attack_status == "unavailable":
            assert result.reason.code == "total_cover"
            assert attack.status == "rejected" and attack.error_code == "total_cover"
        else:
            assert attack.status == "committed", attack
    expected = ("object.platform_gate",) if attack_status == "unavailable" else ()
    assert reads_by_size == [(expected, expected), (expected, expected)]
    print("attack door reads (query/submit), with zero and 12 off-ray doors:", reads_by_size)


def test_pursuit_opening_persists_distance_and_current_facts(tmp_path, package_data, context):
    assets = modern_loader()
    data = opening_data(package_data, assets)
    data["actors"][0]["initial_cell"] = "12,0"
    package = _validate(data)
    host = replace(context, can_start_combat=True, can_advance_time=True)
    database = tmp_path / "pursuit.db"
    with StateMachine(database, dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        before = sm.read_noncombat_snapshot(sid, package, context=host)
        clock = Clock()
        runtime = (sm, sid, package, host, clock, Scheduler(clock))
        start(runtime)
        clock.advance(8)
        command = start_command(
            sm, sid, package, host, opening_cell=None, withdrawal_distance_ft=75
        )
        original_rng = sm.read_rng_context(sid, package, context=host)
        assert sm.read_combat_withdrawal(sid, package, context=host) is None
        receipt = sm.submit_command(command, package, context=host)
        assert receipt.status == "committed", receipt
        combat = sm.read_combat_snapshot(sid, package, context=host)
        policy = DistanceWithdrawal(combat.combat_state.combat_id, SCENE, 75)
        assert sm.read_combat_withdrawal(sid, package, context=host) == policy
        assert sm.read_combat_region(sid, package, context=host) is None
        denied = replace(host, principal_id="other-principal")
        with pytest.raises(StateMachineError):
            sm.read_combat_withdrawal(sid, package, context=denied)
        assert combat.combat_state.actor_zone == {command.actor_id: "0,0", NPC: "12,0"}
        assert combat.inventory_state == before.inventory_state
        assert {a.entity_id: a.hp_current for a in combat.character_states} == {
            a.entity_id: a.hp_current
            for a in before.character_states
            if a.entity_id in combat.combat_state.initiative_ids
        }
        assert sm.read_rng_context(sid, package, context=host).version == original_rng.version + 1
        clock.advance(50)
        assert sync(runtime).state == "combat"
        assert sync(runtime).committed_tick == sync(runtime).estimated_target_tick == 8
        changed = replace(command, payload=replace(command.payload, withdrawal_distance_ft=90))
        with pytest.raises(StateMachineError, match="different content"):
            sm.submit_command(changed, package, context=host)
    with StateMachine(database, dnd_loader=assets) as reopened:
        assert reopened.read_combat_withdrawal(sid, package, context=host) == policy
        assert reopened.read_combat_region(sid, package, context=host) is None
        assert reopened.submit_command(command, package, context=host) == receipt


@pytest.mark.parametrize("cover", [{}, {"8,8": "half"}], ids=["clear", "unrelated-cover"])
def test_opening_leaves_live_daylight_and_checks_only_the_reached_move(
    tmp_path, package_data, context, cover
):
    assets = modern_loader()
    data = opening_data(package_data, assets)
    data["time_binding"] = asdict(DAYLIGHT_TIME)
    data["scenes"][0]["daylight"] = "scene"
    foundation = data["rule_bindings"]["noncombat_foundation"]
    for grid in (data["scenes"][0]["grid"], foundation["snapshot"]["scene_state"]["grid"]):
        grid["cover_cells"] = cover
    for actor in data["actors"]:
        actor.pop("npc_state", None)
    blocker = data["scenes"][0]["objects"][0]
    blocker.update(initial_cell="1,1", movable=True, blocks_passage=True)
    package = _validate(data)
    host = replace(context, can_start_combat=True)
    with StateMachine(tmp_path / "opening-daylight-obstacle.db", dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        before = sm.read_noncombat_snapshot(sid, package, context=host)
        assert GridTopology(before.scene_state.grid).light_on_cell("0,0") == "dark"
        pc = sm.read_session(sid, package, context=host).pc_actor_id
        command = start_command(
            sm, sid, package, host, fixture_order=(pc, NPC), opponent_profiles=()
        )
        receipt = sm.submit_command(command, package, context=host)
        assert receipt.status == "committed", receipt
        assert (
            sm.get_illumination_area(sid, pc, ("0,0",), package, context=host)[0]["illumination"]
            == "dark"
        )
        combat = sm.read_combat_snapshot(sid, package, context=host)
        rng = sm.read_rng_context(sid, package, context=host)
        blocked = TypedCommand(
            sid,
            "walk-into-actual-blocker",
            pc,
            "combat.intent",
            CombatIntentPayload(intent_type="move", target_zone_id="1,1"),
            combat.world_version,
        )
        refused = sm.submit_command(blocked, package, context=host)
        assert (refused.status, refused.error_code) == ("rejected", "movement.capability")
        assert sm.read_combat_snapshot(sid, package, context=host) == combat
        assert sm.read_rng_context(sid, package, context=host) == rng
        clear = replace(
            blocked,
            command_id="walk-clear-of-blocker",
            payload=CombatIntentPayload(intent_type="move", target_zone_id="0,1"),
        )
        moved = sm.submit_command(clear, package, context=host)
        assert moved.status == "committed", moved
        assert sm.read_combat_snapshot(sid, package, context=host).combat_state.actor_zone[pc] == (
            "0,1"
        )
        assert sm.read_rng_context(sid, package, context=host) == rng


def test_start_requires_one_valid_withdrawal_configuration(tmp_path, package_data, context):
    assets = modern_loader()
    package = _validate(opening_data(package_data, assets))
    host = replace(context, can_start_combat=True)
    with StateMachine(tmp_path / "bad-policy.db", dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        original = sm.read_session(sid, package, context=host)
        invalid_options = (
            {"opening_cell": None},
            {"opening_cell": None, "withdrawal_distance_ft": 0},
            {"opening_cell": None, "withdrawal_distance_ft": -5},
            {"opening_cell": None, "withdrawal_distance_ft": True},
            {"opening_cell": None, "withdrawal_distance_ft": 30.5},
            {"opening_cell": None, "withdrawal_distance_ft": 2**63},
            {"withdrawal_distance_ft": 30},
            {"opening_cell": None, "area_cells": ("0,0", "1,0"), "withdrawal_distance_ft": 30},
        )
        for index, options in enumerate(invalid_options):
            command = start_command(sm, sid, package, host, f"invalid-{index}", **options)
            with pytest.raises(StateMachineError, match="positive integer distance") as error:
                sm.submit_command(command, package, context=host)
            assert error.value.code == "invalid_operation"
            assert sm.get_command_receipt(sid, command.command_id, package, context=host) is None
        assert sm.read_session(sid, package, context=host) == original
        assert sm.read_combat_withdrawal(sid, package, context=host) is None


@pytest.mark.parametrize("distance", [None, 60])
def test_public_opening_reads_ignore_unrelated_scene_growth(
    tmp_path, package_data, context, distance
):
    assets = modern_loader()
    host = replace(context, can_start_combat=True)
    counts = []
    for size in (0, 25):
        package = _validate(opening_data(package_data, assets, extra=size))
        with StateMachine(tmp_path / f"scope-{size}.db", dnd_loader=assets) as sm:
            sid = create(sm, package, host)
            with sm._transaction(write=True):
                sm.scene_lifecycle.ensure_scene(sid, "scene.workshop", package)
            options = {"opening_cell": None, "withdrawal_distance_ft": distance} if distance else {}
            command = start_command(sm, sid, package, host, **options)
            with measure(sm) as (work, _):
                receipt = sm.submit_command(command, package, context=host)
            assert receipt.status == "committed", receipt
            counts.append((work["sql_selects"], work["sql_rows"]))
    assert counts[0] == counts[1]
    print("combat.start SELECT statements and fetched rows before and after growth:", counts)

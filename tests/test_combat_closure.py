import json
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path

import pytest
from dnd5e_engine import evaluation_turn
from dnd5e_engine.evaluation_contracts import (
    CombatClosePayload,
    CombatIntentPayload,
    ProposedEvents,
)
from dnd5e_engine.evaluation_delta import StateDelta
from dnd5e_engine.evaluation_rng import RNGTransition
from dnd5e_engine.evaluation_ruleset import get_default_ruleset
from dnd_support import NPC, create, initialize
from modern_support import modern_data, modern_loader
from pydantic import TypeAdapter
from test_combat_start import opening_data, start_command
from test_dnd_ledger_scope import stored_state
from test_dnd_npc_availability import npc_command

from trpg_state_machine import (
    CombatOpponent,
    StateMachine,
    StateMachineError,
    TypedCommand,
    combat_turn_flow,
)
from trpg_state_machine.package import _validate


def modern_setup(tmp_path, base, context, *, tpk=False, terminal=True):
    """Seed an already terminal legacy encounter for explicit-close admission tests."""
    assets = modern_loader()
    data = modern_data(base, assets, npc_hp=1 if terminal else 50)
    if tpk:
        data["pc_templates"][0]["character"]["hp"] = {"current": 1, "max": 1}
        for name in ("combat_foundation", "noncombat_foundation"):
            data["rule_bindings"][name]["snapshot"]["character_states"][0].update(
                hp_current=1, hp_max=1, ac=1
            )
        data["rule_bindings"]["combat_foundation"]["snapshot"]["combat_state"].update(
            current_turn_index=1, turn_serial=2, monster_turn_start_done=[2, NPC]
        )
    package = _validate(data)
    sm = StateMachine(tmp_path / "modern.db", dnd_loader=assets)
    sid = create(sm, package, context)
    assert initialize(sm, sid, package, context).status == "committed"
    if terminal:
        pc = sm.read_session(sid, package, context=context).pc_actor_id
        snapshot = sm.read_combat_snapshot(sid, package, context=context)
        scene_id = snapshot.scene_state.scene_id
        victim = pc if tpk else NPC
        victim_kind = next(
            actor.entity_type.lower()
            for actor in snapshot.character_states
            if actor.entity_id == victim
        )
        with sm._transaction(write=True):
            sm._characters.set_hp(sid, victim, 0)
            sm._characters.update_life_state(sid, victim, "is_alive", False)
            sm._combat_records.update_rule_state(sid, "dead_ids", [victim])
            sm._combat_records.update_rule_state(
                sid,
                "deaths_recorded",
                [
                    {
                        "target_id": victim,
                        "target_kind": victim_kind,
                        "location_id": scene_id,
                        "reason": "damage",
                        "killer_id": NPC if tpk else pc,
                    }
                ],
            )
    return sm, sid, package, assets, data


def pc_attack(sm, sid, package, context, key="attack.modern"):
    s = sm.read_session(sid, package, context=context)
    return TypedCommand(
        sid,
        key,
        s.pc_actor_id,
        "combat.intent",
        CombatIntentPayload(intent_type="attack", weapon_id="rapier", target_id=NPC),
        s.world_version,
    )


def close_command(sm, sid, package, context, key="close.modern"):
    s = sm.read_session(sid, package, context=context)
    return TypedCommand(
        sid,
        key,
        s.pc_actor_id,
        "combat.close",
        CombatClosePayload(kind="combat.close"),
        s.world_version,
    )


def _closure_events(sm, sid, package, context, receipt):
    return [
        event.payload["engine_event"]
        for event in sm.read_events(sid, package, context=context)
        if event.event_seq in receipt.event_seqs and event.event_type == "combat.engine_event"
    ]


@pytest.mark.parametrize("tpk", [False, True])
def test_real_closure_atomic_balances_xp_replay_restart(
    tmp_path, package_data, context, tpk, monkeypatch
):
    sm, sid, package, assets, data = modern_setup(tmp_path, package_data, context, tpk=tpk)
    with sm:
        command = close_command(sm, sid, package, context)
        before = sm.read_combat_snapshot(sid, package, context=context)
        rng = sm.read_rng_context(sid, package, context=context)
        real = combat_turn_flow.evaluate_closure
        results = []

        def capture(request, loader, *, resolved_reason):
            assert not sm._conn.in_transaction
            assert resolved_reason == ("defeat_tpk" if tpk else "victory")
            result = real(request, loader, resolved_reason=resolved_reason)
            results.append(result)
            return result

        monkeypatch.setattr(combat_turn_flow, "evaluate_closure", capture)
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "committed", receipt
        assert [e.type for e in results[0]["proposed_events"]] == ["combat_ended"]
        closure = next(
            op for op in results[0]["state_delta"].operations if op.kind == "combat.close"
        )
        assert closure.reason == ("defeat_tpk" if tpk else "victory")
        after = sm.read_combat_snapshot(sid, package, context=context)
        assert after.combat_state.ended
        assert [a.model_dump(exclude={"is_alive"}) for a in before.character_states] == [
            a.model_dump(exclude={"is_alive"}) for a in after.character_states
        ]
        assert after.combat_state.deaths_recorded == before.combat_state.deaths_recorded
        assert sm.read_rng_context(sid, package, context=context) == rng
        saved = sm.save_session(sid, package, context=context)
        assert saved.phase == "exploration"
        assert saved.character.xp == 10 + closure.xp_increments.get(saved.pc_actor_id, 0)
        assert (saved.character.xp > 10) != tpk
        committed = stored_state(tmp_path / "modern.db")
        assert sm.submit_command(command, package, context=context) == receipt
        assert stored_state(tmp_path / "modern.db") == committed and len(results) == 1
        second = sm.submit_command(
            close_command(sm, sid, package, context, "close.again"), package, context=context
        )
        assert second.error_code == "combat_ended"
        assert sm.read_session(sid, package, context=context).character.xp == saved.character.xp
        combat = before.combat_state
        current = combat.initiative_ids[combat.current_turn_index]
        assert after.combat_state.last_ended_turn == (combat.round_number, current)
        assert after.combat_state.turn_serial == combat.turn_serial
        assert _closure_events(sm, sid, package, context, receipt) == [
            {
                "type": "turn_phase",
                "actor_id": current,
                "phase": "turn_end",
                "round_number": combat.round_number,
            },
            {"type": "turn_ended", "actor_id": current},
            {"type": "round_ended", "round_number": before.combat_state.round_number},
            {"type": "combat_ended", "reason": closure.reason},
        ]
        data_path = tmp_path / "package.json"
        data_path.write_text(json.dumps(data), "utf-8")
    worker = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).with_name("_modern_resume_worker.py")),
            str(tmp_path / "modern.db"),
            str(data_path),
            sid,
            json.dumps(asdict(context)),
        ],
        text=True,
        capture_output=True,
        check=True,
    )
    resumed = json.loads(worker.stdout)
    assert resumed["xp"] == saved.character.xp and resumed["hp"] == saved.character.current_hp
    assert resumed["before_version"] == saved.world_version and resumed["phase"] == "exploration"
    assert resumed["after_version"] == saved.world_version + (0 if tpk else 1)
    with StateMachine(tmp_path / "modern.db", dnd_loader=assets) as restarted:
        assert restarted.resume_session(sid, package, context=context).current_scene_id == (
            "scene.platform" if tpk else "scene.workshop"
        )
        assert (
            restarted.get_command_receipt(sid, command.command_id, package, context=context)
            == receipt
        )


@pytest.mark.parametrize(
    "fault",
    [
        "combat",
        "hp",
        "temp_hp",
        "deaths",
        "resources",
        "xp_owner",
        "outcome",
        "event",
        "event_missing",
        "round_fabricated",
        "event_duplicate",
        "rng_consumed",
        "phase_owner",
        "phase_missing",
        "cursor_expected",
        "cursor_value",
        "missing_close",
        "duplicate",
        "unrelated_operation",
    ],
)
def test_malformed_real_closure_rolls_back_failed_step_and_allows_retry(
    tmp_path, package_data, context, fault, monkeypatch
):
    sm, sid, package, _, _ = modern_setup(tmp_path, package_data, context)
    with sm:
        command = close_command(sm, sid, package, context)
        database = tmp_path / "modern.db"
        before = stored_state(database)
        before_combat = sm.read_combat_snapshot(sid, package, context=context).combat_state
        before_tick = sm.read_time_sync(sid, package, context=context).committed_tick
        before_rng = sm.read_rng_context(sid, package, context=context)
        real = combat_turn_flow.evaluate_closure
        closure_inputs = []

        def corrupt(request, loader, *, resolved_reason):
            closure_inputs.append(stored_state(database))
            result = real(request, loader, resolved_reason=resolved_reason)
            raw = {
                "state_delta": result["state_delta"].model_dump(mode="json"),
                "proposed_events": [e.model_dump(mode="json") for e in result["proposed_events"]],
            }
            ops = raw["state_delta"]["operations"]
            close = next(op for op in ops if op["kind"] == "combat.close")
            events = raw["proposed_events"]
            pc = command.actor_id
            if fault == "combat":
                close["combat_id"] = "other"
            elif fault == "hp":
                close["historical"]["residual_hp"][pc] += 1
            elif fault == "temp_hp":
                close["historical"]["residual_temp_hp"][pc] = 2
            elif fault == "deaths":
                close["historical"]["deaths"][0]["killer_id"] = NPC
            elif fault == "resources":
                close["historical"]["expended_resources"] = {pc: {"spell_slot_1": 1}}
            elif fault == "xp_owner":
                close["xp_increments"] = {NPC: 25}
            elif fault == "outcome":
                close["reason"] = events[-1]["reason"] = "defeat_tpk"
            elif fault == "event":
                events[-1]["reason"] = "defeat_tpk"
            elif fault == "event_missing":
                events.clear()
            elif fault == "round_fabricated":
                events.insert(
                    0, {"type": "round_ended", "round_number": before_combat.round_number}
                )
            elif fault == "event_duplicate":
                events.append(events[-1].copy())
            elif fault == "rng_consumed":
                rolled = request.rng_context.state.restore()
                rolled.randint(1, 20)
                result = {
                    **result,
                    "rng_transition": RNGTransition.between(request.rng_context, rolled),
                }
            elif fault == "missing_close":
                raw["state_delta"]["operations"] = []
            elif fault == "duplicate":
                ops.append(close.copy())
            elif fault == "unrelated_operation":
                ops.append(
                    {
                        "kind": "actor.hp_delta",
                        "target_id": pc,
                        "expected_hp": 8,
                        "amount": -1,
                        "resulting_hp": 7,
                    }
                )
            return {
                **result,
                "state_delta": StateDelta.model_validate_json(json.dumps(raw["state_delta"])),
                "proposed_events": TypeAdapter(ProposedEvents).validate_json(
                    json.dumps(raw["proposed_events"])
                ),
            }

        real_phase = evaluation_turn.evaluate_turn_phase

        def corrupt_phase(snapshot, **kwargs):
            result = real_phase(snapshot, **kwargs)
            evaluation = result.evaluation
            ops = evaluation["state_delta"].operations
            events = evaluation["proposed_events"]
            if fault == "phase_owner":
                events = (events[0].model_copy(update={"actor_id": NPC}), *events[1:])
            elif fault == "phase_missing":
                events = events[1:]
            else:
                turn = next(op for op in ops if op.kind == "combat.turn_update")
                if fault == "cursor_expected":
                    turn = turn.model_copy(
                        update={
                            "expected": turn.expected.model_copy(
                                update={"last_ended_turn": (1, NPC)}
                            )
                        }
                    )
                else:
                    turn = turn.model_copy(
                        update={
                            "value": turn.value.model_copy(
                                update={"turn_serial": turn.value.turn_serial + 1}
                            )
                        }
                    )
                ops = tuple(turn if op.kind == "combat.turn_update" else op for op in ops)
            return replace(
                result,
                evaluation={
                    **evaluation,
                    "proposed_events": events,
                    "state_delta": evaluation["state_delta"].model_copy(update={"operations": ops}),
                },
            )

        phase_fault = fault in {"phase_owner", "phase_missing", "cursor_expected", "cursor_value"}
        with monkeypatch.context() as patch:
            if phase_fault:
                patch.setattr(evaluation_turn, "evaluate_turn_phase", corrupt_phase)
            else:
                patch.setattr(combat_turn_flow, "evaluate_closure", corrupt)
            for _ in range(2):
                with pytest.raises(StateMachineError) as error:
                    sm.submit_command(command, package, context=context)
                assert error.value.code == "invalid_rule_result"
                assert stored_state(database) == (before if phase_fault else closure_inputs[0])
                assert (
                    sm.get_command_receipt(sid, command.command_id, package, context=context)
                    is None
                )
                assert sm.read_rng_context(sid, package, context=context) == before_rng
                combat = sm.read_combat_snapshot(sid, package, context=context).combat_state
                assert not combat.ended
                assert combat.last_ended_turn == (
                    before_combat.last_ended_turn
                    if phase_fault
                    else (before_combat.round_number, command.actor_id)
                )
                assert sm.read_time_sync(sid, package, context=context).committed_tick == (
                    before_tick if phase_fault else before_tick + 6
                )
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "committed", receipt
        assert [event["type"] for event in _closure_events(sm, sid, package, context, receipt)] == [
            "turn_phase",
            "turn_ended",
            "round_ended",
            "combat_ended",
        ]


@pytest.mark.parametrize(
    ("table", "action", "at_closure"),
    [
        ("event_outbox", "INSERT", False),
        ("characters", "UPDATE", True),
        ("combats", "UPDATE", True),
        ("event_outbox", "INSERT", True),
        ("command_receipts", "INSERT", True),
        ("combat_turn_progress", "DELETE", True),
    ],
    ids=["end-events", "xp", "closed-state", "closure-events", "receipt", "progress-cleanup"],
)
def test_closure_storage_failure_rolls_back_and_retry_once(
    tmp_path, package_data, context, monkeypatch, table, action, at_closure
):
    sm, sid, package, _, _ = modern_setup(tmp_path, package_data, context)
    with sm:
        command = close_command(sm, sid, package, context)
        database = tmp_path / "modern.db"
        trigger = (
            f"CREATE TEMP TRIGGER fail BEFORE {action} ON {table} "
            "BEGIN SELECT RAISE(ABORT, 'injected'); END"
        )
        initial = stored_state(database)
        before_combat = sm.read_combat_snapshot(sid, package, context=context).combat_state
        before_tick = sm.read_time_sync(sid, package, context=context).committed_tick
        before_rng = sm.read_rng_context(sid, package, context=context)
        closure_inputs = []
        real = combat_turn_flow.evaluate_closure

        def fail_closure_write(request, loader, *, resolved_reason):
            closure_inputs.append(stored_state(database))
            sm._conn.execute(trigger)
            return real(request, loader, resolved_reason=resolved_reason)

        with monkeypatch.context() as patch:
            if at_closure:
                patch.setattr(combat_turn_flow, "evaluate_closure", fail_closure_write)
            else:
                sm._conn.execute(trigger)
            with pytest.raises(StateMachineError) as error:
                sm.submit_command(command, package, context=context)
            assert error.value.code == "storage_error"
            assert stored_state(database) == (closure_inputs[0] if at_closure else initial)
            assert sm.get_command_receipt(sid, command.command_id, package, context=context) is None
            assert sm.read_rng_context(sid, package, context=context) == before_rng
            combat = sm.read_combat_snapshot(sid, package, context=context).combat_state
            assert not combat.ended
            assert combat.last_ended_turn == (
                (before_combat.round_number, command.actor_id)
                if at_closure
                else before_combat.last_ended_turn
            )
            assert sm.read_time_sync(sid, package, context=context).committed_tick == (
                before_tick + 6 if at_closure else before_tick
            )
        sm._conn.execute("DROP TRIGGER fail")
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "committed", receipt
        assert [event["type"] for event in _closure_events(sm, sid, package, context, receipt)] == [
            "turn_phase",
            "turn_ended",
            "round_ended",
            "combat_ended",
        ]
        assert sm.read_time_sync(sid, package, context=context).committed_tick == before_tick + 6
        assert sm.read_rng_context(sid, package, context=context) == before_rng
        after = stored_state(database)
        assert sm.submit_command(command, package, context=context) == receipt
        assert stored_state(database) == after


@pytest.mark.parametrize("dead_cursor", [False, True], ids=["settled-turn", "dead-cursor"])
def test_closure_consumes_only_an_unfinished_turn(
    tmp_path, package_data, context, dead_cursor, monkeypatch
):
    sm, sid, package, _, _ = modern_setup(tmp_path, package_data, context)
    with sm:
        session = sm.read_session(sid, package, context=context)
        if dead_cursor:
            # Model the cursor left behind by a terminal death in its own TurnStart.
            combat = sm.read_combat_snapshot(sid, package, context=context).combat_state
            with sm._transaction(write=True):
                sm._combat_records.update_rule_state(
                    sid, "current_turn_index", combat.initiative_ids.index(NPC)
                )
                sm._combat_records.update_rule_state(sid, "turn_serial", combat.turn_serial + 1)
        else:
            combat = sm.read_combat_snapshot(sid, package, context=context).combat_state
            with sm._transaction(write=True):
                sm._combat_records.update_rule_state(
                    sid,
                    "last_ended_turn",
                    [combat.round_number, session.pc_actor_id],
                )
        before = sm.read_combat_snapshot(sid, package, context=context).combat_state
        current = before.initiative_ids[before.current_turn_index]
        assert current == (NPC if dead_cursor else session.pc_actor_id)
        if dead_cursor:
            assert current in before.dead_ids and before.last_ended_turn is None
        else:
            assert before.last_ended_turn == (before.round_number, current)
        rng = sm.read_rng_context(sid, package, context=context)
        close = close_command(sm, sid, package, context)
        real = combat_turn_flow.evaluate_closure

        def fabricate_phase(request, loader, *, resolved_reason):
            result = real(request, loader, resolved_reason=resolved_reason)
            from dnd5e_engine.events import TurnEnded, TurnPhase

            return {
                **result,
                "proposed_events": (
                    TurnPhase(actor_id=current, phase="turn_end", round_number=before.round_number),
                    TurnEnded(actor_id=current),
                    *result["proposed_events"],
                ),
            }

        with monkeypatch.context() as patch:
            patch.setattr(combat_turn_flow, "evaluate_closure", fabricate_phase)
            with pytest.raises(StateMachineError) as error:
                sm.submit_command(close, package, context=context)
            assert error.value.code == "invalid_rule_result"
            assert sm.read_combat_snapshot(sid, package, context=context).combat_state == (
                before.model_copy(update={"last_ended_turn": (before.round_number, current)})
            )
            assert sm.get_command_receipt(sid, close.command_id, package, context=context) is None
        receipt = sm.submit_command(close, package, context=context)
        assert receipt.status == "committed", receipt
        assert _closure_events(sm, sid, package, context, receipt) == [
            *(
                [
                    {
                        "type": "turn_phase",
                        "actor_id": current,
                        "phase": "turn_end",
                        "round_number": before.round_number,
                    },
                    {"type": "turn_ended", "actor_id": current},
                ]
                if dead_cursor
                else []
            ),
            {"type": "round_ended", "round_number": before.round_number},
            {"type": "combat_ended", "reason": "victory"},
        ]
        after = sm.read_combat_snapshot(sid, package, context=context).combat_state
        assert after.last_ended_turn == (before.round_number, current)
        assert after.turn_serial == before.turn_serial
        assert sm.read_rng_context(sid, package, context=context) == rng


def test_nonterminal_conflict_and_revoked_npc_grant(tmp_path, package_data, context):
    sm, sid, package, _, _ = modern_setup(tmp_path, package_data, context, terminal=False)
    with sm:
        command = close_command(sm, sid, package, context)
        before = sm.read_combat_snapshot(sid, package, context=context)
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.error_code == "closure.nonterminal" and not receipt.event_seqs
        assert sm.read_combat_snapshot(sid, package, context=context) == before
        conflict = sm.submit_command(
            replace(command, command_id="stale", expected_world_version=0), package, context=context
        )
        assert conflict.status == "conflict"
        with pytest.raises(StateMachineError) as error:
            sm.submit_command(
                replace(command, actor_id=NPC, command_id="npc.close"),
                package,
                context=replace(context, controlled_npc_ids=()),
            )
        assert error.value.code == "unauthorized"
        saved = sm.save_session(sid, package, context=context)
        assert saved.phase == "combat" and saved.world_version == before.world_version
        assert sm.read_combat_snapshot(sid, package, context=context) == before


def test_dynamic_start_attack_close_restores_exploration(tmp_path, package_data, context):
    """The killing attack closes its active Round and returns to exploration."""
    assets = modern_loader()
    data = opening_data(package_data, assets)
    enemy = data["rule_bindings"]["noncombat_foundation"]["snapshot"]["character_states"][1]
    enemy.update(hp_current=1, hp_max=1)
    package = _validate(data)
    host = replace(context, can_start_combat=True)
    path = tmp_path / "dynamic-close.db"
    with StateMachine(path, dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        pc = sm.read_session(sid, package, context=host).pc_actor_id
        opening = start_command(sm, sid, package, host, fixture_order=(pc, NPC))
        assert sm.submit_command(opening, package, context=host).status == "committed"
        attack = pc_attack(sm, sid, package, host)
        clock = sm.world_time.read(sid, package, context=host).game_tick
        receipt = sm.submit_command(attack, package, context=host)
        assert receipt.status == "committed", receipt
        assert [event["type"] for event in _closure_events(sm, sid, package, host, receipt)][
            -2:
        ] == ["round_ended", "combat_ended"]
        assert sm.world_time.read(sid, package, context=host).game_tick == clock + 6
        assert sm.submit_command(attack, package, context=host) == receipt
        closing = close_command(sm, sid, package, host)
        assert sm.submit_command(closing, package, context=host).error_code == "combat_ended"
        assert sm.read_session(sid, package, context=host).phase == "exploration"
    with StateMachine(path, dnd_loader=assets) as reopened:
        assert (
            reopened.get_command_receipt(sid, attack.command_id, package, context=host) == receipt
        )
        assert reopened.read_session(sid, package, context=host).phase == "exploration"


def test_dynamic_start_npc_kill_closes_defeat(tmp_path, package_data, context):
    """A lethal NPC attack closes defeat in its own public command."""
    assets = modern_loader()
    data = opening_data(package_data, assets)
    hero = data["rule_bindings"]["noncombat_foundation"]["snapshot"]["character_states"][0]
    hero.update(hp_current=1, hp_max=1, ac=1)
    data["pc_templates"][0]["character"]["hp"].update(current=1, max=1)
    package = _validate(data)
    host = replace(context, can_start_combat=True)
    path = tmp_path / "dynamic-defeat.db"
    with StateMachine(path, dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        opening = start_command(sm, sid, package, host)
        assert sm.submit_command(opening, package, context=host).status == "committed"
        attack = npc_command(sm, sid, package, host)
        clock = sm.world_time.read(sid, package, context=host).game_tick
        receipt = sm.submit_command(attack, package, context=host)
        assert receipt.status == "committed", receipt
        assert sm.world_time.read(sid, package, context=host).game_tick == clock + 6
        state = sm.read_combat_snapshot(sid, package, context=host)
        pc = sm.read_session(sid, package, context=host).pc_actor_id
        assert pc in state.combat_state.dead_ids
        assert next(a for a in state.character_states if a.entity_id == pc).hp_current == 0
        closing = close_command(sm, sid, package, host)
        assert sm.submit_command(closing, package, context=host).error_code == "combat_ended"
        assert sm.read_session(sid, package, context=host).phase == "exploration"
        assert sm.submit_command(attack, package, context=host) == receipt
    with StateMachine(path, dnd_loader=assets) as reopened:
        assert (
            reopened.get_command_receipt(sid, attack.command_id, package, context=host) == receipt
        )
        assert reopened.read_session(sid, package, context=host).phase == "exploration"


def test_dynamic_dead_enemy_and_living_zero_hp_pc_stay_nonterminal(tmp_path, package_data, context):
    """A prior enemy death cannot turn the sole dying PC into a TPK."""
    assets = get_default_ruleset()
    data = opening_data(package_data, assets)
    snapshot = data["rule_bindings"]["noncombat_foundation"]["snapshot"]
    hero = snapshot["character_states"][0]
    hero.update(hp_current=1, hp_max=8, ac=1)
    data["pc_templates"][0]["character"]["hp"].update(current=1, max=8)
    first_enemy = next(a for a in snapshot["character_states"] if a["entity_id"] == NPC)
    first_enemy.update(hp_current=1, hp_max=1)
    next(actor for actor in data["actors"] if actor["actor_id"] == "npc.attendant")[
        "initial_cell"
    ] = "0,1"
    package = _validate(data)
    other = "npc.attendant"
    host = replace(context, can_start_combat=True, controlled_npc_ids=(NPC, other))
    with StateMachine(tmp_path / "dynamic-dying.db", dnd_loader=assets) as sm:
        sid = create(sm, package, host)
        pc = sm.read_session(sid, package, context=host).pc_actor_id
        opening = start_command(
            sm,
            sid,
            package,
            host,
            participant_ids=(pc, NPC, other),
            fixture_order=(pc, NPC, other),
            opponent_profiles=(CombatOpponent(NPC, "bandit"), CombatOpponent(other, "bandit")),
        )
        assert sm.submit_command(opening, package, context=host).status == "committed"
        assert (
            sm.submit_command(pc_attack(sm, sid, package, host), package, context=host).status
            == "committed"
        )
        state = sm.read_combat_snapshot(sid, package, context=host)
        assert NPC in state.combat_state.dead_ids
        pc_pass = TypedCommand(
            sid,
            "pc.pass.dying",
            pc,
            "combat.intent",
            CombatIntentPayload(intent_type="pass"),
            state.world_version,
        )
        assert sm.submit_command(pc_pass, package, context=host).status == "committed"
        state = sm.read_combat_snapshot(sid, package, context=host)
        attack = TypedCommand(
            sid,
            "other.attack.dying",
            other,
            "combat.intent",
            CombatIntentPayload(
                intent_type="attack",
                source_id=other,
                stat_block_action_id="scimitar",
                target_id=pc,
            ),
            state.world_version,
        )
        attack_receipt = sm.submit_command(attack, package, context=host)
        assert attack_receipt.status == "committed", attack_receipt
        state = sm.read_combat_snapshot(sid, package, context=host)
        dying = next(a for a in state.character_states if a.entity_id == pc)
        assert dying.hp_current == 0 and dying.is_alive
        assert NPC in state.combat_state.dead_ids and other not in state.combat_state.dead_ids
        assert not any(
            event.payload.get("engine_event", {}).get("type") == "death_save_rolled"
            for event in sm.read_events(sid, package, context=host)
        )
        close = close_command(sm, sid, package, host)
        denied = sm.submit_command(close, package, context=host)
        assert denied.error_code == "closure.nonterminal"
        assert sm.read_session(sid, package, context=host).phase == "combat"
        passing = TypedCommand(
            sid,
            "other.pass.into.dying",
            other,
            "combat.intent",
            CombatIntentPayload(intent_type="pass", source_id=other),
            state.world_version,
        )
        receipt = sm.submit_command(passing, package, context=host)
        assert receipt.status == "committed", receipt
        rolled = [
            event
            for event in sm.read_events(sid, package, context=host)
            if event.payload.get("engine_event", {}).get("type") == "death_save_rolled"
        ]
        assert len(rolled) == 1
        assert sm.submit_command(passing, package, context=host) == receipt

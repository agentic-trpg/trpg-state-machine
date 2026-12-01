"""Verify SM turn scheduling with fixed typed results at the phase boundary."""

from dataclasses import replace

import pytest
from dnd5e_engine import evaluation_turn
from dnd5e_engine.evaluation_contracts import CombatIntentPayload
from dnd5e_engine.evaluation_delta import (
    ActionBudgetUpdate,
    HPDelta,
    StateDelta,
    TurnState,
    TurnUpdate,
)
from dnd5e_engine.evaluation_rng import RNGTransition
from dnd5e_engine.events import TurnEnded, TurnPhase, TurnStarted
from dnd_support import NPC, create
from test_combat_start import opening_data, start_command
from test_combat_turn_start_effect import actor, turn_assets, turn_package
from test_scoped_runtime_validation import grow_scenes, measure

from trpg_state_machine import StateMachine, StateMachineError, TypedCommand
from trpg_state_machine.combat_turn_flow import _phase, _select, current_actor, mechanical_outcome
from trpg_state_machine.package import _validate


@pytest.fixture
def fixed_encounter(tmp_path, package_data, context):
    """Obtain the real fixed input shape through the current SM foundation."""
    loader = turn_assets()
    package = turn_package(package_data, loader)
    host = replace(context, can_start_combat=True)
    with StateMachine(tmp_path / "phases.db", dnd_loader=loader) as sm:
        sid = create(sm, package, host)
        cmd = start_command(sm, sid, package, host)
        assert sm.submit_command(cmd, package, context=host).status == "committed"
        snapshot = sm.read_combat_snapshot(sid, package, context=host)
        rng = sm.read_rng_context(sid, package, context=host)
        with sm._store.transaction():
            row = sm._sessions._session(sid, package, host)
            binding = sm._rules.session_binding(row)
        yield sm, sid, package, host, snapshot, rng, binding, loader


def proposal(
    snapshot,
    *,
    actor_id,
    phase,
    schema_version,
    ruleset_binding,
    rng_context,
    progress=(),
    spend=False,
    blocking=(),
    hp_after=None,
    bad_old=False,
    **_kwargs,
):
    """Return one fixed typed phase over exactly the captured input."""
    combat = snapshot.combat_state
    boundary = evaluation_turn.ActualTurnBoundary(
        combat.combat_id,
        actor_id,
        combat.current_turn_index,
        combat.round_number,
        combat.turn_serial,
        phase,
        snapshot.world_version,
        ruleset_binding,
        schema_version,
    )
    phase_event = TurnPhase(actor_id=actor_id, phase=phase, round_number=combat.round_number)
    after = snapshot
    operations = []
    if phase == "turn_start":
        events = (TurnStarted(actor_id=actor_id), phase_event)
    else:
        events = (phase_event, TurnEnded(actor_id=actor_id))
        before = TurnState.model_validate(
            {name: getattr(combat, name) for name in TurnState.model_fields}
        )
        fields = {"last_ended_turn": (combat.round_number, actor_id)}
        operations.append(
            TurnUpdate(
                kind="combat.turn_update",
                combat_id=combat.combat_id,
                expected=before,
                value=before.model_copy(update=fields),
            )
        )
        after = after.model_copy(update={"combat_state": combat.model_copy(update=fields)})
    if hp_after is not None:
        prior = actor(snapshot, actor_id).hp_current - int(bad_old)
        operations.append(
            HPDelta(
                kind="actor.hp_delta",
                target_id=actor_id,
                expected_hp=prior,
                amount=hp_after - prior,
                resulting_hp=hp_after,
            )
        )
        after = after.model_copy(
            update={
                "character_states": tuple(
                    a.model_copy(update={"hp_current": hp_after}) if a.entity_id == actor_id else a
                    for a in after.character_states
                )
            }
        )
    rng = rng_context.state.restore()
    if spend:
        rng.randint(1, 20)
    return evaluation_turn.TurnPhaseEvaluation(
        evaluation={
            "status": "accepted",
            "state_delta": StateDelta(
                operations=tuple(operations),
                expected_world_version=snapshot.world_version,
            ),
            "proposed_events": events,
            "rng_transition": RNGTransition.between(rng_context, rng),
            "choice": None,
            "error": None,
        },
        candidate_state=after,
        boundary=boundary,
        action_blocking_conditions=blocking if phase == "turn_start" else None,
        actor_is_alive=actor(after, actor_id).is_alive,
        progress=progress,
    )


def pass_for(sid, snapshot, suffix):
    """Construct a public Pass input bound to its exact encounter version."""
    return TypedCommand(
        sid,
        f"pass.{suffix}",
        current_actor(snapshot),
        "combat.intent",
        CombatIntentPayload(intent_type="pass"),
        snapshot.world_version,
    )


def test_sm_uses_each_committed_phase_and_rng_successor(fixed_encounter, monkeypatch):
    sm, sid, package, host, snapshot, rng, _, _ = fixed_encounter
    pc = next(iter(snapshot.combat_state.party_ids))
    calls = []
    initial_hp = actor(snapshot, NPC).hp_current

    def evaluate(state, **kw):
        """Enter the PC at positive HP, then adopt an immediate zero-HP result."""
        calls.append(
            (kw["phase"], kw["actor_id"], state, kw["rng_context"], kw["started_turn_serial"])
        )
        if len(calls) == 2:
            assert actor(state, pc).hp_current > 0
        if len(calls) > 1:
            assert actor(state, NPC).hp_current == initial_hp - 1
        return proposal(
            state,
            **kw,
            spend=len(calls) in (1, 4),
            hp_after={1: initial_hp - 1, 2: 0}.get(len(calls)),
            progress=(len(calls),),
        )

    monkeypatch.setattr(evaluation_turn, "evaluate_turn_phase", evaluate)
    receipt = sm.submit_command(pass_for(sid, snapshot, "successors"), package, context=host)
    assert receipt.status == "committed"
    assert [(phase, owner, serial) for phase, owner, _, _, serial in calls] == [
        ("turn_end", NPC, 1),
        ("turn_start", pc, 1),
        ("turn_end", pc, 2),
        ("turn_start", NPC, 2),
    ]
    assert calls[0][3] == rng
    assert calls[1][3] != rng
    assert all(call[3] == calls[1][3] for call in calls[1:])
    expected = rng.state.restore()
    expected.randint(1, 20)
    expected.randint(1, 20)
    assert (
        sm.read_rng_context(sid, package, context=host).state
        == RNGTransition.between(rng, expected).next_state
    )
    assert [call[2].world_version for call in calls] == sorted(
        {call[2].world_version for call in calls}
    )
    after = sm.read_combat_snapshot(sid, package, context=host)
    assert current_actor(after) == NPC and after.combat_state.round_number == 2


@pytest.mark.parametrize("bad", ["origin", "old", "rng"])
def test_unrelated_boundary_or_pre_value_leaves_the_fixed_input(fixed_encounter, monkeypatch, bad):
    _, _, _, _, snapshot, rng, binding, loader = fixed_encounter
    before = snapshot.model_dump()

    def corrupted(state, **kw):
        """Forge one independent input association while preserving the other fields."""
        result = proposal(
            state,
            **kw,
            hp_after=actor(state, NPC).hp_current - 1 if bad == "old" else None,
            bad_old=True,
        )
        if bad == "origin":
            return replace(result, boundary=replace(result.boundary, combat_id="unrelated"))
        if bad == "rng":
            transition = result.evaluation["rng_transition"].model_copy(
                update={"input_version": 99}
            )
            return replace(result, evaluation={**result.evaluation, "rng_transition": transition})
        return result

    monkeypatch.setattr(evaluation_turn, "evaluate_turn_phase", corrupted)
    with pytest.raises(StateMachineError) as exc:
        _phase(
            snapshot,
            NPC,
            "turn_end",
            snapshot.combat_state.turn_serial,
            rng,
            binding,
            loader,
            opening=False,
        )
    assert exc.value.code == "invalid_rule_result"
    assert snapshot.model_dump() == before


def test_victory_has_priority_if_both_sides_are_confirmed_dead(fixed_encounter):
    *_, snapshot, _, _, _ = fixed_encounter
    combat = snapshot.combat_state
    dead = snapshot.model_copy(
        update={
            "combat_state": combat.model_copy(
                update={"dead_ids": combat.party_ids | combat.encounter_ids}
            )
        }
    )
    assert mechanical_outcome(snapshot) is None
    assert mechanical_outcome(dead) == "victory"


def test_no_progress_survives_retry_without_additional_commits(fixed_encounter, monkeypatch):
    sm, sid, package, host, snapshot, _, _, _ = fixed_encounter
    with sm._transaction(write=True):
        for actor in snapshot.character_states:
            sm._characters.update_rule_metadata(
                sid,
                actor.entity_id,
                "conditions",
                [
                    {
                        "condition": "incapacitated",
                        "source_entity_id": "implied:event",
                        "scope": "combat",
                        "duration_rounds": None,
                        "save_dc": None,
                        "applied_round": 1,
                        "exhaustion_level": 1,
                        "source_effect_id": None,
                    }
                ],
            )

    def evaluate(state, **kw):
        """Keep all mechanical progress facts fixed while the cursor moves."""
        return proposal(state, **kw, progress=("unchanged",), blocking=("incapacitated",))

    monkeypatch.setattr(evaluation_turn, "evaluate_turn_phase", evaluate)
    command = pass_for(sid, snapshot, "bounded")
    with pytest.raises(StateMachineError) as stopped:
        sm.submit_command(command, package, context=host)
    assert stopped.value.code == "turn.no_progress"
    frozen = sm.read_combat_snapshot(sid, package, context=host)
    events = sm.read_events(sid, package, context=host)
    time = sm.world_time.read(sid, package, context=host).game_tick
    with pytest.raises(StateMachineError) as retry:
        sm.submit_command(command, package, context=host)
    assert retry.value.code == "turn.no_progress"
    assert sm.read_combat_snapshot(sid, package, context=host) == frozen
    assert sm.read_events(sid, package, context=host) == events
    assert sm.world_time.read(sid, package, context=host).game_tick == time


@pytest.mark.parametrize("ineligible", ["dead_ids", "departed_actor_id"])
def test_ineligible_initiative_position_is_never_selected(fixed_encounter, ineligible):
    *_, snapshot, _, _, _ = fixed_encounter
    combat = snapshot.combat_state
    pc = next(iter(combat.party_ids))
    blocked = {pc} if ineligible == "dead_ids" else pc
    snapshot = snapshot.model_copy(
        update={"combat_state": combat.model_copy(update={ineligible: blocked})}
    )
    assert _select(snapshot, combat.current_turn_index) == (combat.current_turn_index, True)


def test_public_pass_resets_the_outgoing_actors_per_turn_flag(fixed_encounter, monkeypatch):
    """A verified new Turn clears the prior actor's real budget mark once."""
    sm, sid, package, host, snapshot, _, _, _ = fixed_encounter
    with sm._transaction(write=True):
        sm._characters.update_rule_metadata(sid, NPC, "sneak_attack_spent_this_turn", True)
    before = sm.read_combat_snapshot(sid, package, context=host)
    assert actor(before, NPC).sneak_attack_spent_this_turn
    command = pass_for(sid, snapshot, "reset-budget")
    evaluate = evaluation_turn.evaluate_turn_phase

    def change_owner(state, **kwargs):
        """Move a real cross-actor reset outside the encounter."""
        result = evaluate(state, **kwargs)
        if kwargs["phase"] != "turn_start":
            return result
        evaluation = result.evaluation
        delta = evaluation["state_delta"]
        changed = []
        for op in delta.operations:
            if type(op) is ActionBudgetUpdate and op.actor_id == NPC:
                assert op.expected.sneak_attack_spent_this_turn
                assert not op.value.sneak_attack_spent_this_turn
                op = op.model_copy(update={"actor_id": "npc.absent"})
            changed.append(op)
        return replace(
            result,
            evaluation={
                **evaluation,
                "state_delta": delta.model_copy(update={"operations": tuple(changed)}),
            },
        )

    with monkeypatch.context() as corrupt:
        corrupt.setattr(evaluation_turn, "evaluate_turn_phase", change_owner)
        with pytest.raises(StateMachineError) as fault:
            sm.submit_command(command, package, context=host)
        assert fault.value.code == "invalid_rule_result"

    pending = sm.read_combat_snapshot(sid, package, context=host)
    assert actor(pending, NPC).sneak_attack_spent_this_turn
    assert sm._combat_records.turn_progress(sid)["phase"] == "turn_start"
    receipt = sm.submit_command(command, package, context=host)
    assert receipt.status == "committed"
    after = sm.read_combat_snapshot(sid, package, context=host)
    assert not actor(after, NPC).sneak_attack_spent_this_turn
    assert sm.submit_command(command, package, context=host) == receipt


def test_only_original_round_command_can_resume_its_saved_time(fixed_encounter, monkeypatch):
    sm, sid, package, host, snapshot, _, _, _ = fixed_encounter
    first = pass_for(sid, snapshot, "first")
    assert sm.submit_command(first, package, context=host).status == "committed"
    before = sm.read_combat_snapshot(sid, package, context=host)
    clock = sm._session_runtime.time
    original = clock._advance
    command = pass_for(sid, before, "round-advance")

    def fail(*args, **kwargs):
        """Fault the clock step after RoundEnded has committed."""
        raise StateMachineError("storage_error", "Clock injected failure")

    monkeypatch.setattr(clock, "_advance", fail)
    with pytest.raises(StateMachineError) as failure:
        sm.submit_command(command, package, context=host)
    assert failure.value.code == "storage_error"
    progress = sm._combat_records.turn_progress(sid)
    assert progress["phase"] == "round_time" and progress["time_target"] == 6
    assert sm.world_time.read(sid, package, context=host).game_tick == 0
    assert sm.get_command_receipt(sid, command.command_id, package, context=host) is None
    with pytest.raises(StateMachineError) as other:
        sm.submit_command(replace(command, command_id="unrelated"), package, context=host)
    assert other.value.code == "combat_phase_pending"
    changed = replace(command, expected_world_version=before.world_version + 1)
    with pytest.raises(StateMachineError) as mismatch:
        sm.submit_command(changed, package, context=host)
    assert mismatch.value.code == "idempotency_conflict"

    def wait_at_same_tick(_row, _package, target, _command_id, source, _budget):
        """Leave the fixed target waiting on undeclared simultaneous ordering."""
        clock.db.execute(
            "INSERT OR IGNORE INTO session_time_progress VALUES (?,?,?,?,?)",
            (sid, target, source, "waiting", "simultaneous_time_choice"),
        )
        return []

    monkeypatch.setattr(clock, "_advance", wait_at_same_tick)
    with pytest.raises(StateMachineError) as waiting:
        sm.submit_command(command, package, context=host)
    assert waiting.value.code == "time_advance_pending"
    frozen = sm.read_combat_snapshot(sid, package, context=host)
    with pytest.raises(StateMachineError) as polled:
        sm.submit_command(command, package, context=host)
    assert polled.value.code == "time_advance_pending"
    assert sm.read_combat_snapshot(sid, package, context=host) == frozen
    assert sm.world_time.read(sid, package, context=host).game_tick == 0

    monkeypatch.setattr(clock, "_advance", original)
    receipt = sm.submit_command(command, package, context=host)
    engine_events = [
        event.payload["engine_event"]["type"]
        for event in sm.read_events(sid, package, context=host)
        if event.event_seq in receipt.event_seqs and event.event_type == "combat.engine_event"
    ]
    assert engine_events.count("round_ended") == engine_events.count("round_started") == 1
    assert engine_events.index("round_ended") < engine_events.index("round_started")
    assert sm.world_time.read(sid, package, context=host).game_tick == 6
    assert sm.submit_command(command, package, context=host) == receipt


def test_public_pass_scope_is_independent_of_unrelated_growth(
    tmp_path, package_data, context, monkeypatch, record_property
):
    """Count real Pass scope with the same Encounter and more remote facts."""
    loader = turn_assets()
    host = replace(context, can_start_combat=True)
    original = evaluation_turn.evaluate_turn_phase
    rosters = []

    def count(snapshot, **kwargs):
        """Observe the complete RE input while running the real evaluator."""
        rosters.append(len(snapshot.character_states))
        return original(snapshot, **kwargs)

    monkeypatch.setattr(evaluation_turn, "evaluate_turn_phase", count)
    counts_by_size = []
    for extra in (0, 24):
        package = _validate(opening_data(package_data, loader, extra=extra))
        with StateMachine(tmp_path / f"phase-scope-{extra}.db", dnd_loader=loader) as sm:
            sid = create(sm, package, host)
            with sm._transaction(write=True):
                sm._world.scenes.ensure_scene(sid, "scene.workshop", package)
            grow_scenes(sm, sid, extra)
            opening = start_command(sm, sid, package, host)
            assert sm.submit_command(opening, package, context=host).status == "committed"
            before = sm.read_combat_snapshot(sid, package, context=host)
            rosters.clear()
            command = TypedCommand(
                sid,
                "local-pass",
                NPC,
                "combat.intent",
                CombatIntentPayload(intent_type="pass"),
                before.world_version,
            )
            with measure(sm) as (counts, _):
                receipt = sm.submit_command(command, package, context=host)
            assert receipt.status == "committed", receipt
            assert rosters == [2, 2]
            after = sm.read_combat_snapshot(sid, package, context=host)
            assert after.combat_state.turn_serial == before.combat_state.turn_serial + 1
            counts_by_size.append((counts["sql_selects"], counts["sql_rows"], tuple(rosters)))
    assert counts_by_size[0] == counts_by_size[1], counts_by_size
    record_property("pass_selects_rows_phase_rosters", counts_by_size[0])

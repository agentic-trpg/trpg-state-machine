"""Verify SM turn scheduling with fixed typed results at the phase boundary."""

from dataclasses import replace

import pytest
from dnd5e_engine import evaluation_turn
from dnd5e_engine.evaluation_contracts import CombatIntentPayload
from dnd5e_engine.evaluation_delta import HPDelta, StateDelta, TurnState, TurnUpdate
from dnd5e_engine.evaluation_rng import RNGTransition
from dnd5e_engine.events import RoundStarted, TurnEnded, TurnPhase, TurnStarted
from dnd_support import NPC, create
from test_combat_start import opening_data, start_command
from test_combat_turn_start_effect import actor, turn_assets, turn_package
from test_scoped_runtime_validation import grow_scenes, measure

from trpg_state_machine import StateMachine, StateMachineError, TypedCommand
from trpg_state_machine.combat_turn_flow import current_actor, evaluate_turn_flow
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
        yield snapshot, rng, binding, loader


def proposal(
    snapshot,
    *,
    actor_id,
    phase,
    schema_version,
    ruleset_binding,
    rng_context,
    opening,
    can_act,
    outcome=None,
    progress=(),
    spend=False,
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
        if opening:
            events = (
                RoundStarted(round_number=combat.round_number),
                TurnPhase(actor_id=None, phase="round_start", round_number=combat.round_number),
                *events,
            )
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
        actor_can_act=can_act if phase == "turn_start" else None,
        mechanical_outcome=outcome,
        actor_is_alive=actor(after, actor_id).is_alive,
        progress=progress,
    )


def test_sm_uses_post_phase_candidate_and_final_draw(fixed_encounter, monkeypatch):
    snapshot, rng, binding, loader = fixed_encounter
    pc = next(iter(snapshot.combat_state.party_ids))
    calls = []
    initial_hp = actor(snapshot, NPC).hp_current

    def evaluate(state, **kw):
        """Make a positive-HP actor ineligible and draw from two actual phases."""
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
            can_act=kw["actor_id"] == NPC,
            spend=len(calls) in (1, 4),
            hp_after=initial_hp - 1 if len(calls) == 1 else None,
            progress=(len(calls),),
        )

    monkeypatch.setattr(evaluation_turn, "evaluate_turn_phase", evaluate)
    flow = evaluate_turn_flow(snapshot, rng, binding, loader, emit_pass=True)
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
    assert flow.rng.state == RNGTransition.between(rng, expected).next_state
    assert current_actor(flow.candidate) == NPC
    assert [(event.type, event.round_number) for event in flow.round_ends] == [("round_ended", 1)]


@pytest.mark.parametrize("bad", ["origin", "old", "rng"])
def test_unrelated_boundary_or_pre_value_leaves_the_fixed_input(fixed_encounter, monkeypatch, bad):
    snapshot, rng, binding, loader = fixed_encounter
    before = snapshot.model_dump()

    def corrupted(state, **kw):
        """Forge one independent input association while preserving the other fields."""
        result = proposal(
            state,
            **kw,
            can_act=False,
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
        evaluate_turn_flow(snapshot, rng, binding, loader)
    assert exc.value.code == "invalid_rule_result"
    assert snapshot.model_dump() == before


def test_start_terminal_priority_still_consumes_actual_end(fixed_encounter, monkeypatch):
    snapshot, rng, binding, loader = fixed_encounter
    outcomes = iter((None, "victory", "defeat_tpk"))
    calls = []

    def evaluate(state, **kw):
        """Supply reachable results independently from actual ability mechanics."""
        calls.append(kw["phase"])
        return proposal(state, **kw, can_act=True, outcome=next(outcomes))

    monkeypatch.setattr(evaluation_turn, "evaluate_turn_phase", evaluate)
    result = evaluate_turn_flow(snapshot, rng, binding, loader)
    assert calls == ["turn_end", "turn_start", "turn_end"]
    assert result.outcome == "defeat_tpk"


def test_no_progress_is_bounded_without_a_round_limit(fixed_encounter, monkeypatch):
    snapshot, rng, binding, loader = fixed_encounter
    calls = []

    def evaluate(state, **kw):
        """Keep all real turn dependencies fixed while the cursor keeps changing."""
        calls.append((kw["phase"], kw["actor_id"]))
        return proposal(state, **kw, can_act=False, progress=("unchanged",))

    monkeypatch.setattr(evaluation_turn, "evaluate_turn_phase", evaluate)
    with pytest.raises(StateMachineError) as exc:
        evaluate_turn_flow(snapshot, rng, binding, loader)
    assert exc.value.code == "turn.no_progress"
    assert len(calls) == 5


@pytest.mark.parametrize("ineligible", ["dead", "departed"])
def test_ineligible_initiative_position_has_no_actual_phase(
    fixed_encounter, monkeypatch, ineligible
):
    snapshot, rng, binding, loader = fixed_encounter
    pc = next(iter(snapshot.combat_state.party_ids))
    combat = snapshot.combat_state
    if ineligible == "dead":
        combat = combat.model_copy(update={"dead_ids": {pc}})
        snapshot = snapshot.model_copy(
            update={
                "character_states": tuple(
                    a.model_copy(update={"hp_current": 0, "is_alive": False})
                    if a.entity_id == pc
                    else a
                    for a in snapshot.character_states
                )
            }
        )
    else:
        combat = combat.model_copy(update={"departed_actor_id": pc})
    snapshot = snapshot.model_copy(update={"combat_state": combat})
    calls = []

    def evaluate(state, **kwargs):
        calls.append((kwargs["actor_id"], kwargs["phase"], state.combat_state.round_number))
        return proposal(state, **kwargs, can_act=True)

    monkeypatch.setattr(evaluation_turn, "evaluate_turn_phase", evaluate)
    flow = evaluate_turn_flow(snapshot, rng, binding, loader)
    assert calls == [(NPC, "turn_end", 1), (NPC, "turn_start", 2)]
    assert flow.candidate.combat_state.turn_serial == combat.turn_serial + 1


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

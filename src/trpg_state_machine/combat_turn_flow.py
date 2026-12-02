"""Drive Command Continuation for combat phases on successively committed encounter facts."""

import hashlib
import json
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

from dnd5e_engine import evaluation_turn
from dnd5e_engine.evaluation_closure import evaluate_closure
from dnd5e_engine.evaluation_contracts import CombatClosePayload, ProposedEvents
from dnd5e_engine.evaluation_delta import StateDelta
from dnd5e_engine.evaluation_effects import effect_state
from dnd5e_engine.evaluation_rng import RNGTransition
from dnd5e_engine.events import (
    IntentSubmitted,
    RoundEnded,
    RoundStarted,
    TurnEnded,
    TurnPhase,
    TurnStarted,
)
from dnd5e_engine.rules.conditions import active_condition_names, bound_action_blocking_conditions
from pydantic import TypeAdapter, ValidationError
from pydantic_core import PydanticSerializationError, to_jsonable_python

from .combat import process_id
from .combat_turn_adoption import phase_changes
from .combat_withdrawal import commit_withdrawal, withdrawal_continues
from .concentration_adoption import effect_identity
from .dnd_closure import closure_changes
from .errors import StateMachineError
from .package import canonical_json
from .shield_window import guard_shield_window
from .spatial import SpatialPosition
from .time_binding import TimeBinding, deadline_after_seconds

_EVENTS = TypeAdapter(ProposedEvents)


def current_actor(snapshot):
    """Read the owner of the current Turn from the Initiative cursor."""
    combat = snapshot.combat_state
    return combat.initiative_ids[combat.current_turn_index]


def rng_successor(rng, transition):
    """Bind a returned random transition to its input and derive its successor."""
    try:
        transition.verify_input(rng)
    except (TypeError, ValueError) as exc:
        raise StateMachineError("invalid_rule_result", "Turn RNG input differs") from exc
    return rng.model_copy(
        update={
            "state": transition.next_state,
            "version": rng.version + int(transition.state_changed),
        }
    )


def _invalid(message):
    """Reject inconsistent phase ownership before staging any authoritative changes."""
    raise StateMachineError("invalid_rule_result", message)


def _phase_save_references(actor_id, phase, events, effect_instances):
    """Validate Roll Evidence and targets for Repeated Saving Throws at Turn End
    and Death Saving Throws at Turn Start. Bind each repeated save to the exact Effect Instance ID.
    """
    effect_targets = {instance: identity[0] for identity, instance in effect_instances.items()}
    for event in events:
        if event.type not in ("save_rolled", "death_save_rolled", "death_save_started"):
            continue
        try:
            # Typed copies can bypass nested field validation.
            type(event).model_validate(event.model_dump(warnings="error"), strict=True)
        except (PydanticSerializationError, ValidationError) as exc:
            raise StateMachineError(
                "invalid_rule_result", "Invalid typed phase save evidence"
            ) from exc
        if event.type == "save_rolled":
            if (
                phase != "turn_end"
                or event.target_id != actor_id
                or effect_targets.get(event.effect_instance_id) != event.target_id
                or event.roll_detail is None
            ):
                _invalid("Phase save evidence must reference a fixed effect on the TurnEnd actor")
        elif (
            phase != "turn_start"
            or event.target_id != actor_id
            or (event.type == "death_save_rolled" and event.roll_detail is None)
        ):
            _invalid("Death save evidence must reference the fixed TurnStart actor")


def _phase_audit(snapshot, after, events):
    """Match effect and death events to guarded edits, using Effect Instance IDs for effects."""
    before_effects = {effect_identity(effect): effect for effect in snapshot.effect_states}
    after_effects = {effect_identity(effect): effect for effect in after.effect_states}
    expired = (
        (event.target_id, event.effect_id, event.origin, event.effect_instance_id)
        for event in events
        if event.type == "effect_expired"
    )
    removed = (
        before_effects[identity] for identity in before_effects.keys() - after_effects.keys()
    )
    if Counter(expired) != Counter(
        (effect.target_id, effect.id, effect.origin, effect.effect_instance_id)
        for effect in removed
    ):
        _invalid("Phase expiry evidence differs from the exact removed instances")
    applied = [effect_state(event.effect) for event in events if event.type == "effect_applied"]
    new_effects = after_effects.keys() - before_effects.keys()
    if (
        len(applied) != len(new_effects)
        or {effect_identity(effect) for effect in applied} != new_effects
        or any(effect != after_effects[effect_identity(effect)] for effect in applied)
    ):
        _invalid("Phase application evidence differs from the exact added instances")
    deaths_before = snapshot.combat_state.deaths_recorded
    deaths = after.combat_state.deaths_recorded[len(deaths_before) :]
    if Counter(
        (event.target_id, event.reason) for event in events if event.type == "death"
    ) != Counter((record.target_id, record.reason) for record in deaths):
        _invalid("Phase death evidence differs from adopted life records")


def _phase(
    snapshot, actor_id, phase, started, rng, binding, loader, *, opening, effect_instances=None
):
    """Evaluate a fixed Turn Start or Turn End and verify the complete typed result."""
    combat = snapshot.combat_state
    version = "engine-evaluation/30"
    effect_instances = effect_instances or {}
    proposal = evaluation_turn.evaluate_turn_phase(
        deepcopy(snapshot),
        actor_id=actor_id,
        phase=phase,
        started_turn_serial=started,
        schema_version=version,
        ruleset_binding=binding,
        rng_context=rng,
        loader=loader,
        opening=opening,
        flow_owner="sm",
        effect_instance_ids=effect_instances.copy(),
    )
    result = SimpleNamespace(**proposal.evaluation)
    if result.status != "accepted":
        if (
            result.status not in {"rejected", "unsupported"}
            or proposal.candidate_state is not None
            or result.state_delta is not None
            or result.rng_transition is not None
            or result.proposed_events
            or result.choice is not None
            or result.error is None
        ):
            _invalid("Refused turn phase supplied an inconsistent result")
        raise StateMachineError(result.error.code, result.error.reason)
    boundary = proposal.boundary
    if boundary is None or (
        boundary.combat_id,
        boundary.actor_id,
        boundary.current_turn_index,
        boundary.round_number,
        boundary.turn_serial,
        boundary.phase,
        boundary.world_version,
        boundary.ruleset_binding,
        boundary.schema_version,
    ) != (
        combat.combat_id,
        actor_id,
        combat.current_turn_index,
        combat.round_number,
        combat.turn_serial,
        phase,
        snapshot.world_version,
        binding,
        version,
    ):
        _invalid("Turn result belongs to another fixed boundary")
    if (
        type(result.state_delta) is not StateDelta
        or result.state_delta.expected_world_version != snapshot.world_version
        or type(result.rng_transition) is not RNGTransition
        or result.error is not None
        or result.choice is not None
        or type(proposal.candidate_state) is not type(snapshot)
        or type(proposal.actor_is_alive) is not bool
        or proposal.actor_can_act is not None
        or proposal.mechanical_outcome is not None
        or (phase == "turn_start" and type(proposal.action_blocking_conditions) is not tuple)
        or (phase == "turn_end" and proposal.action_blocking_conditions is not None)
        or proposal.progress is None
    ):
        _invalid("Turn result has incomplete phase facts")
    try:
        operations = StateDelta.model_validate(result.state_delta)
        transition = RNGTransition.model_validate(result.rng_transition)
        events = _EVENTS.validate_python(result.proposed_events)
    except ValidationError as exc:
        raise StateMachineError("invalid_rule_result", "Invalid typed turn result") from exc
    phase_event = TurnPhase(actor_id=actor_id, phase=phase, round_number=combat.round_number)
    if phase == "turn_start":
        prefix = (TurnStarted(actor_id=actor_id), phase_event)
        if events[: len(prefix)] != prefix:
            _invalid("TurnStart events differ from the actual boundary")
        within = events[len(prefix) :]
    else:
        if not events or events[0] != phase_event or events[-1] != TurnEnded(actor_id=actor_id):
            _invalid("TurnEnd events differ from the actual boundary")
        within = events[1:-1]
    if any(
        e.type
        in {
            "turn_started",
            "turn_ended",
            "turn_phase",
            "round_started",
            "round_ended",
            "combat_ended",
        }
        for e in within
    ):
        _invalid("One phase cannot report another actual boundary")
    _phase_save_references(actor_id, phase, within, effect_instances)
    actors = {actor.entity_id for actor in snapshot.character_states}
    if any(
        value not in actors
        for event in events
        for field in ("actor_id", "target_id", "source_actor_id", "attacker_id", "killer_id")
        if (value := getattr(event, field, None)) is not None
    ):
        _invalid("Phase event names an actor outside the fixed encounter")
    after, changes = phase_changes(snapshot, proposal.candidate_state, operations, actor_id, phase)
    actor = next(a for a in after.character_states if a.entity_id == actor_id)
    if proposal.actor_is_alive != actor.is_alive or (proposal.actor_can_act and not actor.is_alive):
        _invalid("Turn result life references contradict the adopted candidate")
    if phase == "turn_start":
        blocking = proposal.action_blocking_conditions
        if (
            not all(type(condition) is str and condition for condition in blocking)
            or len(set(blocking)) != len(blocking)
            or not set(blocking) <= set(active_condition_names(actor.conditions))
        ):
            _invalid("Action restrictions differ from the phase's adopted conditions")
    _phase_audit(snapshot, after, within)
    successor = rng_successor(rng, transition)
    return after, successor, changes, events, proposal


def _select(snapshot, after_index):
    """Select the next Turn by Initiative, adopted Encounter Membership and life facts."""
    combat = snapshot.combat_state
    eligible = (
        (combat.party_ids | combat.encounter_ids) - combat.dead_ids - {combat.departed_actor_id}
    )
    order = combat.initiative_ids
    for index in range(after_index + 1, len(order)):
        if order[index] in eligible:
            return index, False
    for index in range(after_index + 1):
        if order[index] in eligible:
            return index, True
    raise StateMachineError("turn.no_progress", "No living participant can enter a Turn")


def mechanical_outcome(snapshot):
    """Determine the Combat Outcome from the current sides and adopted life facts."""
    combat = snapshot.combat_state
    dead = combat.dead_ids
    if combat.encounter_ids and combat.encounter_ids <= dead:
        return "victory"
    if combat.party_ids and combat.party_ids <= dead:
        return "defeat_tpk"
    return None


def action_window(snapshot, actor_id, loader, *, blocking=None):
    """Check whether the adopted actor can enter the Action Window under the bound rules."""
    actor = next(a for a in snapshot.character_states if a.entity_id == actor_id)
    if not actor.is_alive or actor.hp_current <= 0:
        return False
    if blocking is None:
        try:
            blocking = bound_action_blocking_conditions(
                active_condition_names(actor.conditions), loader
            )
        except ValueError as exc:
            raise StateMachineError("turn.condition", "Action condition is not bound") from exc
    return not blocking


def _round_start_events(round_number):
    """Return the SM audit events for the newly opened Combat Round."""
    return (
        RoundStarted(round_number=round_number),
        TurnPhase(actor_id=None, phase="round_start", round_number=round_number),
    )


class DurableTurnFlow:
    """Coordinate Command Continuation across isolated combat transactions under one Command ID."""

    def __init__(self, owner):
        """Share the command's Store, rule adapters and owned record writers."""
        self.owner = owner
        self.store = owner.store
        self.rules = owner.rules
        self.records = owner.rules.records
        self.runtime = owner.runtime

    def admit(self, command, package, context, fingerprint):
        """Authorize new work and check Command Replay before admitting Command Continuation."""
        row = self.owner.sessions._session(command.session_id, package, context)
        self.runtime.guard_time_owner(command.session_id)
        self.owner.sessions._authorize_command(row, command.actor_id, command.payload, context)
        self.owner.sessions._npc_handoff_command_guard(command)
        wait = self.runtime.authorize_time_wait_reply(row, package, command, context)
        if replay := self.runtime._command_replay(command, fingerprint):
            return row, None, replay
        progress = self.records.turn_progress(command.session_id)
        if progress is None:
            return row, None, None
        self.runtime.guard_combat_phase_key(command, progress, wait=wait)
        if progress["command_id"] != command.command_id:
            return row, None, None
        if (
            progress["fingerprint"] != fingerprint
            or progress["original_version"] != command.expected_world_version
            or progress["actor_id"] != command.actor_id
        ):
            raise StateMachineError(
                "idempotency_conflict", "Combat command key has different content"
            )
        if row["world_version"] != progress["execution_version"]:
            raise StateMachineError("version_conflict", "Saved combat command version changed")
        return row, progress, None

    def begin(self, command, fingerprint, row, version, combat_id, phase, **options):
        """Persist Command Continuation beside the world state already staged for this command."""
        admission = self.store.connection.execute(
            "SELECT start_event_seq FROM time_command_admissions "
            "WHERE session_id=? AND command_id=?",
            (command.session_id, command.command_id),
        ).fetchone()
        self.records.begin_turn_progress(
            command,
            fingerprint,
            original_version=command.expected_world_version,
            combat_id=combat_id,
            phase=phase,
            start_event_seq=admission[0] if admission else row["event_seq"],
            execution_version=version,
            **options,
        )

    def _fixed(self, row):
        """Read only the mechanical encounter and its fixed RNG input for one step."""
        snapshot = self.rules._combat_snapshot(row, for_pass=True)
        owner = self.store.connection.execute(
            "SELECT process_id FROM combats WHERE session_id=? AND combat_id=?",
            (row["session_id"], snapshot.combat_state.combat_id),
        ).fetchone()
        if not snapshot.combat_state.ended and (owner is None or owner[0] != process_id()):
            raise StateMachineError("combat_unrestorable", "Combat writer is stale")
        self.records.validate_turn_progress(row, snapshot.combat_state)
        return snapshot, self.rules._rng_context(row)

    def _phase_effect_instances(self, row, snapshot, actor_id, phase):
        """Fix each Effect Instance ID for the Turn End actor's supplied effects."""
        if phase != "turn_end":
            return {}
        identities = [
            effect_identity(effect)
            for effect in snapshot.effect_states
            if effect.target_id == actor_id
        ]
        legacy = {identity for identity in identities if len(identity) == 3}
        legacy_ids = (
            self.rules.characters.effects.repeat_save_instance_ids(
                row["session_id"], actor_id, legacy
            )
            if legacy
            else {}
        )
        return {
            identity: identity[3] if len(identity) == 4 else legacy_ids[identity]
            for identity in identities
        }

    def _events(self, row, package, snapshot, events):
        """Capture rule and SM phase audit with the actual encounter identity."""
        return [
            self.owner.capture._capture_event(
                row["session_id"],
                package,
                "combat.engine_event",
                {
                    "combat_id": snapshot.combat_state.combat_id,
                    "scene_id": snapshot.scene_state.scene_id,
                    "engine_event": event.model_dump(mode="json"),
                },
                phase="engine.intermediate_phase_unavailable",
                unresolved=True,
            )
            for event in events
        ]

    def _closure(self, row, package, command, snapshot, rng, progress):
        """Project closure effects for the established Combat Outcome or closure reason."""
        if progress["reason"] == "withdrawal":
            return None, ()
        from dnd5e_engine.evaluation_contracts import ConfiguredCloseFact

        reason = mechanical_outcome(snapshot) or progress["reason"]
        if reason is None:
            _invalid("Stopped combat has no authorized terminal outcome")
        request = self.rules.request(
            replace(
                command,
                actor_id=current_actor(snapshot),
                command_type="combat.close",
                payload=CombatClosePayload(kind="combat.close"),
            ),
            package,
            snapshot,
            rng,
            row=row,
        )
        if reason == "forced":
            if self.records.active_end_condition(command.session_id) != (
                progress["combat_id"],
                progress["condition_id"],
            ):
                raise StateMachineError("version_conflict", "Encounter condition changed")
            request = type(request).model_validate(
                request.model_copy(
                    update={
                        "configured_close": ConfiguredCloseFact(
                            condition_id=progress["condition_id"],
                            combat_id=progress["combat_id"],
                            world_version=row["world_version"],
                            satisfied=True,
                        )
                    }
                )
            )
        result = SimpleNamespace(
            **evaluate_closure(deepcopy(request), self.rules.loader, resolved_reason=reason)
        )
        if result.status != "accepted":
            raise StateMachineError(result.error.code, result.error.reason)
        if (
            type(result.state_delta) is not StateDelta
            or result.state_delta.expected_world_version != row["world_version"]
            or type(result.rng_transition) is not RNGTransition
            or result.error is not None
            or result.choice is not None
        ):
            _invalid("Closure result differs from the fixed request")
        try:
            result.state_delta = StateDelta.model_validate(result.state_delta)
            result.rng_transition = RNGTransition.model_validate(result.rng_transition)
            result.proposed_events = _EVENTS.validate_python(result.proposed_events)
        except ValidationError as exc:
            raise StateMachineError("invalid_rule_result", "Invalid typed closure result") from exc
        if rng_successor(rng, result.rng_transition) != rng:
            _invalid("Combat closure changed the original RNG")
        return closure_changes(request, result, outcome=reason), result.proposed_events

    def _set_cursor(self, sid, combat, index, *, new_round=False):
        """Advance the Initiative cursor and Turn serial while retaining prior Turn End evidence."""
        self.records.update_rule_state(sid, "current_turn_index", index)
        self.records.update_rule_state(sid, "turn_serial", combat.turn_serial + 1)
        if new_round:
            self.records.update_rule_state(sid, "round_number", combat.round_number + 1)

    def _withdrawal(self, row, package, snapshot, withdrawal, next_actor):
        """Adopt the authorized Combat Withdrawal and its spatial consequences at the boundary."""
        return commit_withdrawal(
            self.owner.world,
            self.records,
            row,
            package,
            snapshot,
            withdrawal["actor_id"],
            SpatialPosition(*withdrawal["origin"]),
            next_actor,
            landing=SpatialPosition(*withdrawal["landing"]) if withdrawal["landing"] else None,
        )

    def _after_end(self, row, package, snapshot, progress, events):
        """Use adopted Encounter Membership and life facts to schedule the next Turn Start
        or Combat Round Closure. Fix the World Clock target when closing the round.
        """
        combat = snapshot.combat_state
        sid = row["session_id"]
        reason = progress["reason"]
        withdrawal = (
            json.loads(progress["withdrawal_json"]) if progress["withdrawal_json"] else None
        )
        if withdrawal is not None and withdrawal["actor_id"] in combat.dead_ids:
            withdrawal = None
        wrap = True
        if withdrawal is not None:
            departing = withdrawal["actor_id"]
            if not withdrawal_continues(snapshot, departing):
                self.records.update_rule_state(sid, "departed_actor_id", departing)
                reason = "withdrawal"
            else:
                next_position = combat.current_turn_index + 1
                wrap = next_position == len(combat.initiative_ids)
                index = 0 if wrap else next_position
                # Keep a position in initiative while removing the departing actor.
                # The next actual Turn is reserved only after departure hooks settle.
                self.records.update_rule_state(sid, "current_turn_index", index)
                departure = self._withdrawal(
                    row, package, snapshot, withdrawal, combat.initiative_ids[index]
                )
                events.extend(
                    self.owner.effects._expand_events(
                        {**dict(row), "event_seq": row["event_seq"] + len(events)},
                        package,
                        departure,
                        progress["command_id"],
                    )
                )
                withdrawal = None
                snapshot = self.rules._combat_snapshot(row, for_pass=True)
                combat = snapshot.combat_state
                if not wrap and mechanical_outcome(snapshot) is None:
                    index, wrap = _select(snapshot, combat.current_turn_index - 1)
                    if not wrap:
                        self._set_cursor(sid, combat, index)
                else:
                    wrap = True
        elif reason is None and mechanical_outcome(snapshot) is None:
            index, wrap = _select(snapshot, combat.current_turn_index)
            if not wrap:
                self._set_cursor(sid, combat, index)
        if wrap:
            events.extend(
                self._events(
                    row, package, snapshot, (RoundEnded(round_number=combat.round_number),)
                )
            )
            binding, tick = self.owner.world.facts.time_state(sid)
            target = (
                deadline_after_seconds(binding, tick, self.rules.loader.round_duration_seconds)
                if type(binding) is TimeBinding
                else tick + 6
            )
            return "round_time", target, reason, withdrawal
        return "turn_start", None, reason, withdrawal

    def _finish(self, command, context, fingerprint, row, version, progress):
        """Write the final Command Receipt from this command's committed source events."""
        receipt = self.runtime.finish(
            command,
            context,
            fingerprint,
            row,
            "committed",
            version,
            None,
            start_event_seq=progress["start_event_seq"],
        )
        self.records.finish_turn_progress(progress)
        return receipt

    def resume(
        self, command, package, context, fingerprint, *, initial=None, execution_version=None
    ):
        """Resume under the original Command ID using separate transactions for ready steps,
        through a final Command Receipt or a bounded wait.
        """
        for _ in range(32):
            with self.store.transaction():
                row, persisted, replay = self.admit(command, package, context, fingerprint)
                if replay is not None:
                    return replay
                guard_shield_window(self.store.connection, row)
                self.rules._verify_dnd_binding(package, row)
                snapshot, rng = self._fixed(row)
                if persisted is not None:
                    progress = persisted
                elif (
                    initial is not None
                    and execution_version == row["world_version"]
                    and initial["combat_id"] == snapshot.combat_state.combat_id
                    and not snapshot.combat_state.ended
                ):
                    progress = {"phase": "turn_end", "opening": 0}
                else:
                    raise StateMachineError("version_conflict", "Combat continuation disappeared")
                phase = progress["phase"]
                actor = current_actor(snapshot)
                effect_instances = self._phase_effect_instances(row, snapshot, actor, phase)
            effective = replace(
                command, expected_world_version=row["world_version"], time_wait=None
            )
            opening = bool(progress["opening"])
            turn_serial = snapshot.combat_state.turn_serial
            combat = snapshot.combat_state
            consumed_end = (
                persisted is None
                and type(command.payload) is CombatClosePayload
                and combat.last_ended_turn == (combat.round_number, actor)
            )
            if consumed_end:
                next_rng, changes, phase_events, proposal = rng, (), (), None
            elif phase in ("turn_start", "turn_end"):
                evaluated, next_rng, changes, phase_events, proposal = _phase(
                    snapshot,
                    actor,
                    phase,
                    None if opening else turn_serial - int(phase == "turn_start"),
                    rng,
                    self.rules.session_binding(row),
                    self.rules.loader,
                    opening=opening,
                    effect_instances=effect_instances,
                )
            elif phase == "closure":
                changes, phase_events = self._closure(
                    row, package, effective, snapshot, rng, progress
                )
            with self.store.transaction(write=True):
                live, saved, replay = self.admit(command, package, context, fingerprint)
                if replay is not None:
                    return replay
                if (
                    saved != persisted
                    or self._fixed(live) != (snapshot, rng)
                    or self._phase_effect_instances(live, snapshot, actor, phase)
                    != effect_instances
                ):
                    raise StateMachineError("version_conflict", "Combat phase facts changed")
                if persisted is None:
                    self.begin(
                        command,
                        fingerprint,
                        live,
                        live["world_version"],
                        initial["combat_id"],
                        "turn_end",
                        reason=initial.get("reason"),
                        condition_id=initial.get("condition_id"),
                        withdrawal=initial.get("withdrawal"),
                    )
                    progress = self.records.turn_progress(command.session_id)
                    initial = None
                phase_after, time_target, reason, withdrawal = None, None, progress["reason"], None
                seen = json.loads(progress["seen_json"])
                waiting = False
                if phase == "round_time":
                    time_target = progress["time_target"]
                    prior_clock = self.runtime.time.progress(command.session_id)
                    prior_tick = self.owner.world.facts.time_state(command.session_id)[1]
                    events = self.runtime.time._advance(
                        live, package, time_target, command.command_id, "combat", 8
                    )
                    self.runtime.time.invalidate(command.session_id)
                    clock = self.runtime.time.progress(command.session_id)
                    tick = self.owner.world.facts.time_state(command.session_id)[1]
                    if (
                        clock is None
                        or clock["source"] != "combat"
                        or clock["target_tick"] != time_target
                        or tick > time_target
                        or (clock["status"] == "completed" and tick != time_target)
                    ):
                        raise StateMachineError(
                            "invalid_time_consumer", "Round time missed its target"
                        )
                    waiting = clock["status"] != "completed"
                    if (
                        waiting
                        and not events
                        and tick == prior_tick
                        and prior_clock is not None
                        and dict(clock) == dict(prior_clock)
                    ):
                        # Polling an unresolved clock choice is no world-state progress.
                        raise StateMachineError(
                            "time_advance_pending", "Round time is still waiting"
                        )
                    withdrawal = (
                        json.loads(progress["withdrawal_json"])
                        if progress["withdrawal_json"]
                        else None
                    )
                    if waiting:
                        phase_after = "round_time"
                    else:
                        current = self.rules._combat_snapshot(live, for_pass=True)
                        combat = current.combat_state
                        if reason is not None or mechanical_outcome(current) is not None:
                            phase_after = "closure"
                        else:
                            index, _ = _select(current, -1)
                            self._set_cursor(command.session_id, combat, index, new_round=True)
                            phase_after, time_target = "turn_start", None
                            events.extend(
                                self._events(
                                    live,
                                    package,
                                    current,
                                    _round_start_events(combat.round_number + 1),
                                )
                            )
                else:
                    if changes is not None:
                        self.rules._apply_dnd_changes(
                            live,
                            changes,
                            command_id=command.command_id,
                            snapshot=snapshot,
                            turn_starts=(actor,)
                            if phase == "turn_start" and proposal.actor_is_alive
                            else (),
                        )
                    if phase in ("turn_start", "turn_end"):
                        if next_rng != rng:
                            transition = RNGTransition(
                                stream_id=rng.stream_id,
                                input_version=rng.version,
                                input_state=rng.state,
                                next_state=next_rng.state,
                                state_changed=True,
                            )
                            self.runtime.advance_rule_rng(command.session_id, transition, rng)
                        if (
                            phase == "turn_end"
                            and not seen
                            and getattr(command.payload, "intent_type", None) == "pass"
                        ):
                            phase_events = (
                                IntentSubmitted(actor_id=actor, intent_type="pass"),
                                *phase_events,
                            )
                    events = self._events(live, package, snapshot, phase_events)
                    if phase == "closure":
                        if reason == "withdrawal":
                            departure = json.loads(progress["withdrawal_json"])
                            events.extend(
                                self._withdrawal(live, package, snapshot, departure, None)
                            )
                        if not self.runtime._restore_closed_round_clocks(
                            command.session_id, progress["time_target"], progress["combat_id"]
                        ):
                            clock = self.runtime.time.progress(command.session_id)
                            if clock is None or clock["status"] != "completed":
                                raise StateMachineError(
                                    "invalid_time_consumer", "Round time is unfinished"
                                )
                    events = self.owner.effects._expand_events(
                        live,
                        package,
                        events,
                        command.command_id,
                        pass_audit_count=len(phase_events),
                    )
                    if phase == "turn_start":
                        current = self.rules._combat_snapshot(live, for_pass=True)
                        conditions = next(
                            a.conditions for a in current.character_states if a.entity_id == actor
                        )
                        evaluated_conditions = next(
                            a.conditions for a in evaluated.character_states if a.entity_id == actor
                        )
                        blocking = (
                            proposal.action_blocking_conditions
                            if conditions == evaluated_conditions
                            else None
                        )
                        if mechanical_outcome(current) is not None or not action_window(
                            current, actor, self.rules.loader, blocking=blocking
                        ):
                            phase_after = "turn_end"
                    if phase == "turn_end":
                        current = self.rules._combat_snapshot(live, for_pass=True)
                        phase_after, time_target, reason, withdrawal = self._after_end(
                            live, package, current, progress, events
                        )
                        if proposal is not None and (
                            phase_after != "round_time"
                            or (reason is None and mechanical_outcome(current) is None)
                        ):
                            digest = hashlib.sha256(
                                canonical_json(
                                    [actor, to_jsonable_python(proposal.progress)]
                                ).encode()
                            ).hexdigest()
                            if digest in seen:
                                raise StateMachineError(
                                    "turn.no_progress", "The encounter cannot make turn progress"
                                )
                            seen.append(digest)
                version = self.runtime.stage_outcome(effective, live, package, events)
                if phase_after is None:
                    receipt = self._finish(command, context, fingerprint, live, version, progress)
                else:
                    self.records.continue_turn_progress(
                        progress,
                        version,
                        phase_after,
                        time_target=time_target,
                        reason=reason,
                        seen=seen,
                        withdrawal=withdrawal,
                    )
                    receipt = None
            self.runtime.refresh_time_drivers()
            if receipt is not None:
                return receipt
            if waiting:
                raise StateMachineError(
                    "time_advance_pending", "Retry the original command to continue its Round"
                )
        raise StateMachineError(
            "combat_phase_pending", "Retry the original command to continue its Turn"
        )

"""Check single-phase typed deltas against fixed encounter facts and domain owners."""

from dnd5e_engine import evaluation_delta as delta
from dnd5e_engine.effect_lifecycle import effect_identity
from dnd5e_engine.evaluation_shield_delta import response_state
from pydantic import ValidationError

from .damage_adoption import json_value
from .errors import StateMachineError


def _require(condition, message):
    """Reject an inconsistent proposal before the command can stage writes."""
    if not condition:
        raise StateMachineError("invalid_rule_result", message)


class _PhaseEdits:
    """Project owner edits into an isolated encounter and an ordered write plan."""

    def __init__(self, snapshot, actor_id, phase):
        """Fix the roster, associated effects and actual boundary for one RE call."""
        self.before = snapshot
        self.combat = snapshot.combat_state
        self.actor_id = actor_id
        self.phase = phase
        self.actors = {actor.entity_id: actor for actor in snapshot.character_states}
        self.actor_fields = {actor: {} for actor in self.actors}
        self.combat_fields = {}
        self.ledgers = self.combat.movement_ledgers.copy()
        self.effects = {effect_identity(effect): effect for effect in snapshot.effect_states}
        self.clocks = {clock.identity: clock for clock in snapshot.duration_clocks}
        self.lineage = {link.identity: link for link in self.combat.conditions_by_effect}
        self.lifecycle = {record.identity: record for record in self.combat.effect_lifecycles}
        self.chains = self.combat.concentration_chain.copy()
        self.rounds = self.combat.concentration_rounds_remaining.copy()
        self.reactions = self.combat.active_reaction_responses.copy()
        self.reaction_expiry = self.combat.reaction_effects_pending_expiry.copy()
        self.changes = []
        self.seen = set()
        self.related = {actor_id}
        for source, chain in self.chains.items():
            if source == actor_id or any(link[0] == actor_id for link in chain):
                self.related.update(link[0] for link in chain)
        for key, record in self.lifecycle.items():
            if record.state.expiry_actor_id == actor_id:
                self.related.add(key[0])
        for clock in snapshot.duration_clocks:
            if clock.anchor_actor_id == actor_id:
                self.related.add(clock.identity[0])

    def _record(self, component, identity, field, value):
        """Stage one write per field or instance within this phase."""
        key = component, identity, field
        _require(key not in self.seen, "Turn phase repeated an owner edit")
        self.seen.add(key)
        self.changes.append((component, identity, field, value))

    def _actor(self, identity, field, expected, value):
        """Check an actor field's original value and stage a changed field."""
        _require(
            identity in self.actors and _same(getattr(self.actors[identity], field), expected),
            f"Turn actor {identity} or {field} pre-value differs from "
            f"the fixed scope ({self.actor_id}, {self.phase})",
        )
        if expected != value:
            if field == "sneak_attack_spent_this_turn":
                _require(
                    self.phase == "turn_start"
                    and identity in (self.combat.party_ids | self.combat.encounter_ids)
                    and expected is True
                    and value is False,
                    "Per-Turn Sneak Attack can only reset on a new actual Turn",
                )
            else:
                _require(
                    # A boundary also reprojects movement for the encounter's ledgers.
                    identity in self.related or field == "movement_remaining",
                    f"Turn change to {identity}.{field} is outside the phase dependency closure",
                )
            self._record("actor", identity, field, json_value(value))
            self.actor_fields[identity][field] = list(value) if field == "conditions" else value

    def _combat(self, field, expected, value):
        """Check an encounter field's original value and stage a changed field."""
        _require(
            _same(getattr(self.combat, field), expected),
            "Turn encounter pre-value differs from the fixed scope",
        )
        if expected != value:
            self._record("combat", self.combat.combat_id, field, json_value(value))
            self.combat_fields[field] = value

    def _effect(self, identity, effect, lineage, lifecycle):
        """Replace one effect with its exact associated lineage and lifecycle."""
        for mapping, value in (
            (self.effects, effect),
            (self.lineage, lineage),
            (self.lifecycle, lifecycle),
        ):
            if value is None:
                mapping.pop(identity, None)
            else:
                mapping[identity] = value

    def _effect_update(self, op):
        """Verify guarded instance edits and stage them through Effects."""
        kind = type(op)
        if kind is delta.CombatDurationClockUpdate:
            identity = op.expected.identity
            _require(
                self.clocks.get(identity) == op.expected
                and self.effects.get(identity) is not None
                and op.expected.anchor_actor_id == self.actor_id
                and (
                    op.expected.phase == self.phase
                    or (
                        op.value is None and self.actor_id in self.combat_fields.get("dead_ids", ())
                    )
                ),
                "Turn clock does not belong to this actual boundary",
            )
            if op.value is None:
                self.clocks.pop(identity)
                self._effect(identity, None, None, None)
            else:
                _require(
                    op.value.last_consumed_turn_serial == self.combat.turn_serial,
                    "Turn clock names another applied boundary",
                )
                self.clocks[identity] = op.value
            self._record("combat_duration_clock", identity, "update", op)
        elif kind is delta.EffectLifecycleUpdate:
            identity = op.identity
            _require(
                identity[0] in self.related
                and self.effects.get(identity) == op.expected_effect
                and self.lifecycle.get(identity) == op.expected_lifecycle
                and self.lineage.get(identity) == op.expected_lineage,
                "Turn effect identity, lineage or original clock differs",
            )
            self._effect(identity, op.effect, op.lineage, op.lifecycle)
            self._record("effect_lifecycle", identity, "update", op)
        elif kind is delta.EffectFollowUpCreate:
            identity = op.lifecycle.identity
            _require(
                identity[0] in self.related
                and op.ended_identity not in self.effects
                and ("effect_lifecycle", op.ended_identity, "update") in self.seen
                and identity not in self.effects,
                "Turn follow-up must belong to an ended instance",
            )
            self._effect(identity, op.effect, op.lineage, op.lifecycle)
            self._record("effect_follow_up", identity, "create", op)
        elif kind is delta.ConcentrationUpdate:
            source = op.source_id
            _require(
                source in self.actors
                and (
                    source == self.actor_id or any(i[0] == self.actor_id for i in op.expected_chain)
                )
                and tuple(self.chains.get(source, ())) == op.expected_chain
                and all(i[1] == op.expected_effect_id for i in op.expected_chain)
                and self.rounds.get(source) == op.expected_rounds
                and self.actors[source].concentration_effect_id == op.expected_effect_id,
                "Turn concentration does not match a related guarded group",
            )
            if op.chain:
                self.chains[source], self.rounds[source] = list(op.chain), op.rounds
            else:
                self.chains.pop(source)
                self.rounds.pop(source)
            self.actor_fields[source]["concentration_effect_id"] = op.effect_id
            self._record("hold_concentration", source, "update", op)
        else:
            self._shield(op)

    def _shield(self, op):
        """Adopt the existing typed reaction-effect graph by its complete identity."""
        old, new = op.expected, op.value
        _require(
            old is not None
            and op.owner_id in self.related
            and op.actor_ids == self.combat.initiative_ids,
            "Turn reaction effect is outside the actual phase scope",
        )
        identity = old.expiry_identity
        response = next((r for r in self.reactions if r.effect_identity == identity), None)
        _require(
            self.effects.get(identity) == old.effect
            and self.lineage.get(identity) == old.lineage
            and self.reaction_expiry.get(op.owner_id) == [identity]
            and old.owner_dead == (op.owner_id in self.combat.dead_ids)
            and (response_state(response) if response else None) == old.response,
            "Turn reaction graph differs from the fixed scope",
        )
        died = op.owner_id in self.combat_fields.get("dead_ids", ()) and not old.owner_dead
        actual_expiry = self.phase == "turn_start" and op.owner_id == self.actor_id
        _require(
            (new is None and (actual_expiry or died))
            or (new is not None and died and new.owner_dead),
            "Turn reaction edit does not match its actual expiry or adopted death",
        )
        if response is not None:
            self.reactions.remove(response)
        if new is None:
            self._effect(identity, None, None, None)
            self.reaction_expiry.pop(op.owner_id)
        elif new.response is not None:
            self.reactions.append(new.response.response())
        self._record("shield_graph", identity, "update", op)

    def apply(self, op):
        """Project one closed typed operation and verify the affected references."""
        kind = type(op)
        _require(
            getattr(op, "combat_id", self.combat.combat_id) == self.combat.combat_id,
            "Turn edit belongs to another encounter",
        )
        if kind is delta.HPDelta:
            self._actor(op.target_id, "hp_current", op.expected_hp, op.resulting_hp)
        elif kind is delta.TempHPSet:
            self._actor(op.target_id, "temp_hp", op.expected_temp_hp, op.temp_hp)
        elif kind is delta.ConditionsUpdate:
            self._actor(op.target_id, "conditions", op.expected, op.value)
        elif kind is delta.DamageAttributionUpdate:
            _require(op.value is None or op.value in self.actors, "Turn damage source is absent")
            self._actor(op.target_id, "last_damaged_by", op.expected, op.value)
        elif kind in (delta.DeathStateUpdate, delta.ActionBudgetUpdate):
            actor_id = op.target_id if kind is delta.DeathStateUpdate else op.actor_id
            for field in type(op.value).model_fields:
                self._actor(actor_id, field, getattr(op.expected, field), getattr(op.value, field))
        elif kind is delta.TurnUpdate:
            for field in delta.TurnState.model_fields:
                before, after = getattr(op.expected, field), getattr(op.value, field)
                marker = (self.combat.round_number, self.actor_id)
                _require(
                    before == after
                    or (field, after, self.phase)
                    in {
                        ("last_ended_turn", marker, "turn_end"),
                        ("monster_turn_start_done", marker, "turn_start"),
                    },
                    "Rule phase moved or replaced the SM's actual boundary",
                )
                self._combat(field, before, after)
        elif kind is delta.MovementLedgerUpdate:
            _require(
                op.actor_id == self.actor_id and self.ledgers[op.actor_id] == op.expected,
                "Turn movement ledger does not belong to the current actor",
            )
            self.ledgers[op.actor_id] = op.value
            self._record("ledger", op.actor_id, "movement_ledgers", json_value(op.value))
        elif kind is delta.DamageSequenceUpdate:
            _require(op.value >= op.expected, "Damage sequence cannot move backwards")
            self._combat("damage_instance_sequence", op.expected, op.value)
        elif kind is delta.ProcessedDamageUpdate:
            _require(
                op.expected <= op.value
                and all(a in self.related for a, _ in op.value - op.expected),
                "Turn processed damage records are outside scope",
            )
            self._combat("processed_zero_hp_damage_instances", op.expected, set(op.value))
        elif kind is delta.DeathLedgerUpdate:
            added = op.dead_ids - op.expected_dead_ids
            records = op.records[len(op.expected_records) :]
            _require(
                op.expected_dead_ids <= op.dead_ids
                and added <= self.related
                and op.records[: len(op.expected_records)] == op.expected_records
                and {record.target_id for record in records} == added
                and len(records) == len(added)
                and all(
                    record.location_id == self.before.scene_state.scene_id
                    and record.target_kind == self.actors[record.target_id].entity_type.lower()
                    and (record.killer_id is None or record.killer_id in self.actors)
                    for record in records
                ),
                "Turn death ledger changed history or contains an unrelated actor",
            )
            self._combat("dead_ids", op.expected_dead_ids, set(op.dead_ids))
            self._combat("deaths_recorded", op.expected_records, list(op.records))
        elif kind is delta.PendingReactionUpdate:
            _require(
                op.owner_id in self.actors
                and (
                    (self.phase == "turn_start" and op.owner_id == self.actor_id)
                    or (
                        self.phase == "turn_end"
                        and all(
                            getattr(rule, "mover_id", None) == self.actor_id for rule in op.expected
                        )
                    )
                ),
                "Turn reaction declaration belongs to another turn",
            )
            self._combat("pending_reactions", op.expected, list(op.value))
        elif kind is delta.SapMarksUpdate:
            expected = {mark.target_id: mark.source_id for mark in op.expected}
            value = {mark.target_id: mark.source_id for mark in op.value}
            _require(
                expected.keys() <= self.actors.keys()
                and set(expected.values()) <= self.actors.keys()
                and all(expected.get(target) == source for target, source in value.items())
                and all(
                    expected[target] == self.actor_id for target in expected.keys() - value.keys()
                )
                and self.phase == "turn_start",
                "Turn Sap edits refer to another actor or boundary",
            )
            self._combat("sap_marks", expected, value)
        elif kind in (
            delta.CombatDurationClockUpdate,
            delta.EffectLifecycleUpdate,
            delta.EffectFollowUpCreate,
            delta.ConcentrationUpdate,
            delta.ShieldStateTransition,
        ):
            self._effect_update(op)
        else:
            _require(False, "Rule phase supplied an unsupported typed owner edit")

    def finish(self, candidate):
        """Require the entire candidate to match guarded edits and valid life references."""
        combat = self.combat.model_copy(
            update={
                **self.combat_fields,
                "movement_ledgers": self.ledgers,
                "conditions_by_effect": tuple(self.lineage.values()),
                "effect_lifecycles": tuple(self.lifecycle.values()),
                "concentration_chain": self.chains,
                "concentration_rounds_remaining": self.rounds,
                "active_reaction_responses": self.reactions,
                "reaction_effects_pending_expiry": self.reaction_expiry,
            }
        )
        if self.phase == "turn_end":
            _require(
                combat.last_ended_turn == (combat.round_number, self.actor_id),
                "The actual TurnEnd needs its consumed boundary marker",
            )
        actors = tuple(
            actor.model_copy(update=self.actor_fields[identity])
            for identity, actor in self.actors.items()
        )
        _require(
            all(actor.is_alive == (actor.entity_id not in combat.dead_ids) for actor in actors),
            "Adopted life facts disagree with the encounter ledger",
        )
        expected = self.before.model_copy(
            update={
                "character_states": actors,
                "combat_state": combat,
                "effect_states": tuple(self.effects.values()),
                "duration_clocks": tuple(self.clocks.values()),
            }
        )
        try:
            expected = type(expected).model_validate(expected)
        except ValidationError as exc:
            raise StateMachineError(
                "invalid_rule_result", "Turn candidate violates its schema"
            ) from exc
        if expected != candidate:
            different = [
                field
                for field in type(expected).model_fields
                if getattr(expected, field) != getattr(candidate, field)
            ]
            _require(
                False, f"Turn candidate differs from its guarded delta: {', '.join(different)}"
            )
        # Effects checks the enclosing group before writes and adopts its retained members
        # after the guarded instance removals.
        changes = sorted(self.changes, key=lambda change: change[0] == "hold_concentration")
        return expected, tuple(changes)


def _same(actual, expected):
    """Compare ordered fields across the DTO tuple and list representations."""
    if isinstance(actual, list) and isinstance(expected, tuple):
        return actual == list(expected)
    return actual == expected


def phase_changes(snapshot, candidate, state_delta, actor_id, phase):
    """Validate and project typed consequences for one fixed phase, without writing."""
    edits = _PhaseEdits(snapshot, actor_id, phase)
    for op in state_delta.operations:
        edits.apply(op)
    return edits.finish(candidate)

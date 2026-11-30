"""Adopt bound Engine TurnStart life deltas without resolving combat rules again."""

from dataclasses import dataclass

from dnd5e_engine import evaluation_delta as delta
from dnd5e_engine.evaluation_burning import BURNING_DAMAGE_SOURCE, burning_turn_input
from dnd5e_engine.events import TurnPhase

from .damage_adoption import DAMAGE_OPERATIONS, json_value
from .errors import StateMachineError


@dataclass(frozen=True, slots=True)
class BurningPhaseProof:
    """Actual entrant membership and ordered RE event references."""

    damage_sources: tuple[tuple[str, str], ...]
    damage_instances: tuple[tuple[str, str, str], ...]
    save_targets: frozenset[str]
    entered: frozenset[str]
    death_events: tuple[tuple[str, str, str | None], ...]
    skip_phases: frozenset[tuple[int, str]]


@dataclass(frozen=True, slots=True)
class BurningLifeAdoption:
    """Guarded owner edits and structural facts for the shared turn handoff."""

    changes: tuple
    conditions: dict
    newly_dead: frozenset[str]
    verified_skips: frozenset[tuple[int, str]]


def _invalid(message):
    """Reject a malformed effect proposal before any owner field is staged."""
    raise StateMachineError("invalid_rule_result", message)


def inspect_burning_phases(snapshot, result, loader, packets):
    """Bind one selected Burning source to each actual, ordered target entry.

    The Engine owns dice, damage balances and death-save outcomes. This check
    relates its events to the fixed effect instances, actors and phase IDs.
    """
    try:
        _, applications = burning_turn_input(snapshot, loader)
    except ValueError as exc:
        raise StateMachineError("invalid_rule_result", str(exc)) from exc
    actors = {actor.entity_id: actor for actor in snapshot.character_states}
    dead = set(snapshot.combat_state.dead_ids)
    damage_sources = []
    damage_instances = []
    save_targets = set()
    deaths = []
    skips = set()
    sequence = snapshot.combat_state.damage_instance_sequence
    end_phases = {
        (event.round_number, event.actor_id)
        for event in result.proposed_events
        if type(event) is TurnPhase and event.phase == "turn_end"
    }
    for (actor_id, round_number), packet in packets.items():
        if actor_id not in actors or actor_id in dead:
            _invalid("TurnStart refers to an absent or already dead entrant")
        applications_for_actor = applications.get(actor_id)
        damages = [event for event in packet if event.type == "damage_applied"]
        saves = [event for event in packet if event.type == "death_save_rolled"]
        started = [event for event in packet if event.type == "death_save_started"]
        if len(damages) > 1 or len(saves) > 1 or len(started) > 1:
            _invalid("TurnStart repeated a damage or death-save packet")
        if saves:
            if (started and packet.index(started[0]) > packet.index(saves[0])) or (
                damages and packet.index(saves[0]) > packet.index(damages[0])
            ):
                _invalid("TurnStart death save does not belong to the entered actor")
            save_targets.add(actor_id)
        elif started:
            _invalid("TurnStart began a death save without its result")
        for event in packet:
            if (
                event.type
                not in {
                    "damage_applied",
                    "death_save_started",
                    "death_save_rolled",
                    "unconscious",
                    "condition_applied",
                    "condition_removed",
                    "stabilized",
                    "death",
                }
                or getattr(event, "target_id", None) != actor_id
            ):
                _invalid("TurnStart proposed a consequence outside its entered actor")
        packet_deaths = [event for event in packet if event.type == "death"]
        if len(packet_deaths) > 1:
            _invalid("TurnStart repeated an actor death event")
        death_in_packet = packet_deaths[0] if packet_deaths else None
        if damages:
            event = damages[0]
            if (
                applications_for_actor is None
                or death_in_packet is not None
                and packet.index(death_in_packet) < packet.index(event)
            ):
                _invalid("Burning damage lacks an eligible selected application")
            source_id = applications_for_actor.source_id
            sequence += 1
            instance = f"damage:{sequence}:{source_id}:{actor_id}"
            if (
                event.source_actor_id != source_id
                or event.source_id != BURNING_DAMAGE_SOURCE
                or event.source_parent_id is not None
                or event.damage_instance_id != instance
                or event.damage_type != "fire"
                or event.is_crit
                or event.amount < 0
            ):
                _invalid("Burning damage differs from the bound source or instance")
            damage_sources.append((source_id, actor_id))
            damage_instances.append((actor_id, source_id, instance))
        if death_in_packet is not None:
            killer = applications_for_actor.source_id if damages else None
            deaths.append(
                (actor_id, death_in_packet.reason, killer if killer != actor_id else None)
            )
            dead.add(actor_id)
        if (round_number, actor_id) in end_phases and (
            actor_id in save_targets
            or any(event.type in {"unconscious", "death", "condition_applied"} for event in packet)
        ):
            skips.add((round_number, actor_id))
    if result.rng_transition.state_changed != bool(save_targets or damage_instances):
        _invalid("TurnStart RNG transition differs from its recorded rolls")
    return BurningPhaseProof(
        tuple(damage_sources),
        tuple(damage_instances),
        frozenset(save_targets),
        frozenset(actor_id for actor_id, _ in packets),
        tuple(deaths),
        frozenset(skips),
    )


def life_delta_changes(snapshot, result, proof, *, effect_targets=()):
    """Guard typed RE postvalues against fixed owners and ordered event references."""
    actors = {actor.entity_id: actor for actor in snapshot.character_states}
    combat = snapshot.combat_state
    damage_targets = {target for target, _, _ in proof.damage_instances}
    last_external_source = {}
    for target, source, _ in proof.damage_instances:
        if target != source:
            last_external_source[target] = source
    life_targets = damage_targets | proof.save_targets
    allowed_conditions = life_targets | set(effect_targets)
    indexed = {}
    for op in result.state_delta.operations:
        if type(op) in (*DAMAGE_OPERATIONS, delta.ConditionsUpdate):
            owner = getattr(op, "target_id", getattr(op, "combat_id", None))
            key = (type(op), owner)
            if key in indexed:
                _invalid("Burning proposed duplicate life or damage operations")
            indexed[key] = op
    used = set()
    changes = []
    conditions = {}

    def take(kind, owner):
        """Consume at most one typed owner operation from the indexed proposal."""
        key = (kind, owner)
        op = indexed.get(key)
        if op is not None:
            used.add(key)
        return op

    for actor_id, actor in actors.items():
        hp = take(delta.HPDelta, actor_id)
        if hp is not None:
            if (
                actor_id not in life_targets
                or hp.expected_hp != actor.hp_current
                or hp.resulting_hp > actor.hp_max
                or hp.resulting_hp == actor.hp_current
            ):
                _invalid("Burning HP Delta changes an unrelated or unguarded actor")
            changes.append(("actor", actor_id, "hp_current", hp.resulting_hp))
        temp = take(delta.TempHPSet, actor_id)
        if temp is not None:
            if (
                actor_id not in damage_targets
                or temp.expected_temp_hp != actor.temp_hp
                or temp.temp_hp == actor.temp_hp
            ):
                _invalid("Burning temporary HP changes an unrelated or unguarded actor")
            changes.append(("actor", actor_id, "temp_hp", temp.temp_hp))
        attribution = take(delta.DamageAttributionUpdate, actor_id)
        expected_source = last_external_source.get(actor_id)
        if attribution is not None:
            if (
                expected_source is None
                or attribution.expected != actor.last_damaged_by
                or attribution.value != expected_source
                or attribution.value == attribution.expected
            ):
                _invalid("Burning attribution differs from its ordered source events")
            changes.append(("actor", actor_id, "last_damaged_by", attribution.value))
        elif expected_source is not None and expected_source != actor.last_damaged_by:
            _invalid("Burning omitted its changed source attribution")
        death = take(delta.DeathStateUpdate, actor_id)
        if death is not None:
            if (
                actor_id not in life_targets
                or death.expected.is_alive != actor.is_alive
                or death.expected.death_saves != actor.death_saves
                or death.value == death.expected
            ):
                _invalid("Burning death state changes an unrelated or unguarded actor")
            changes.extend(
                ("actor", actor_id, field, json_value(getattr(death.value, field)))
                for field in type(death.value).model_fields
            )
        condition = take(delta.ConditionsUpdate, actor_id)
        if condition is not None:
            if (
                actor_id not in allowed_conditions
                or condition.expected != tuple(actor.conditions)
                or condition.value == condition.expected
            ):
                _invalid("Burning conditions change an unrelated or unguarded actor")
            conditions[actor_id] = condition.value
            changes.append(("actor", actor_id, "conditions", json_value(condition.value)))

    condition_events = {}
    for event in result.proposed_events:
        if event.type in {"condition_applied", "condition_removed"}:
            if event.target_id not in actors:
                _invalid("TurnStart condition event refers to an absent actor")
            condition_events.setdefault(
                event.target_id, {"condition_applied": set(), "condition_removed": set()}
            )[event.type].add(event.condition)
    for actor_id in set(conditions) | set(condition_events):
        before = {record.condition for record in actors[actor_id].conditions}
        after = {
            record.condition for record in conditions.get(actor_id, actors[actor_id].conditions)
        }
        emitted = condition_events.get(actor_id, {})
        if not after - before <= emitted.get(
            "condition_applied", set()
        ) or not before - after <= emitted.get("condition_removed", set()):
            _invalid("TurnStart condition Delta differs from its emitted condition events")

    sequence = take(delta.DamageSequenceUpdate, combat.combat_id)
    if (
        bool(sequence) != bool(proof.damage_instances)
        or sequence is not None
        and (
            sequence.expected != combat.damage_instance_sequence
            or sequence.value != combat.damage_instance_sequence + len(proof.damage_instances)
        )
    ):
        _invalid("Burning damage sequence differs from actual damage events")
    if sequence is not None:
        changes.append(("combat", combat.combat_id, "damage_instance_sequence", sequence.value))
    processed = take(delta.ProcessedDamageUpdate, combat.combat_id)
    if processed is not None:
        possible = {(target, instance) for target, _, instance in proof.damage_instances}
        if (
            processed.expected != combat.processed_zero_hp_damage_instances
            or not processed.expected <= processed.value
            or not processed.value - processed.expected <= possible
            or processed.value == processed.expected
        ):
            _invalid("Burning processed damage IDs differ from actual packets")
        changes.append(
            (
                "combat",
                combat.combat_id,
                "processed_zero_hp_damage_instances",
                json_value(processed.value),
            )
        )
    ledger = take(delta.DeathLedgerUpdate, combat.combat_id)
    newly_dead = frozenset()
    if ledger is not None:
        new_records = ledger.records[len(ledger.expected_records) :]
        new_events = proof.death_events
        if (
            ledger.expected_dead_ids != combat.dead_ids
            or ledger.expected_records != tuple(combat.deaths_recorded)
            or ledger.records[: len(ledger.expected_records)] != ledger.expected_records
            or not ledger.expected_dead_ids <= ledger.dead_ids
            or len(new_records) != len(new_events)
            or tuple((record.target_id, record.reason, record.killer_id) for record in new_records)
            != new_events
            or ledger.dead_ids - ledger.expected_dead_ids
            != {record.target_id for record in new_records}
            or not new_records
            or any(
                record.target_id not in actors
                or record.location_id != snapshot.scene_state.scene_id
                or record.target_kind != actors[record.target_id].entity_type.lower()
                for record in new_records
            )
        ):
            _invalid("Burning death ledger differs from its ordered death events")
        newly_dead = ledger.dead_ids - ledger.expected_dead_ids
        changes.extend(
            (
                ("combat", combat.combat_id, "dead_ids", json_value(ledger.dead_ids)),
                ("combat", combat.combat_id, "deaths_recorded", json_value(ledger.records)),
            )
        )
    elif proof.death_events:
        _invalid("Burning death event lacks its typed death ledger")
    for actor_id in newly_dead:
        death = indexed.get((delta.DeathStateUpdate, actor_id))
        if death is None or death.value.is_alive:
            _invalid("Burning recorded death lacks its typed actor state")
    for (kind, actor_id), op in indexed.items():
        if kind is delta.DeathStateUpdate and not op.value.is_alive and actor_id not in newly_dead:
            _invalid("Burning actor death lacks its typed death ledger")
    if set(indexed) != used:
        _invalid("Burning proposed an unverified life or damage operation")
    return BurningLifeAdoption(
        tuple(changes),
        conditions,
        frozenset(newly_dead),
        proof.skip_phases,
    )

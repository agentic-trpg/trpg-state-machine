"""Pinned history-free evaluator projection and controlled component delta adapter."""

import copy
import json
from dataclasses import asdict

from dnd5e_engine import evaluation_delta as delta
from dnd5e_engine.damage_rules import damage_balances, with_event_condition
from dnd5e_engine.death_saves import DeathSaveState
from dnd5e_engine.effect_identity import effect_reference
from dnd5e_engine.effect_lifecycle import concentration_rounds_after_turn_end
from dnd5e_engine.evaluation import AttackStageFactError, evaluate
from dnd5e_engine.evaluation_actor import combatant
from dnd5e_engine.evaluation_attack import (
    attack_request_fact_needs,
    attack_resolution_fact_needs,
    prepare_attack_dice_stage,
)
from dnd5e_engine.evaluation_availability import (
    ActionAvailabilityRequest,
    ActionAvailabilityResult,
    AttackHitPreview,
    availability_attack_request_fact_needs,
    query_action_availability,
)
from dnd5e_engine.evaluation_burning import (
    BURNING_DAMAGE_SOURCE,
    BURNING_EFFECT_ID,
    burning_turn_input,
)
from dnd5e_engine.evaluation_check_facts import AttackVisualEffectFact, CreatureSightFact
from dnd5e_engine.evaluation_checks import check_fact_needs
from dnd5e_engine.evaluation_contracts import (
    ATTACK_RESOLUTION_SCHEMA_VERSION,
    CAST_ACTIVITY_SCHEMA_VERSION,
    CHARGED_ITEM_SCHEMA_VERSION,
    CONDITION_CHOICE_SCHEMA_VERSION,
    FAERIE_FIRE_SCHEMA_VERSION,
    IDENTIFY_ACTIVITY_SCHEMA_VERSION,
    MATERIAL_SPELL_SCHEMA_VERSION,
    MULTI_SPELL_SCHEMA_VERSION,
    SAVE_ROLL_BONUS_SCHEMA_VERSION,
    STAFF_CAST_SCHEMA_VERSION,
    WARD_SPELL_SCHEMA_VERSION,
    CheckPayload,
    CombatClosePayload,
    ExplorationCastActivityPayload,
    ExplorationEnvironmentalSpellCastPayload,
    ExplorationItemUsePayload,
    ExplorationMultiSpellCastPayload,
    ExplorationSpellCastPayload,
    ItemUsePayload,
    MultiSpellWillingnessChoice,
    ReadVersion,
    RuleError,
    RuleEvaluationRequest,
    RuleEvaluationResult,
    SaveCoverObstacle,
    SaveGeometryFact,
    SavePayload,
    SpellWillingnessChoice,
)
from dnd5e_engine.evaluation_effect_turn import effect_turn_support_failure, is_poison_turn_effect
from dnd5e_engine.evaluation_environmental_spells import (
    EnvironmentalSpellPreparation,
    EnvironmentalSpellWorldNeeds,
    environmental_spell_world_needs,
    prepare_environmental_spell,
)
from dnd5e_engine.evaluation_haste import has_haste_effects, haste_speed
from dnd5e_engine.evaluation_hold_poison_turn import hold_poison_source
from dnd5e_engine.evaluation_movement import timed_walk_bonuses, walk_speed
from dnd5e_engine.evaluation_preflight import (
    AttackAdmission,
    attack_position_occupants,
    template_support_failure,
)
from dnd5e_engine.evaluation_reaction_state import OpportunityAttackState, OpportunityDeclineState
from dnd5e_engine.evaluation_region_effect import supports_fixed_combat_regions
from dnd5e_engine.evaluation_rng import RNGState
from dnd5e_engine.evaluation_ruleset import (
    RulesetBinding,
    RulesetBindingError,
    get_default_ruleset,
    verify_ruleset,
)
from dnd5e_engine.evaluation_saves import save_geometry_need, save_roll_bonus_need
from dnd5e_engine.evaluation_shield import (
    has_shield,
    plain_shield,
    shield_graph,
    shield_support_failure,
)
from dnd5e_engine.evaluation_shield_delta import ShieldStateTransition
from dnd5e_engine.evaluation_speed_effects import (
    has_speed_effects,
    speed_cast_support_failure,
    speed_effect_support_failure,
    speed_with_effects,
    spell_attack_has_speed_effect,
)
from dnd5e_engine.evaluation_spell_termination import (
    SPELL_TERMINATION_SCHEMA_VERSION,
    SpellEndFacts,
    cast_termination_needs,
)
from dnd5e_engine.evaluation_spells import ordinary_spell_mechanism
from dnd5e_engine.evaluation_state import (
    CharacterStateV2,
    CombatSnapshot,
    ConditionRecord,
    MovementLedgerState,
    NonCombatSnapshot,
)
from dnd5e_engine.events import (
    ConcentrationDropped,
    ConditionApplied,
    ConditionRemoved,
    DashTaken,
    EffectExpired,
    HealingApplied,
    IntentSubmitted,
    RoundEnded,
    Unconscious,
)
from dnd5e_engine.movement import project_speeds, speed_for_mode
from dnd5e_engine.outcome_rules import derive_ended_reason
from dnd5e_engine.rules.conditions import (
    active_condition_names,
    conditions_block_actions,
    exhaustion_level_of,
)
from dnd5e_engine.spatial import cover_ray_cells
from dnd5e_engine.turn_rules import (
    next_turn_index,
    ordinary_action_payment,
    reset_turn_budget,
)
from pydantic import ValidationError

from .combat import DND_RULESET, _remap, process_id, validate_foundation
from .combat_movement import ordinary_walk_changes, reactive_walk_route_changes, require_walk_route
from .combat_regions import adopt_combat_region_edges, adopt_combat_region_turn_start
from .concentration_adoption import (
    concentration_release_changes,
    effect_identity,
    require_effect_applied,
)
from .damage_adoption import (
    DAMAGE_OPERATIONS,
    adopt_damage_operation,
    adopt_death_ledger,
    adopt_death_state,
    damage_result_balances,
    json_value,
    ordinary_damage_target,
    validate_damage_result,
)
from .dnd_checks import check_changes
from .dnd_closure import closure_changes
from .dnd_saves import save_changes
from .errors import StateMachineError
from .exploration_spell_adoption import (
    casting_activity_changes,
    charged_item_changes,
    environmental_spell_changes,
    exploration_spell_changes,
    multi_exploration_spell_changes,
    ward_exploration_spell_changes,
)
from .haste_adoption import (
    HASTE_LIFECYCLE_OPERATIONS,
    haste_attack_admission,
    haste_cast_admission,
    haste_pass_admission,
    lethargy_pass_expiry,
)
from .package import canonical_json
from .rest_activity import rest_changes
from .rule_sight import read_creature_sight
from .scoped_reads import scoped_read
from .session_access import _binding
from .shield_adoption import (
    SHIELD_OPS,
    UnsupportedShieldKnockout,
    shield_changes,
    shield_combat_fields,
)
from .spatial import SpatialPosition
from .speed_effect_adoption import speed_effect_pass_admission
from .spell_adoption import ordinary_spell_changes


def _invalid(message):
    """Raise a rules adapter validation error."""
    raise StateMachineError("invalid_rule_result", message)


class UnsupportedEffectConsequence(Exception):
    """A Hold Person attack reaches a zero-HP life consequence outside adoption."""


def _hold_source(snapshot):
    """Select the caster of a complete Hold Person group in the fixed encounter input."""
    state = snapshot.combat_state
    if (
        snapshot.snapshot_schema_version != "engine-snapshot/20"
        or not snapshot.effect_states
        or len(state.concentration_chain) != 1
    ):
        return None
    source, chain = next(iter(state.concentration_chain.items()))
    identities = {effect_identity(effect) for effect in snapshot.effect_states}
    if not (
        len(chain) == len(identities) == len(snapshot.effect_states) and set(chain) == identities
    ):
        return None
    if chain == [(source, "effect:hold-person", f"cast:hold-person:{source}")]:
        anchor = snapshot.effect_states[0]
        if anchor.lifecycle is None and anchor.flags.get("concentration_anchor") is True:
            return source
    if all(
        effect.target_id != source
        and effect.id == "effect:paralyzed"
        and effect.lifecycle is not None
        and effect.lifecycle.source_id == source
        and effect.lifecycle.source_kind == "spell"
        and effect.lifecycle.source_slug == "hold-person"
        for effect in snapshot.effect_states
    ):
        return source
    return None


def _poison_only(snapshot):
    """Recognize the typed Cunning Strike Poison clocks for bound RE admission."""
    return (
        snapshot.snapshot_schema_version == "engine-snapshot/20"
        and bool(snapshot.effect_states)
        and all(is_poison_turn_effect(effect) for effect in snapshot.effect_states)
    )


def _has_combat_effects(snapshot):
    """Check for effect graph components even if the current effect list is empty."""
    state = snapshot.combat_state
    return bool(
        snapshot.effect_states
        or state.concentration_chain
        or state.concentration_rounds_remaining
        or state.effect_lifecycles
        or state.conditions_by_effect
    )


def _declared_attack_target(request):
    """Resolve an aim's unique occupant from the fixed input, never the result events."""
    payload = request.payload
    if getattr(payload, "intent_type", None) != "attack" or payload.target_cell is None:
        return getattr(payload, "target_id", None)
    occupants = attack_position_occupants(
        request.state_snapshot.combat_state, request.actor_id, payload.target_cell
    )
    if payload.target_id is not None or len(occupants) > 1:
        _invalid("Position attack has an ambiguous or conflicting declared target")
    return occupants[0] if occupants else None


def delta_changes(
    request,
    result,
    *,
    effect_operations=(),
    effect_targets=(),
    turn_life_target=None,
    reviewed_region_damage=False,
    reaction_owner=None,
    reaction_target=None,
    turn_damage=None,
    turn_budget_actors=(),
    allow_empty=False,
):
    """Check pre-values and ownership for an attack, Pass or narrow potion Delta.

    A temporary candidate validates invariants; it is never persisted as a Snapshot.
    Whole-session OCC covers all Engine dependencies in this candidate API.
    """
    snapshot = request.state_snapshot
    item_use = type(request.payload) is ItemUsePayload
    turn_update = next(
        (op for op in result.state_delta.operations if type(op) is delta.TurnUpdate), None
    )
    turn_advanced = turn_update is not None
    if item_use and turn_advanced:
        _invalid("Potion cannot advance the current turn")
    data = snapshot.model_dump(mode="json")
    actors = {a["entity_id"]: a for a in data["character_states"]}
    combat = data["combat_state"]
    changes = []
    seen = set()
    consumed = False
    paid = False
    turn = (
        turn_update.value.current_turn_index
        if turn_advanced
        else snapshot.combat_state.current_turn_index
    )
    if not 0 <= turn < len(snapshot.combat_state.initiative_ids):
        _invalid("Turn delta is outside the encounter")
    budget_owners = {request.actor_id, snapshot.combat_state.initiative_ids[turn]}
    if getattr(request.payload, "intent_type", None) == "pass":
        budget_owners.update(
            event.actor_id for event in result.proposed_events if event.type == "turn_started"
        )
    budget_owners.update(turn_budget_actors)
    if reaction_owner is not None:
        budget_owners.add(reaction_owner)
    damage_source, damage_target = turn_damage or (reaction_owner, reaction_target)
    declared_target = damage_target or _declared_attack_target(request)
    affected_actors = budget_owners | {declared_target}
    if effect_operations:
        affected_actors.update(effect.target_id for effect in snapshot.effect_states)
        affected_actors.update(effect_targets)
    inventory = snapshot.inventory_state.model_dump(mode="json") if item_use else None

    if (
        getattr(request.payload, "intent_type", None) == "attack"
        and request.actor_id in snapshot.combat_state.party_ids
        and request.payload.stat_block_action_id is None
        and (not _has_combat_effects(snapshot) or reviewed_region_damage)
    ):
        target = next(
            (actor for actor in snapshot.character_states if actor.entity_id == declared_target),
            None,
        )
        if target is not None and ordinary_damage_target(snapshot.combat_state, target):
            source_id = request.payload.weapon_id or actors[request.actor_id]["weapon_in_hands"]
            rolls = [event for event in result.proposed_events if event.type == "attack_rolled"]
            if (
                source_id is None
                or len(rolls) != 1
                or rolls[0].attacker_id != request.actor_id
                or rolls[0].target_id != target.entity_id
                or rolls[0].is_opportunity_attack
                or rolls[0].is_hit
                != any(event.type == "damage_applied" for event in result.proposed_events)
            ):
                _invalid("Damage differs from the authorized weapon attack")
            validate_damage_result(
                request, result, target, source_id=source_id, is_crit=rolls[0].is_crit
            )

    def edit(component, identity, field, expected, value):
        """Validate one edit and update the isolated candidate and change list."""
        key = (component, identity, field)
        if key in seen:
            _invalid("Duplicate delta field")
        seen.add(key)
        current = actors[identity] if component == "actor" else combat
        # Set-valued schema fields have no serialization-order semantics.
        old = current[field]
        expected = json_value(expected)
        if field in ("dead_ids", "processed_zero_hp_damage_instances"):
            old = sorted(old)
            expected = sorted(expected)
        if old != expected:
            _invalid("Delta pre-value differs from authoritative input")
        current[field] = json_value(value)
        changes.append((component, identity, field, json_value(value)))

    for op in result.state_delta.operations:
        if type(op) in effect_operations:
            continue
        if effect_operations and type(op) is delta.ResourceUpdate:
            if (
                request.payload.intent_type != "cast_spell"
                or op.owner_id != request.actor_id
                or op.amount != -1
                or op.expected not in snapshot.resource_state.pools
                or op.expected.kind != "spell_slot"
                or op.expected.level != request.payload.slot_level
            ):
                _invalid("Effect cast payment differs from the bound caster")
            changes.append(("resource", op.owner_id, op.pool_id, (op.expected.current, 1)))
            continue
        if effect_operations and type(op) is delta.SlotSpendLedgerUpdate:
            if (
                request.payload.intent_type != "cast_spell"
                or op.owner_id != request.actor_id
                or op.combat_id != combat["combat_id"]
                or combat["expended_resources"].get(op.owner_id) != op.expected
            ):
                _invalid("Effect cast slot ledger differs from fixed combat")
            changes.append(("slot_ledger", op.owner_id, "expended_resources", op))
            continue
        if item_use and type(op) not in (
            delta.InventoryConsume,
            delta.HPDelta,
            delta.ActionBudgetUpdate,
        ):
            _invalid("Unsupported item-use consequence")
        if type(op) is delta.InventoryConsume:
            if not item_use or consumed or op.amount != 1:
                _invalid("Unexpected inventory consumption")
            consumed = True
            expected = op.expected.model_dump(mode="json")
            value = op.value.model_dump(mode="json")
            if (
                expected["instance_id"] != request.payload.instance_id
                or expected["owner_id"] != request.actor_id
                or expected["quantity"] != 1
                or expected["charges_remaining_per_unit"] != 1
                or not expected["accessible"]
                or value != {**expected, "quantity": 0}
                or expected not in inventory["entries"]
            ):
                _invalid("Item consumption differs from the selected potion")
            inventory["entries"] = [
                entry if entry["instance_id"] != expected["instance_id"] else value
                for entry in inventory["entries"]
            ]
            changes.append(("item", expected["instance_id"], "consume", expected))
            continue
        target = getattr(op, "target_id", None)
        actor_id = getattr(op, "actor_id", None)
        if target is not None and (
            target not in actors
            or (
                target != declared_target
                and not (
                    type(op) in (delta.DeathStateUpdate, delta.HPDelta, delta.ConditionsUpdate)
                    and target == turn_life_target
                )
                and not (
                    effect_operations
                    and type(op) is delta.ConditionsUpdate
                    and target in affected_actors
                )
            )
        ):
            _invalid("Damage/status delta must belong to the declared target")
        allowed_owners = budget_owners
        if type(op) is delta.ActionBudgetUpdate:
            # Damage can change the target's movement budget (e.g. unconscious),
            # even when a different Actor receives the next turn.
            allowed_owners = affected_actors
        if actor_id is not None and (actor_id not in actors or actor_id not in allowed_owners):
            _invalid("Action/movement delta actor is outside the authorized command")
        if hasattr(op, "combat_id") and op.combat_id != combat["combat_id"]:
            _invalid("Delta belongs to another combat")
        if item_use and type(op) is delta.HPDelta:
            if op.amount <= 0 or op.resulting_hp > actors[target]["hp_max"]:
                _invalid("Potion healing must increase HP within the actor maximum")
            edit("actor", target, "hp_current", op.expected_hp, op.resulting_hp)
        elif target == turn_life_target and target is not None and type(op) is delta.HPDelta:
            edit("actor", target, "hp_current", op.expected_hp, op.resulting_hp)
        elif turn_life_target is not None and type(op) is delta.DeathStateUpdate:
            adopt_death_state(op, edit)
        elif turn_life_target is not None and type(op) is delta.DeathLedgerUpdate:
            adopt_death_ledger(snapshot, op, turn_life_target, None, "character", edit)
        elif type(op) in DAMAGE_OPERATIONS:
            target_kind = actors.get(declared_target, {}).get("entity_type", "").lower()
            adopt_damage_operation(
                request,
                target_kind,
                op,
                edit,
                target_id=declared_target,
                source_id=damage_source,
            )
        elif type(op) in (delta.ActionBudgetUpdate, delta.TurnUpdate):
            if item_use and type(op) is delta.ActionBudgetUpdate:
                changed_budget = {
                    field
                    for field in type(op.value).model_fields
                    if getattr(op.expected, field) != getattr(op.value, field)
                }
                if op.actor_id == request.actor_id:
                    permitted = {"bonus_action_available", "bonus_action_taken_this_turn"}
                    if changed_budget != permitted:
                        _invalid("Potion changed an unrelated action budget")
                    paid = (
                        op.expected.bonus_action_available
                        and not op.expected.bonus_action_taken_this_turn
                        and not op.value.bonus_action_available
                        and op.value.bonus_action_taken_this_turn
                    )
                else:
                    _invalid("Potion changed another actor's budget")
            if type(op) is delta.TurnUpdate:
                if op.value.ended != op.expected.ended:
                    _invalid("Combat completion is not supported by this attack slice")
                for field in ("monster_turn_start_done", "last_ended_turn", "departed_actor_id"):
                    reference = getattr(op.value, field)
                    if reference is None or reference == getattr(op.expected, field):
                        continue
                    owner = reference if field == "departed_actor_id" else reference[1]
                    if owner not in actors or owner not in affected_actors:
                        _invalid("Changed turn reference is outside the authorized attack")
            component = "combat" if type(op) is delta.TurnUpdate else "actor"
            identity = combat["combat_id"] if component == "combat" else (target or actor_id)
            for field in type(op.value).model_fields:
                edit(
                    component,
                    identity,
                    field,
                    getattr(op.expected, field),
                    getattr(op.value, field),
                )
        elif type(op) is delta.ConditionsUpdate:
            edit("actor", target, "conditions", op.expected, op.value)
        elif type(op) is delta.MovementLedgerUpdate:
            if item_use and not turn_advanced:
                _invalid("Potion changed movement outside turn start")
            field = "movement_ledgers"
            if combat[field][actor_id] != json_value(op.expected):
                _invalid("Movement ledger pre-value differs")
            if (field, actor_id) in seen:
                _invalid("Duplicate movement ledger")
            seen.add((field, actor_id))
            combat[field][actor_id] = json_value(op.value)
            changes.append(("ledger", actor_id, field, json_value(op.value)))
        else:
            _invalid("Unrecognized delta operation")
    data.update(
        character_states=[actors[a.entity_id] for a in snapshot.character_states],
        combat_state=combat,
        **({"inventory_state": inventory} if item_use else {}),
    )
    try:
        CombatSnapshot.model_validate_json(canonical_json(data))
    except ValidationError as exc:
        raise StateMachineError(
            "invalid_rule_result", "Delta violates mechanical invariants"
        ) from exc
    if not changes and not allow_empty:
        _invalid("Event-only commit/version policy is not implemented")
    if item_use and (not consumed or not paid):
        _invalid("Potion use must consume its instance and bonus action")
    return tuple(changes)


def exploration_potion_changes(request, result):
    """Bind consumption and self-healing evidence to the exact selected bottle."""
    snapshot = request.state_snapshot
    actor_id = request.actor_id
    actor = next(a for a in snapshot.character_states if a.entity_id == actor_id)
    operations = result.state_delta.operations
    if len(operations) != 2 or {type(op) for op in operations} != {
        delta.InventoryConsume,
        delta.HPDelta,
    }:
        _invalid("Exploration potion must consume one bottle and heal its drinker")
    consume = next(op for op in operations if type(op) is delta.InventoryConsume)
    healing = next(op for op in operations if type(op) is delta.HPDelta)
    entry = next(
        (
            e
            for e in snapshot.inventory_state.entries
            if e.instance_id == request.payload.instance_id
        ),
        None,
    )
    if (
        entry is None
        or entry.owner_id != actor_id
        or entry.quantity != 1
        or entry.charges_remaining_per_unit != 1
        or not entry.accessible
        or consume.amount != 1
        or consume.expected != entry
        or consume.value != entry.model_copy(update={"quantity": 0})
    ):
        _invalid("Item consumption differs from the selected potion")

    expected_intent = IntentSubmitted(
        actor_id=actor_id, intent_type="use_item", target_id=actor_id, item_id=entry.item_slug
    )
    events = result.proposed_events
    if (
        len(events) != 2
        or events[0] != expected_intent
        or type(events[1]) is not HealingApplied
        or events[1].target_id != actor_id
        or events[1].amount <= 0
        or not result.rng_transition.state_changed
    ):
        _invalid("Exploration potion events or RNG differ from the expected profile")
    if (
        request.payload.target_id != actor_id
        or healing.target_id != actor_id
        or healing.expected_hp != actor.hp_current
        or healing.amount <= 0
        or healing.resulting_hp != min(actor.hp_max, actor.hp_current + events[1].amount)
    ):
        _invalid("Potion healing differs from the rolled event")
    return (
        ("item", entry.instance_id, "consume", entry.model_dump(mode="json")),
        ("actor", actor_id, "hp_current", healing.resulting_hp),
    )


_TURN_EVENTS = {"turn_phase", "turn_ended", "round_ended", "round_started", "turn_started"}


def closed_rounds(result):
    """Read the typed clock boundaries from a rule result in its proposed order."""
    return tuple(event for event in result.proposed_events if type(event) is RoundEnded)


def _supports_dying_pass_roster(snapshot, dying, *, allow_recorded_dead=False):
    """Admit one dying PC; plain Pass can skip already recorded deaths."""
    return (
        dying.entity_type == "Character"
        and dying.entity_id in snapshot.combat_state.party_ids
        and dying.is_alive
        and all(
            (allow_recorded_dead and actor.entity_id in snapshot.combat_state.dead_ids)
            or (actor.is_alive and actor.hp_current > 0)
            for actor in snapshot.character_states
            if actor.entity_id != dying.entity_id
        )
    )


def _dying_pass_actor(snapshot, actor_id):
    """Select the sole living zero-HP PC in a bounded plain Pass roster."""
    combat = snapshot.combat_state
    if (
        _has_combat_effects(snapshot)
        or combat.initiative_ids[combat.current_turn_index] != actor_id
    ):
        return None
    actor = next(
        (actor for actor in snapshot.character_states if actor.hp_current == 0 and actor.is_alive),
        None,
    )
    if actor is not None and _supports_dying_pass_roster(snapshot, actor, allow_recorded_dead=True):
        return actor
    return None


def _turn_handoff(
    combat, actor_id, turn, events, *, skipped_actor=None, newly_dead=(), death_round=None
):
    """Bind actual Turn and Round boundaries to the fixed initiative and verified deaths."""
    order = combat.initiative_ids
    index = combat.current_turn_index
    round_number = combat.round_number
    serial = combat.turn_serial
    dead = set(combat.dead_ids)
    expected_events = []
    if combat.last_ended_turn == (round_number, actor_id):
        _invalid("Pass repeats a completed Turn")
    closing = tuple(event.actor_id for event in events if event.type == "turn_ended")
    if (
        not closing
        or closing[0] != actor_id
        or (skipped_actor is not None and closing[1:].count(skipped_actor) != 1)
    ):
        _invalid("Pass lacks its outgoing TurnEnd or verified automatic skip")
    for step, outgoing in enumerate(closing):
        if order[index] != outgoing:
            _invalid("Turn end differs from the fixed initiative handoff")
        last_ended = (round_number, outgoing)
        expected_events.extend(
            [
                ("turn_phase", outgoing, "turn_end", round_number),
                ("turn_ended", outgoing, None, None),
            ]
        )
        if derive_ended_reason((), combat.party_ids, combat.encounter_ids, dead) in {
            "victory",
            "defeat_tpk",
        }:
            if step != len(closing) - 1:
                _invalid("Pass continues after the terminal TurnEnd")
            break
        next_turn = next_turn_index(order, dead, index + 1)
        if next_turn is None:
            _invalid("Turn lacks a living next turn")
        index, rollover = next_turn
        round_number += int(rollover)
        if rollover:
            expected_events.extend(
                [
                    ("round_ended", None, None, round_number - 1),
                    ("round_started", None, None, round_number),
                    ("turn_phase", None, "round_start", round_number),
                ]
            )
        expected_events.extend(
            [
                ("turn_started", order[index], None, None),
                ("turn_phase", order[index], "turn_start", round_number),
            ]
        )
        serial += 1
        if order[index] in newly_dead and (death_round is None or round_number == death_round):
            dead.add(order[index])
            if derive_ended_reason((), combat.party_ids, combat.encounter_ids, dead) in {
                "victory",
                "defeat_tpk",
            }:
                if step != len(closing) - 1:
                    _invalid("Pass continues after a terminal TurnStart death")
                break

    if (
        turn.value.current_turn_index != index
        or turn.value.round_number != round_number
        or turn.value.turn_serial != serial
        or turn.value.last_ended_turn != last_ended
        or turn.value.ended != combat.ended
        or turn.value.departed_actor_id != combat.departed_actor_id
        or turn.value.monster_turn_start_done != combat.monster_turn_start_done
    ):
        _invalid("Turn does not match the fixed initiative handoff")
    if [
        (
            event.type,
            getattr(event, "actor_id", None),
            getattr(event, "phase", None),
            getattr(event, "round_number", None),
        )
        for event in events
    ] != expected_events:
        _invalid("Turn lacks matching turn handoff events")
    return order[index]


def _turn_intent_scope(
    request,
    result,
    *,
    effect_operations=(),
    condition_changes=None,
    effect_movement=None,
    effect_speed=haste_speed,
    skipped_actor=None,
    newly_dead=(),
    death_round=None,
    start_damage=False,
    verified_skips=(),
):
    """Validate cast payment or explicit Pass handoff against the fixed turn."""
    snapshot = request.state_snapshot
    combat = snapshot.combat_state
    operations = result.state_delta.operations
    cast = request.payload.intent_type == "cast_spell"
    permitted = {delta.TurnUpdate, delta.ActionBudgetUpdate, delta.MovementLedgerUpdate}
    permitted.update(effect_operations)
    if cast:
        permitted.update({delta.ResourceUpdate, delta.SlotSpendLedgerUpdate})
    if any(type(op) not in permitted for op in operations):
        _invalid("Cast or Pass proposed a consequence outside its operation scope")

    actor_id = request.actor_id
    if combat.initiative_ids[combat.current_turn_index] != actor_id:
        _invalid("Cast or Pass actor does not own the fixed turn")
    actors = {actor.entity_id: combatant(actor) for actor in snapshot.character_states}
    outgoing = actors[actor_id]
    if cast:
        payment = ordinary_action_payment(outgoing)
        if not payment or outgoing.action_taken_this_turn:
            _invalid("Effect cast lacks an available ordinary Action")
        outgoing = outgoing.model_copy(update=payment)

    turns = [op for op in operations if type(op) is delta.TurnUpdate]
    advances = not cast
    if len(turns) != int(advances):
        _invalid("Cast or Pass omitted or duplicated its required turn transition")
    turn_events = [event for event in result.proposed_events if event.type in _TURN_EVENTS]
    if (
        not cast
        and not start_damage
        and delta.DeathStateUpdate not in effect_operations
        and outgoing.hp_current == 0
        and (
            result.rng_transition.state_changed
            or tuple(result.proposed_events)
            != (IntentSubmitted(actor_id=actor_id, intent_type="pass"), *turn_events)
        )
    ):
        _invalid("Dying actor Pass must only hand off the turn")
    actors[actor_id] = outgoing
    for target_id, value in (condition_changes or {}).items():
        actors[target_id] = actors[target_id].model_copy(update={"conditions": value})

    def speed(actor, mode):
        """Use the RE movement projection for the target's adopted effect or conditions."""
        if effect_movement is not None and actor.entity_id in effect_movement[0]:
            return effect_speed(actor, effect_movement[1], mode)
        return speed_for_mode(
            project_speeds(
                actor.base_speed,
                actor.movement_modes,
                condition_names=active_condition_names(actor.conditions),
                exhaustion_level=exhaustion_level_of(actor.conditions),
            ),
            mode,
        )

    ledgers = [op for op in operations if type(op) is delta.MovementLedgerUpdate]
    if advances:
        _turn_handoff(
            combat,
            actor_id,
            turns[0],
            turn_events,
            skipped_actor=skipped_actor,
            newly_dead=newly_dead,
            death_round=death_round,
        )
        automatic_endings = [event.actor_id for event in turn_events if event.type == "turn_ended"]
        end_phases = [
            (event.round_number, event.actor_id)
            for event in turn_events
            if event.type == "turn_phase" and event.phase == "turn_end"
        ]
        for turn_round, identity in end_phases[1:]:
            actor = actors[identity]
            if (
                identity != skipped_actor
                and identity not in newly_dead
                and (turn_round, identity) not in verified_skips
                and actor.hp_current > 0
                and not conditions_block_actions(active_condition_names(actor.conditions))
            ):
                _invalid("Pass skipped an actor without a verified action restriction")
        entries = [event.actor_id for event in turn_events if event.type == "turn_started"]
        if len(entries) == len(automatic_endings) and entries[-1] not in newly_dead:
            final = actors[entries[-1]]
            final_hp = next(
                (
                    op.resulting_hp
                    for op in operations
                    if type(op) is delta.HPDelta and op.target_id == final.entity_id
                ),
                final.hp_current,
            )
            if final_hp <= 0 or conditions_block_actions(active_condition_names(final.conditions)):
                _invalid("Pass stopped on a living actor without active-action eligibility")
        starters = set(entries)
        fresh = MovementLedgerState(spent_ft=0, distance_ft=0, active_mode="walk", dash_count=0)
        expected_ledgers = {
            identity: fresh for identity in starters if combat.movement_ledgers[identity] != fresh
        }
        if (
            len(ledgers) != len(expected_ledgers)
            or {op.actor_id: op.value for op in ledgers} != expected_ledgers
        ):
            _invalid("Cast or Pass changed movement outside the next turn reset")
        for identity, actor in actors.items():
            ledger = combat.movement_ledgers[identity]
            if identity in starters:
                actor = reset_turn_budget(actor, effective_speed=speed(actor, "walk"), attacks=1)
            else:
                actor = actor.model_copy(
                    update={
                        "movement_remaining": ledger.remaining(speed(actor, ledger.active_mode))
                    }
                )
            actors[identity] = actor.model_copy(update={"sneak_attack_spent_this_turn": False})
    elif turn_events or ledgers:
        _invalid("Effect cast proposed turn consequences without a turn transition")
    else:
        movement_targets = set(condition_changes or ())
        if effect_movement is not None:
            movement_targets.update(effect_movement[0])
        for target in movement_targets:
            actor = actors[target]
            ledger = combat.movement_ledgers[target]
            actors[target] = actor.model_copy(
                update={"movement_remaining": ledger.remaining(speed(actor, ledger.active_mode))}
            )

    fields = delta.AttackBudgetState.model_fields
    proposed_budgets = {
        op.actor_id: op.value.model_dump()
        for op in operations
        if type(op) is delta.ActionBudgetUpdate
    }
    expected_budgets = {}
    for actor in snapshot.character_states:
        identity = actor.entity_id
        values = {field: getattr(actors[identity], field) for field in fields}
        if any(values[field] != getattr(actor, field) for field in fields):
            expected_budgets[identity] = values
    if proposed_budgets != expected_budgets:
        _invalid("Cast or Pass changed budgets outside Action payment and turn reset")
    return tuple(event.actor_id for event in turn_events if event.type == "turn_started")


def _death_save_evidence(actor_id, previous, events):
    """Fold one typed death save and its consequences from the supplied counters."""
    state = DeathSaveState.from_dict(previous.model_dump()) if previous else DeathSaveState()
    first = not (state.successes or state.failures)
    if first and (
        not events or events[0].type != "death_save_started" or events[0].target_id != actor_id
    ):
        _invalid("Death save lacks its first-roll evidence")
    roll_index = int(first)
    if len(events) <= roll_index or events[roll_index].type != "death_save_rolled":
        _invalid("TurnStart lacks its death save roll")
    roll = events[roll_index]
    # Check the emitted outcome's counter fold. RE already resolved the roll itself.
    outcome = state.apply_save(
        roll.outcome in {"success", "crit_success"},
        roll.outcome in {"crit_success", "crit_failure"},
    )
    if roll.target_id != actor_id or (roll.running_successes, roll.running_failures) != (
        state.successes,
        state.failures,
    ):
        _invalid("Death save evidence has the wrong actor or prior counter progression")
    if outcome == "critical_success":
        state.reset()
    dead = outcome == "dead"
    final_events = events[roll_index + 1 :]
    if dead:
        if (
            len(final_events) != 1
            or final_events[0].type != "death"
            or final_events[0].target_id != actor_id
            or final_events[0].reason != "death_saves"
        ):
            _invalid("Terminal death save lacks its death event")
    elif outcome == "stabilized":
        if (
            len(final_events) != 1
            or final_events[0].type != "stabilized"
            or final_events[0].target_id != actor_id
        ):
            _invalid("Stable death save lacks its stabilization event")
    elif outcome == "critical_success":
        if tuple(final_events) != (
            ConditionRemoved(target_id=actor_id, condition="unconscious"),
            ConditionApplied(target_id=actor_id, condition="prone"),
        ):
            _invalid("Critical save lacks its unconscious removal and Prone evidence")
    elif final_events:
        _invalid("Nonterminal death save proposed unrelated consequences")
    return outcome, delta.DeathState(is_alive=not dead, death_saves=state.to_dict())


def _dying_pass_changes(request, result, dying):
    """Fold repeated eligible saves at actual TurnStart into one guarded life update."""
    operations = result.state_delta.operations
    initial = delta.DeathState(is_alive=True, death_saves=dying.death_saves)
    current = initial
    outcome = None
    death_round = None
    phases, _ = _turn_phase_payloads(
        result.proposed_events,
        request.actor_id,
        request.state_snapshot.combat_state.turn_serial,
    )
    for (actor_id, phase, round_number), packet in phases.items():
        if (
            actor_id == dying.entity_id
            and phase == "turn_start"
            and outcome not in {"critical_success", "dead", "stabilized"}
            and (current.death_saves is None or not current.death_saves.is_stable)
        ):
            outcome, current = _death_save_evidence(dying.entity_id, current.death_saves, packet)
            if outcome == "dead":
                death_round = round_number
        elif packet:
            _invalid("Dying Pass proposed a consequence outside its eligible TurnStart")
    life = [op for op in operations if type(op) is delta.DeathStateUpdate]
    expected = (
        [
            delta.DeathStateUpdate(
                kind="actor.death_state_update",
                target_id=dying.entity_id,
                expected=initial,
                value=current,
            )
        ]
        if initial != current
        else []
    )
    if life != expected or result.rng_transition.state_changed != (outcome is not None):
        _invalid("Dying actor state and RNG differ from its typed death-save evidence")
    ledgers = [op for op in operations if type(op) is delta.DeathLedgerUpdate]
    dead = outcome == "dead"
    if len(ledgers) != int(dead) or (
        dead
        and (
            ledgers[0].dead_ids - ledgers[0].expected_dead_ids != {dying.entity_id}
            or not ledgers[0].records
            or ledgers[0].records[-1].reason != "death_saves"
        )
    ):
        _invalid("Dying TurnStart death ledger differs from its resolved save")
    life_operations = (delta.DeathStateUpdate, delta.DeathLedgerUpdate)
    condition_changes = None
    if outcome == "critical_success":
        hp = [op for op in operations if type(op) is delta.HPDelta]
        conditions = [op for op in operations if type(op) is delta.ConditionsUpdate]
        actor_id = dying.entity_id
        expected = tuple(c for c in dying.conditions if c.condition != "unconscious")
        if not any(c.condition == "prone" for c in expected):
            expected += (
                ConditionRecord(
                    condition="prone",
                    source_entity_id="implied:revive",
                    scope="combat",
                    duration_rounds=None,
                    save_dc=None,
                    applied_round=0,
                    exhaustion_level=1,
                    source_effect_id=None,
                ),
            )
        if (
            len(hp) != 1
            or (hp[0].target_id, hp[0].expected_hp, hp[0].amount, hp[0].resulting_hp)
            != (actor_id, 0, 1, 1)
            or len(conditions) != 1
            or (conditions[0].target_id, conditions[0].value) != (actor_id, expected)
        ):
            _invalid("Critical save HP and conditions differ from the dying actor's restoration")
        life_operations += (delta.HPDelta, delta.ConditionsUpdate)
        condition_changes = {actor_id: expected}
    _turn_intent_scope(
        request,
        result,
        effect_operations=life_operations,
        condition_changes=condition_changes,
        newly_dead=(dying.entity_id,) if dead else (),
        death_round=death_round,
    )
    return delta_changes(request, result, turn_life_target=dying.entity_id)


def _concentration_cast_graph(request, result):
    """Select a single supported creation and bind its scope and paired slot operations."""
    snapshot = request.state_snapshot
    combat = snapshot.combat_state
    payload = request.payload
    operations = result.state_delta.operations
    graphs = [
        op for op in operations if type(op) in (delta.HoldPersonGraphCreate, delta.HasteGraphCreate)
    ]
    if not graphs:
        return None
    payments = [op for op in operations if type(op) is delta.ResourceUpdate]
    ledgers = [op for op in operations if type(op) is delta.SlotSpendLedgerUpdate]
    if len(graphs) != 1 or len(payments) != 1 or len(ledgers) != 1 or _has_combat_effects(snapshot):
        _invalid("Concentration cast requires one new graph and one paired slot spend")
    graph, payment, ledger = graphs[0], payments[0], ledgers[0]
    if (
        graph.combat_id != combat.combat_id
        or graph.source_id != request.actor_id
        or graph.spell_source_id != payload.spell_source_id
        or graph.slot_level != payload.slot_level
        or graph.actor_ids != combat.initiative_ids
        or graph.applied_turn_serial != combat.turn_serial
        or graph.applied_round != combat.round_number
        or (ledger.slot_kind, ledger.level) != (payment.expected.kind, payment.expected.level)
    ):
        _invalid("Concentration creation or payment differs from the bound cast")
    return graph


def _hold_cast_conditions(request, result, graph):
    """Bind cast evidence and every graph member to the selected living Humanoids."""
    payload = request.payload
    targets = payload.target_ids or (payload.target_id,)
    if (
        payload.spell_id != graph.spell_slug
        or targets[0] != payload.target_id
        or graph.selected_target_ids != targets
    ):
        _invalid("Hold Person graph differs from the selected targets")
    actors = {actor.entity_id: actor for actor in request.state_snapshot.character_states}
    for target in targets:
        actor = actors.get(target)
        if (
            actor is None
            or actor.creature_type != "humanoid"
            or not actor.is_alive
            or actor.hp_current <= 0
        ):
            _invalid("Hold Person target is not a living Humanoid")
    submitted = [event for event in result.proposed_events if event.type == "intent_submitted"]
    casts = [event for event in result.proposed_events if event.type == "spell_cast"]
    saves = [event for event in result.proposed_events if event.type == "save_rolled"]
    applied = [event for event in result.proposed_events if event.type == "effect_applied"]
    conditions = [
        (event.target_id, event.condition)
        for event in result.proposed_events
        if event.type == "condition_applied"
    ]
    failed = tuple(save.target_id for save in saves if not save.succeeded)
    if (
        len(submitted) != 1
        or submitted[0].actor_id != request.actor_id
        or submitted[0].intent_type != "cast_spell"
        or submitted[0].spell_id != graph.spell_slug
        or submitted[0].target_id != payload.target_id
        or [(cast.actor_id, cast.spell_id, cast.slot_level) for cast in casts]
        != [(request.actor_id, graph.spell_slug, graph.slot_level)]
        or tuple(save.target_id for save in saves) != targets
        or any(save.ability != "wis" or save.dc != graph.save_dc for save in saves)
        or tuple(entry.effect.target_id for entry in graph.entries)
        != (failed or (request.actor_id,))
        or len(applied) != len(graph.entries)
        or conditions
        != [
            (entry.effect.target_id, entry.condition.condition)
            for entry in graph.entries
            if entry.condition is not None
        ]
    ):
        _invalid("Hold Person cast evidence differs from its graph")
    for event, entry in zip(applied, graph.entries, strict=True):
        require_effect_applied(event, entry.effect)
    return {
        entry.effect.target_id: (*actors[entry.effect.target_id].conditions, entry.condition)
        for entry in graph.entries
        if entry.condition is not None
    }


def _concentration_cast_changes(request, result, graph):
    """Validate the typed cast and use the shared turn and component adoption checks."""
    if type(graph) is delta.HoldPersonGraphCreate:
        component = "hold_graph"
        condition_changes = _hold_cast_conditions(request, result, graph)
        effect_movement = None
    else:
        component = "haste_graph"
        haste_cast_admission(request, result, graph)
        condition_changes = None
        effect_movement = ((graph.target_id,), (graph.effect,))
    _turn_intent_scope(
        request,
        result,
        effect_operations=(type(graph),),
        condition_changes=condition_changes,
        effect_movement=effect_movement,
    )
    base = delta_changes(
        request, result, effect_operations=(type(graph),), effect_targets=condition_changes or ()
    )
    return (*base, (component, graph.source_id, "create", graph))


def _ordered_effect_pass_boundaries(request, result, lifecycles, *, source=None):
    """Check ordered Hold Person and Poison evidence at all actual Turn phases."""
    snapshot = request.state_snapshot
    combat = snapshot.combat_state
    phases, endings = _turn_phase_payloads(
        result.proposed_events, request.actor_id, combat.turn_serial
    )
    serials = {(actor, rnd): serial for actor, rnd, serial in endings}
    original = {record.identity: record.state for record in combat.effect_lifecycles}
    links = {record.identity: record.statuses for record in combat.conditions_by_effect}
    clocks = {
        effect_identity(effect): original.get(effect_identity(effect))
        for effect in snapshot.effect_states
    }
    original_chain = tuple(combat.concentration_chain.get(source, ()))
    chain = list(original_chain)
    original_remaining = combat.concentration_rounds_remaining.get(source)
    if clocks.keys() != links.keys() or (chain and original_remaining is None):
        _invalid("TurnEnd evidence requires the complete fixed effect graph")
    remaining = original_remaining
    verified_skips = set()
    rolled = False
    original_conditions = {
        actor.entity_id: tuple(actor.conditions) for actor in snapshot.character_states
    }
    conditions = dict(original_conditions)

    def verify_expiry(events, identity, reason):
        """Consume the exact effect and linked condition evidence at this boundary."""
        target, effect_id, origin = identity[:3]
        del clocks[identity]
        if identity in chain:
            chain.remove(identity)
        shared = {
            status for other in clocks if other[:2] == identity[:2] for status in links[other]
        }
        conditions[target] = tuple(
            condition
            for condition in conditions[target]
            if not (
                condition.source_effect_id == effect_id
                and condition.condition in links[identity]
                and condition.condition not in shared
            )
        )
        remaining_statuses = {condition.condition for condition in conditions[target]}
        expected = (
            EffectExpired(
                target_id=target,
                effect_id=effect_id,
                origin=origin,
                reason=reason,
                effect_instance_id=identity[3] if len(identity) == 4 else None,
            ),
            *(
                ConditionRemoved(target_id=target, condition=status)
                for status in links[identity]
                if status not in remaining_statuses
            ),
        )
        for event in expected:
            if next(events, None) != event:
                _invalid("Effect expiry lacks its ordered TurnEnd evidence")

    for (actor, phase, rnd), packet in phases.items():
        if phase == "turn_start":
            statuses = [
                status for identity in clocks if identity[0] == actor for status in links[identity]
            ]
            if conditions_block_actions(statuses):
                verified_skips.add((rnd, actor))
        if phase != "turn_end":
            if packet:
                _invalid("Turn effects were proposed outside a supported TurnEnd")
            continue
        events = iter(packet)
        serial = serials[actor, rnd]
        for identity, clock in tuple(clocks.items()):
            if clock is None or actor in combat.dead_ids:
                continue
            if clock.repeats_at(actor, serial):
                save = next(events, None)
                app = clock.application
                if (
                    save is None
                    or save.type != "save_rolled"
                    or (save.target_id, save.ability, save.dc)
                    != (actor, app.save_ability, app.save_dc)
                ):
                    _invalid("Effect repeat lacks its ordered TurnEnd save evidence")
                rolled = True
                clock = clocks[identity] = clock.repeated(serial)
                if save.succeeded:
                    verify_expiry(events, identity, "save_succeeded")
                    continue
            if clock.expires_at(actor, "end", serial, rnd):
                verify_expiry(events, identity, "duration")
        if actor == source and chain:
            remaining = concentration_rounds_after_turn_end(remaining)
            if remaining is None:
                for identity in tuple(chain):
                    if next(events, None) != ConcentrationDropped(
                        target_id=source, effect_name=identity[1]
                    ):
                        _invalid("Concentration duration lacks its ordered TurnEnd evidence")
                    verify_expiry(events, identity, "duration")
        if next(events, None) is not None:
            _invalid("TurnEnd contains an extra save or expiry event")

    changed = {
        identity: clocks.get(identity)
        for identity in links
        if identity not in clocks or clocks[identity] != original.get(identity)
    }
    proposed = {
        op.identity: None if op.lifecycle is None else op.lifecycle.state for op in lifecycles
    }
    if len(proposed) != len(lifecycles) or proposed != changed:
        _invalid("Effect transitions differ from their actual TurnEnd evidence")
    expected_concentration = (tuple(chain), remaining if chain else None)
    concentrations = [
        (op.chain, op.rounds)
        for op in result.state_delta.operations
        if type(op) is delta.ConcentrationUpdate
    ]
    if concentrations != (
        []
        if expected_concentration == (original_chain, original_remaining)
        else [expected_concentration]
    ):
        _invalid("Concentration transition differs from the actual caster TurnEnd")
    if result.rng_transition.state_changed != rolled:
        _invalid("TurnEnd RNG transition differs from its repeat saves")
    changed_conditions = {
        actor: value for actor, value in conditions.items() if value != original_conditions[actor]
    }
    return verified_skips, changed_conditions


def _hold_knockout(request, result, caster, chain):
    """Bind initial PC dying and exact concentration removal before the next turn."""
    snapshot = request.state_snapshot
    combat = snapshot.combat_state
    payload = request.payload
    source, attacker = caster.entity_id, request.actor_id
    events = result.proposed_events
    if (
        caster.entity_type != "Character"
        or source not in combat.party_ids
        or not caster.is_alive
        or caster.hp_current <= 0
        or caster.death_saves is not None
    ):
        raise UnsupportedEffectConsequence

    rolls = [e for e in events if e.type == "attack_rolled"]
    if (
        not events
        or events[0] != IntentSubmitted(actor_id=attacker, intent_type="attack", target_id=source)
        or len(rolls) != 1
        or (rolls[0].attacker_id, rolls[0].target_id) != (attacker, source)
        or not rolls[0].is_hit
        or rolls[0].is_opportunity_attack
        or attacker != combat.initiative_ids[combat.current_turn_index]
        or not result.rng_transition.state_changed
    ):
        _invalid("Knockout does not match the authorized hit and RNG transition")
    outgoing = next(actor for actor in snapshot.character_states if actor.entity_id == attacker)
    hp, damage, instance = damage_result_balances(
        request,
        result,
        caster,
        source_id=None
        if payload.stat_block_action_id
        else payload.weapon_id or outgoing.weapon_in_hands,
        is_crit=rolls[0].is_crit,
    )
    if hp != 0 or delta.DeathLedgerUpdate in damage:
        _invalid("Initial dying cannot alter the terminal death ledger")
    processed = damage.get(delta.ProcessedDamageUpdate)
    if processed is None or processed.value - processed.expected != {(source, instance)}:
        _invalid("Initial dying must record its exact damage instance")

    links = {link.identity: link.statuses for link in combat.conditions_by_effect}
    removed = [(identity[0], status) for identity in chain for status in links[identity]]
    if (
        [(e.target_id, e.effect_name) for e in events if e.type == "concentration_dropped"]
        != [(source, identity[1]) for identity in chain]
        or [
            ((e.target_id, e.effect_id, e.origin), e.reason)
            for e in events
            if e.type == "effect_expired"
        ]
        != [(identity, "concentration_drop") for identity in chain]
        or [(e.target_id, e.condition) for e in events if e.type == "condition_removed"] != removed
        or [e.target_id for e in events if e.type == "concentration_check"] != [source]
        or [e.target_id for e in events if e.type == "unconscious"] != [source]
        or [(e.target_id, e.condition) for e in events if e.type == "condition_applied"]
        != [(source, "unconscious")]
    ):
        _invalid("Initial dying and concentration removal lack exact event evidence")

    operations = result.state_delta.operations
    budget = next(
        (
            op
            for op in operations
            if type(op) is delta.ActionBudgetUpdate and op.actor_id == attacker
        ),
        None,
    )
    if (
        budget is None
        or budget.value.action_available
        or not budget.value.action_taken_this_turn
        or budget.value.attack_rolls_made_this_turn != outgoing.attack_rolls_made_this_turn + 1
    ):
        _invalid("Knockout lacks the attack budget payment")
    if delta.DeathStateUpdate in damage or any(
        event.type in {"death_save_started", "death_save_rolled"} for event in events
    ):
        _invalid("Knockout cannot change death saves outside the dying actor's TurnStart")


def hold_effect_changes(request, result, source):
    """Guard Hold Person and independently timed effects against fixed encounter input."""
    snapshot = request.state_snapshot
    combat = snapshot.combat_state
    payload = request.payload
    operations = result.state_delta.operations
    lifecycles = [op for op in operations if type(op) is delta.EffectLifecycleUpdate]
    concentrations = [op for op in operations if type(op) is delta.ConcentrationUpdate]
    old_effects = {(e.target_id, e.id, e.origin): e for e in snapshot.effect_states}
    old_clocks = {e.identity: e for e in combat.effect_lifecycles}
    old_links = {e.identity: e for e in combat.conditions_by_effect}
    if len(old_effects) != len(snapshot.effect_states) or len(concentrations) > 1:
        _invalid("Duplicate effect or concentration transition")
    actors = {a.entity_id: a for a in snapshot.character_states}
    caster = actors[source]
    damage = sum(
        event.amount
        for event in result.proposed_events
        if event.type == "damage_applied" and event.target_id == source
    )
    zero_hp = payload.intent_type == "attack" and (
        damage_balances(caster.hp_current, caster.temp_hp, damage)[0] == 0
        or any(
            type(op) is delta.HPDelta and op.target_id == source and op.resulting_hp == 0
            for op in operations
        )
    )
    if zero_hp and any(
        event.type == "death"
        or (event.type == "death_save_rolled" and event.outcome == "crit_success")
        for event in result.proposed_events
    ):
        raise UnsupportedEffectConsequence
    unconscious = (
        ConditionRecord(
            condition="unconscious",
            source_entity_id="implied:event",
            scope="combat",
            duration_rounds=None,
            save_dc=None,
            applied_round=combat.round_number,
            exhaustion_level=1,
            source_effect_id=None,
        )
        if zero_hp
        else None
    )
    condition_changes = {}
    for operation in operations:
        if type(operation) is delta.ConditionsUpdate:
            if operation.target_id not in actors:
                _invalid("Hold Person condition target is outside encounter")
            before = actors[operation.target_id].conditions
            condition_changes[operation.target_id] = operation.value
            independent = [c for c in before if c.source_effect_id is None]
            after_independent = [c for c in operation.value if c.source_effect_id is None]
            if unconscious is not None and operation.target_id == source:
                independent.append(unconscious)
            if list(operation.expected) != list(before) or after_independent != independent:
                _invalid("Hold Person changed independent conditions")
    final_effects = dict(old_effects)
    for op in lifecycles:
        if (
            op.combat_id != combat.combat_id
            or op.identity not in old_effects
            or op.expected_effect != old_effects[op.identity]
            or op.expected_lifecycle != old_clocks.get(op.identity)
            or op.expected_lineage != old_links.get(op.identity)
        ):
            _invalid("Effect lifecycle pre-value differs from fixed input")
        if op.effect is None:
            if not any(
                event.type == "effect_expired" and event.identity == op.identity
                for event in result.proposed_events
            ):
                _invalid("Effect removal lacks matching expiry evidence")
            final_effects.pop(op.identity)
        else:
            if (
                payload.intent_type != "pass"
                or op.effect != op.expected_effect
                or op.lineage != op.expected_lineage
            ):
                _invalid("Repeat-save clock may only advance unchanged facts at an actual TurnEnd")
            final_effects[op.identity] = op.effect
    if len({op.identity for op in lifecycles}) != len(lifecycles):
        _invalid("Duplicate effect lifecycle transition")
    if concentrations:
        op = concentrations[0]
        if (
            op.combat_id != combat.combat_id
            or op.source_id != source
            or op.expected_effect_id != caster.concentration_effect_id
            or op.expected_chain != tuple(combat.concentration_chain[source])
            or op.expected_rounds != combat.concentration_rounds_remaining[source]
        ):
            _invalid("Concentration pre-value differs from fixed input")
        if op.rounds == op.expected_rounds - 1 and not any(
            event.type == "turn_phase" and event.phase == "turn_end" and event.actor_id == source
            for event in result.proposed_events
        ):
            _invalid("Concentration tick lacks caster TurnEnd")
        if (
            not op.chain
            and not any(
                event.type == "concentration_dropped" and event.target_id == source
                for event in result.proposed_events
            )
            and not any(event.type == "effect_expired" for event in result.proposed_events)
        ):
            _invalid("Concentration removal lacks expiry or drop evidence")
        chain = op.chain
    else:
        chain = tuple(combat.concentration_chain[source])
    expected_chain = set(final_effects).intersection(combat.concentration_chain[source])
    if set(chain) != expected_chain or len(chain) != len(expected_chain):
        _invalid("Hold Person graph transition is incomplete")
    if zero_hp:
        expected_conditions = {}
        removed_effect_ids = {}
        for op in lifecycles:
            if op.effect is None and op.expected_lineage.statuses:
                target, effect_id, _ = op.identity
                removed_effect_ids.setdefault(target, set()).add(effect_id)
        for target, effect_ids in removed_effect_ids.items():
            expected_conditions[target] = tuple(
                condition
                for condition in actors[target].conditions
                if condition.source_effect_id not in effect_ids
            )
        if unconscious is not None:
            if chain:
                _invalid("Initial dying must remove the full concentrating group")
            expected_conditions[source] = (
                *expected_conditions.get(source, caster.conditions),
                unconscious,
            )
            _hold_knockout(request, result, caster, tuple(combat.concentration_chain[source]))
        if condition_changes != expected_conditions:
            _invalid("Hold Person conditions do not match its graph transition")
    if payload.intent_type == "pass":
        verified_skips, expected_conditions = _ordered_effect_pass_boundaries(
            request, result, lifecycles, source=source
        )
        if condition_changes != expected_conditions:
            _invalid("Hold Person conditions do not match its graph transition")
        _turn_intent_scope(
            request,
            result,
            effect_operations=(
                delta.EffectLifecycleUpdate,
                delta.ConcentrationUpdate,
                delta.ConditionsUpdate,
            ),
            condition_changes=expected_conditions,
            verified_skips=verified_skips,
        )
    base = delta_changes(
        request,
        result,
        effect_operations=(delta.EffectLifecycleUpdate, delta.ConcentrationUpdate),
    )
    return (
        *base,
        *(("effect_lifecycle", op.identity, "update", op) for op in lifecycles),
        *(("hold_concentration", source, "update", op) for op in concentrations),
    )


def poison_effect_changes(request, result, loader):
    """Adopt independently timed canonical Poison sources through a public Pass."""
    snapshot = request.state_snapshot
    combat = snapshot.combat_state
    if not _poison_only(snapshot) or effect_turn_support_failure(snapshot, loader) is not None:
        _invalid("Poison continuation differs from its complete bound graph")
    effects = {effect_identity(effect): effect for effect in snapshot.effect_states}
    clocks = {clock.identity: clock for clock in combat.effect_lifecycles}
    links = {link.identity: link for link in combat.conditions_by_effect}
    if (
        combat.concentration_chain
        or combat.concentration_rounds_remaining
        or clocks.keys() != effects.keys()
        or links.keys() != effects.keys()
        or len(effects) != len(snapshot.effect_states)
        or len(clocks) != len(combat.effect_lifecycles)
        or len(links) != len(combat.conditions_by_effect)
    ):
        _invalid("Poison continuation has an unrelated effect owner")
    operations = result.state_delta.operations
    updates = [op for op in operations if type(op) is delta.EffectLifecycleUpdate]
    if any(type(op) is delta.ConcentrationUpdate for op in operations):
        _invalid("Poison continuation proposed an unrelated graph transition")
    for op in updates:
        effect = effects.get(op.identity)
        if (
            op.combat_id != combat.combat_id
            or effect is None
            or op.expected_effect != effect
            or op.expected_lifecycle != clocks[op.identity]
            or op.expected_lineage != links[op.identity]
        ):
            _invalid("Poison lifecycle pre-value differs from fixed input")
        if op.effect is not None and (
            op.effect != effect or op.lineage != links[op.identity] or op.lifecycle is None
        ):
            _invalid("Poison repeat changed unrelated effect facts")
        if op.effect is None and (op.lifecycle is not None or op.lineage is not None):
            _invalid("Poison expiry retained a clock or condition lineage")
    _, expected_conditions = _ordered_effect_pass_boundaries(request, result, updates)
    actual_conditions = {
        op.target_id: op.value for op in operations if type(op) is delta.ConditionsUpdate
    }
    if actual_conditions != expected_conditions or len(actual_conditions) != sum(
        type(op) is delta.ConditionsUpdate for op in operations
    ):
        _invalid("Poison condition transition differs from its expiry")
    _turn_intent_scope(
        request,
        result,
        effect_operations=(delta.EffectLifecycleUpdate, delta.ConditionsUpdate),
        condition_changes=expected_conditions,
    )
    base = delta_changes(request, result, effect_operations=(delta.EffectLifecycleUpdate,))
    return (*base, *(("effect_lifecycle", op.identity, "update", op) for op in updates))


def haste_effect_changes(request, result):
    """Admit bounded Haste turn effects and the ordinary handoff."""
    phases, endings = _turn_phase_payloads(
        result.proposed_events, request.actor_id, request.state_snapshot.combat_state.turn_serial
    )
    adopted, condition_changes, target, final_effects, skipped_actor = haste_pass_admission(
        request, result, phases, endings
    )
    effect_operations = HASTE_LIFECYCLE_OPERATIONS
    _turn_intent_scope(
        request,
        result,
        effect_operations=(*effect_operations, delta.ConditionsUpdate),
        condition_changes=condition_changes,
        effect_movement=((target,), final_effects),
        skipped_actor=skipped_actor,
    )
    base = delta_changes(
        request, result, effect_operations=effect_operations, effect_targets=(target,)
    )
    return (*base, *adopted)


def _turn_phase_payloads(events, actor_id, serial):
    """Collect rule consequences and clock inputs at the emitted turn phases."""
    if not events or events[0] != IntentSubmitted(actor_id=actor_id, intent_type="pass"):
        _invalid("Turn phase evidence lacks its authorized Pass")
    payloads = {}
    endings = []
    phase = None
    for event in events[1:]:
        if event.type == "turn_phase":
            phase = (event.actor_id, event.phase, event.round_number)
            if phase in payloads:
                _invalid("Pass repeated a turn phase")
            payloads[phase] = []
            if event.phase == "turn_start":
                serial += 1
            elif event.phase == "turn_end":
                endings.append((event.actor_id, event.round_number, serial))
        elif event.type in _TURN_EVENTS:
            phase = None
        elif phase is None:
            _invalid("Pass proposed a rule consequence outside a turn phase")
        else:
            payloads[phase].append(event)
    return payloads, endings


def _burning_pass_changes(request, result, plain, target_id, source_id, loader):
    """Bind ordered start damage, optional Shield expiry and follow-up TurnEnd."""
    snapshot = request.state_snapshot
    combat = snapshot.combat_state
    events = result.proposed_events
    phases, endings = _turn_phase_payloads(events, request.actor_id, combat.turn_serial)
    starts = [phase for phase in phases if phase[1] == "turn_start"]
    if starts and starts[0][0] != target_id:
        plain_request = request.model_copy(update={"state_snapshot": plain})
        if has_haste_effects(plain):
            return haste_effect_changes(plain_request, result)
        if has_shield(plain):
            if shield_support_failure(plain, loader, turn=True) is not None:
                _invalid("Burning requires the complete bound Shield graph")
            adopted, _ = shield_changes(
                plain_request,
                result,
                lambda combat, actor, turn, events: _turn_handoff(
                    combat, actor, turn, [event for event in events if event.type in _TURN_EVENTS]
                ),
            )
            _turn_intent_scope(plain_request, result, effect_operations=SHIELD_OPS)
            return (*delta_changes(plain_request, result, effect_operations=SHIELD_OPS), *adopted)
        if plain.duration_clocks or has_speed_effects(plain):
            if speed_effect_support_failure(plain, loader) is not None:
                _invalid("Burning requires the complete bound speed graph")
            adopted, final_effects = speed_effect_pass_admission(plain_request, result)
            targets = {effect.target_id for effect in plain.effect_states}
            operations = (delta.EffectLifecycleUpdate, delta.CombatDurationClockUpdate)
            _turn_intent_scope(
                plain_request,
                result,
                effect_operations=operations,
                effect_movement=(targets, final_effects),
                effect_speed=speed_with_effects,
            )
            return (
                *delta_changes(
                    plain_request, result, effect_operations=operations, effect_targets=targets
                ),
                *adopted,
            )
        if (dying := _dying_pass_actor(plain, request.actor_id)) is not None:
            return _dying_pass_changes(plain_request, result, dying)
        _turn_intent_scope(plain_request, result)
        if any(phases.values()) or result.rng_transition.state_changed:
            _invalid("Pass before the Burning actor proposed unexpected rule consequences")
        return delta_changes(plain_request, result)
    if not starts or not result.rng_transition.state_changed:
        _invalid("Burning requires its target's TurnStart and a resolved damage die")

    entrant = next(a for a in snapshot.character_states if a.entity_id == target_id)
    hp, damage_ops, instance = damage_result_balances(
        request, result, entrant, source_id=BURNING_DAMAGE_SOURCE, is_crit=False, actor_id=source_id
    )
    packet = phases.pop(starts[0])
    shield_adopted = ()
    shield_operations = ()
    shield_preceding = ()
    speed_adopted = ()
    speed_operations = ()
    speed_movement = None
    if has_shield(plain):
        if shield_support_failure(plain, loader, turn=True) is not None:
            _invalid("Burning requires the complete bound Shield graph")
        graph = shield_graph(plain)
        if graph is None:
            _invalid("Burning requires the complete bound Shield graph")
        burning_effect = next(e for e in snapshot.effect_states if e.id == BURNING_EFFECT_ID)
        shield_first = snapshot.effect_states.index(graph.effect) < snapshot.effect_states.index(
            burning_effect
        )
        if graph.expiry_owner_id == target_id:
            expiry = [event for event in packet if event.type == "effect_expired"]
            if len(expiry) != 1:
                _invalid("Shield requires exactly one ordered TurnStart expiry")
            expiry_at = packet.index(expiry[0])
            preceding = tuple(packet[:expiry_at])
            if shield_first != (expiry_at == 0):
                _invalid("TurnStart effects differ from the authoritative effect order")
            if not shield_first and (not preceding or preceding[0].type != "damage_applied"):
                _invalid("Burning must resolve before Shield in the authoritative order")
            shield_preceding = preceding
            packet = tuple(event for event in packet if event is not expiry[0])
        elif graph.expiry_owner_id in (phase[0] for phase in starts[1:]):
            owner_phase = next(phase for phase in starts[1:] if phase[0] == graph.expiry_owner_id)
            phases[owner_phase] = [
                event for event in phases[owner_phase] if event.type != "effect_expired"
            ]
        shield_operations = (ShieldStateTransition,)
    elif plain.duration_clocks or has_speed_effects(plain):
        if speed_effect_support_failure(plain, loader) is not None:
            _invalid("Burning requires the complete bound speed graph")
        plain_request = request.model_copy(update={"state_snapshot": plain})
        speed_adopted, final_effects = speed_effect_pass_admission(
            plain_request, result, verified_start_damage=True, burning_snapshot=snapshot
        )
        speed_targets = {effect.target_id for effect in plain.effect_states}
        speed_movement = (speed_targets, final_effects)
        speed_operations = (delta.EffectLifecycleUpdate, delta.CombatDurationClockUpdate)
        speed_identities = {effect_identity(effect) for effect in plain.effect_states}
        packet = tuple(
            event
            for event in packet
            if not (event.type == "effect_expired" and event.identity in speed_identities)
        )
        for phase in starts[1:]:
            phases[phase] = [
                event
                for event in phases[phase]
                if not (event.type == "effect_expired" and event.identity in speed_identities)
            ]
    if not packet or packet[0].type != "damage_applied" or packet[0].damage_type != "fire":
        _invalid("Burning damage evidence must begin at the target's TurnStart")
    dead = damage_ops.get(delta.DeathLedgerUpdate)
    life = damage_ops.get(delta.DeathStateUpdate)
    newly_dead = set() if dead is None else dead.dead_ids - dead.expected_dead_ids
    if dead is not None and (
        hp > 0
        or newly_dead != {target_id}
        or life is None
        or life.value.is_alive
        or len(dead.records) != len(dead.expected_records) + 1
        or len(packet) != 2
        or packet[1].type != "death"
        or packet[1].target_id != target_id
        or packet[1].reason != dead.records[-1].reason
    ):
        _invalid("Burning death lacks its matching phase evidence and life state")
    if life is not None and (
        life.target_id != target_id
        or life.value.is_alive == bool(newly_dead)
        or (not newly_dead and entrant.hp_current > 0)
    ):
        _invalid("Burning proposed a life update outside its damaged target")
    processed = damage_ops.get(delta.ProcessedDamageUpdate)
    knockout = hp == 0 and entrant.hp_current > 0 and not newly_dead
    if processed is not None and (
        hp != 0 or processed.value - processed.expected != {(target_id, instance)}
    ):
        _invalid("Burning changed damage history outside this instance")
    if knockout and processed is None:
        _invalid("A Burning knockout must record its zero-HP damage instance")

    adopted = ()
    conditions = {}
    movement = None
    if plain.effect_states and not (shield_operations or speed_operations):
        adopted, conditions, phase, expiry, target, effects = lethargy_pass_expiry(
            plain, result, endings
        )
        movement = ((target,), effects)
        if phase is not None and tuple(phases.pop(phase)) != expiry:
            _invalid("Lethargy lacks ordered expiry evidence at the covered TurnEnd")

    gained_unconscious = knockout and "unconscious" not in active_condition_names(
        entrant.conditions
    )
    condition_events = (
        (
            Unconscious(target_id=target_id),
            ConditionApplied(target_id=target_id, condition="unconscious"),
        )
        if gained_unconscious
        else ()
    )
    if not newly_dead and tuple(packet[1:]) != condition_events:
        _invalid("Burning lacks matching unconsciousness evidence or proposed extra effects")
    if gained_unconscious:
        staged = combatant(entrant).model_copy(
            update={"conditions": list(conditions.get(target_id, entrant.conditions))}
        )
        marked = with_event_condition(staged, "unconscious", round_number=starts[0][2])
        conditions[target_id] = tuple(
            ConditionRecord.model_validate(c.model_dump()) for c in marked.conditions
        )
    if any(phases.values()):
        _invalid("Pass proposed extra effects outside Burning or the supported TurnEnd")
    actual_conditions = [
        (op.target_id, op.value)
        for op in result.state_delta.operations
        if type(op) is delta.ConditionsUpdate
    ]
    if len(actual_conditions) != len(conditions) or dict(actual_conditions) != conditions:
        _invalid("Turn conditions differ from the verified damage and expiry")

    skipped = target_id if len(starts) == 2 and hp == 0 else None
    if hp == 0 and not newly_dead and skipped is None:
        _invalid("An unconscious Burning entrant cannot keep the turn")
    operations = (delta.EffectLifecycleUpdate,) if adopted else ()
    starters = _turn_intent_scope(
        request,
        result,
        effect_operations=(
            *DAMAGE_OPERATIONS,
            delta.ConditionsUpdate,
            *operations,
            *shield_operations,
            *speed_operations,
        ),
        condition_changes=conditions,
        effect_movement=speed_movement or movement,
        effect_speed=speed_with_effects if speed_movement is not None else haste_speed,
        skipped_actor=skipped,
        newly_dead=newly_dead,
        start_damage=True,
    )
    if shield_operations:
        plain_request = request.model_copy(update={"state_snapshot": plain})
        shield_adopted, _ = shield_changes(
            plain_request,
            result,
            lambda combat, actor, turn, events: _turn_handoff(
                combat, actor, turn, [event for event in events if event.type in _TURN_EVENTS]
            ),
            preceding_start_events=shield_preceding,
            verified_followup_handoff=knockout,
        )
    return (
        *delta_changes(
            request,
            result,
            effect_operations=(*operations, *shield_operations, *speed_operations),
            effect_targets=tuple(conditions),
            turn_damage=(source_id, target_id),
            turn_budget_actors=starters,
        ),
        *adopted,
        *shield_adopted,
        *speed_adopted,
    )


def ordinary_defense_action_changes(request, result):
    """Guard one Action Dash, Dodge or Disengage before shared component adoption."""
    snapshot, actor_id = request.state_snapshot, request.actor_id
    kind = request.payload.intent_type
    combat = snapshot.combat_state
    actor = next(actor for actor in snapshot.character_states if actor.entity_id == actor_id)
    original = combatant(actor)
    if (
        combat.ended
        or combat.initiative_ids[combat.current_turn_index] != actor_id
        or not actor.action_available
        or actor_id in combat.dead_ids
        or not actor.is_alive
        or actor.hp_current <= 0
        or result.rng_transition.state_changed
    ):
        _invalid("Defensive Action differs from the fixed turn or RNG")
    paid = original.model_copy(update=ordinary_action_payment(original))
    if kind == "dash":
        ledger = combat.movement_ledgers[actor_id]
        if ledger.active_mode != "walk":
            _invalid("Dash requires the fixed walking ledger")
        updated = MovementLedgerState.model_validate(ledger.add_dash().model_dump())
        remaining = updated.remaining(actor.base_speed)
        paid = paid.model_copy(update={"movement_remaining": remaining})
        expected_events = (
            DashTaken(
                actor_id=actor_id,
                budget_consumed="action",
                doubled_movement_remaining=remaining,
            ),
        )
        expected_types = {delta.ActionBudgetUpdate, delta.MovementLedgerUpdate}
    else:
        paid = paid.model_copy(
            update={"dodging": True} if kind == "dodge" else {"disengaging_this_turn": True}
        )
        expected_events = (IntentSubmitted(actor_id=actor_id, intent_type=kind),)
        expected_types = {delta.ActionBudgetUpdate}
    operations = result.state_delta.operations
    if (
        len(operations) != len(expected_types)
        or {type(op) for op in operations} != expected_types
        or tuple(result.proposed_events) != expected_events
    ):
        _invalid("Defensive Action proposed an unrelated consequence or event")
    budget = next(op for op in operations if type(op) is delta.ActionBudgetUpdate)
    fields = delta.AttackBudgetState.model_fields
    if (
        budget.actor_id != actor_id
        or budget.expected
        != delta.AttackBudgetState.model_validate(
            {field: getattr(actor, field) for field in fields}
        )
        or budget.value
        != delta.AttackBudgetState.model_validate({field: getattr(paid, field) for field in fields})
    ):
        _invalid("Defensive Action budget differs from the fixed actor")
    if kind == "dash":
        movement = next(op for op in operations if type(op) is delta.MovementLedgerUpdate)
        if (
            movement.actor_id != actor_id
            or movement.expected != ledger
            or movement.value != updated
        ):
            _invalid("Dash ledger differs from the fixed movement expenditure")
    return delta_changes(request, result)


def reactive_walk_changes(request, result, loader):
    """Adopt one previously authorized PC reaction during an NPC's ordinary walk."""
    snapshot, mover = request.state_snapshot, request.actor_id
    state = snapshot.combat_state
    if (
        len(state.pending_reactions) != 1
        or not isinstance(
            state.pending_reactions[0], (OpportunityAttackState, OpportunityDeclineState)
        )
        or state.pending_reactions[0].mover_id != mover
        or mover != state.initiative_ids[state.current_turn_index]
    ):
        _invalid("Reactive walk lacks its fixed authorized declaration")
    declaration = state.pending_reactions[0]
    owner = declaration.owner_id
    operations = result.state_delta.operations
    pending = [op for op in operations if type(op) is delta.PendingReactionUpdate]
    positions = [op for op in operations if type(op) is delta.PositionUpdate]
    ledgers = [op for op in operations if type(op) is delta.MovementLedgerUpdate]
    budgets = [op for op in operations if type(op) is delta.ActionBudgetUpdate]
    rolls = [event for event in result.proposed_events if event.type == "attack_rolled"]
    moved = [event for event in result.proposed_events if event.type == "actor_moved"]
    if (
        len(pending) > 1
        or len(positions) > 1
        or len(ledgers) > 1
        or len(rolls) > 1
        or len(moved) > (2 if rolls else 1)
        or (positions != [] and len(ledgers) != 1)
        or (positions == [] and ledgers)
    ):
        _invalid("Reactive walk proposed duplicate or incomplete movement")
    fired = bool(rolls)
    if fired:
        events = result.proposed_events
        reaction = IntentSubmitted(actor_id=owner, intent_type="reaction", target_id=mover)
        lethal = any(
            type(op) is delta.HPDelta and op.target_id == mover and op.resulting_hp == 0
            for op in operations
        )
        if reaction not in events:
            _invalid("Reactive route lacks its reaction intent")
        if len(moved) == 2 and not (
            events.index(moved[0])
            < events.index(reaction)
            < events.index(rolls[0])
            < events.index(moved[1])
        ):
            _invalid("Reactive route segments must bracket the reaction attack")
        if lethal and any(events.index(event) > events.index(rolls[0]) for event in moved):
            _invalid("A lethal opportunity attack cannot have a later walk segment")
        owner_actor = next(actor for actor in snapshot.character_states if actor.entity_id == owner)
        target = next(actor for actor in snapshot.character_states if actor.entity_id == mover)
        owner_budgets = [op for op in budgets if op.actor_id == owner]
        if (
            not isinstance(declaration, OpportunityAttackState)
            or len(owner_budgets) != 1
            or not owner_actor.reaction_available
            or owner_budgets[0].expected.reaction_available is not True
            or owner_budgets[0].value
            != owner_budgets[0].expected.model_copy(update={"reaction_available": False})
            or not pending
            or not result.rng_transition.state_changed
            or rolls[0].attacker_id != owner
            or rolls[0].target_id != mover
            or not rolls[0].is_opportunity_attack
            or sum(
                event == IntentSubmitted(actor_id=owner, intent_type="reaction", target_id=mover)
                for event in result.proposed_events
            )
            != 1
            or result.proposed_events.index(rolls[0])
            <= result.proposed_events.index(
                IntentSubmitted(actor_id=owner, intent_type="reaction", target_id=mover)
            )
        ):
            _invalid("Opportunity attack differs from the approved reactor and payment")
        validate_damage_result(
            request,
            result,
            target,
            source_id=declaration.weapon_id,
            is_crit=rolls[0].is_crit,
            actor_id=owner,
        )
    elif result.rng_transition.state_changed or any(op.actor_id == owner for op in budgets):
        _invalid("Untriggered reaction cannot pay or draw")
    if pending:
        update = pending[0]
        if (
            update.combat_id != state.combat_id
            or update.owner_id != owner
            or update.expected != tuple(state.pending_reactions)
            or update.value
        ):
            _invalid("Reaction consumption differs from the fixed declaration")
    if bool(pending) != (fired or isinstance(declaration, OpportunityDeclineState)):
        _invalid("Reaction decision was not consumed at its walk boundary")
    walk_changes = ()
    if positions:
        mover_budget = [op for op in budgets if op.actor_id == mover]
        if len(mover_budget) != 1:
            _invalid("Reactive walk lacks the mover's guarded expenditure")
        if fired:
            walk_changes, speed = reactive_walk_route_changes(
                request, result, positions[0], ledgers[0], moved, loader=loader
            )
            if not lethal and positions[0].value != request.payload.target_zone_id:
                _invalid("Surviving mover must reach the requested destination")
            if mover_budget[0].expected.movement_remaining != next(
                actor.movement_remaining
                for actor in snapshot.character_states
                if actor.entity_id == mover
            ):
                _invalid("Reactive mover budget has a stale pre-value")
            if not any(
                type(op) is delta.HPDelta and op.target_id == mover and op.resulting_hp == 0
                for op in operations
            ) and mover_budget[0].value.movement_remaining != ledgers[0].value.remaining(speed):
                _invalid("Reactive mover budget differs from completed walk")
        else:
            walk_ops = (positions[0], ledgers[0], mover_budget[0])
            plain_snapshot = snapshot.model_copy(
                update={"combat_state": state.model_copy(update={"pending_reactions": []})}
            )
            plain_request = request.model_copy(update={"state_snapshot": plain_snapshot})
            plain_result = result.model_copy(
                update={
                    "state_delta": result.state_delta.model_copy(update={"operations": walk_ops}),
                    "proposed_events": tuple(moved),
                    "rng_transition": result.rng_transition.model_copy(
                        update={"state_changed": False}
                    ),
                }
            )
            walk_changes = ordinary_walk_changes(plain_request, plain_result, loader=loader)
    elif moved:
        _invalid("Reaction-stopped walk cannot emit a movement event")
    if not positions and not fired:
        _invalid("Untriggered walk must change position")
    if (
        not positions
        and fired
        and not any(
            type(op) is delta.HPDelta and op.target_id == mover and op.resulting_hp == 0
            for op in operations
        )
    ):
        _invalid("Only a lethal reaction may stop this bounded walk")
    other_ops = tuple(
        op
        for op in operations
        if type(op)
        not in {delta.PendingReactionUpdate, delta.PositionUpdate, delta.MovementLedgerUpdate}
        and not (
            positions
            and not fired
            and type(op) is delta.ActionBudgetUpdate
            and op.actor_id == mover
        )
    )
    other_result = result.model_copy(
        update={"state_delta": result.state_delta.model_copy(update={"operations": other_ops})}
    )
    other_changes = (
        delta_changes(
            request,
            other_result,
            reaction_owner=owner if fired else None,
            reaction_target=mover if fired else None,
        )
        if other_ops
        else ()
    )
    return (
        *other_changes,
        *walk_changes,
        *(("combat", state.combat_id, "pending_reactions", []) for _ in pending),
    )


def opportunity_pass_changes(request, result):
    """Let an unused declaration expire at its owner's next TurnStart on Pass."""
    state = request.state_snapshot.combat_state
    declaration = state.pending_reactions[0]
    pending = [
        op for op in result.state_delta.operations if type(op) is delta.PendingReactionUpdate
    ]
    if len(pending) != 1 or (
        pending[0].combat_id != state.combat_id
        or pending[0].owner_id != declaration.owner_id
        or pending[0].expected != tuple(state.pending_reactions)
        or pending[0].value
    ):
        _invalid("Passing over the reaction owner must expire its decision")
    plain = result.model_copy(
        update={
            "state_delta": result.state_delta.model_copy(
                update={
                    "operations": tuple(
                        op
                        for op in result.state_delta.operations
                        if type(op) is not delta.PendingReactionUpdate
                    )
                }
            )
        }
    )
    _turn_intent_scope(request, plain)
    return (*delta_changes(request, plain), ("combat", state.combat_id, "pending_reactions", []))


def validate_dnd_result(request, result, *, loader=None, preverified_spell_save=False):
    """Restore an RE result and validate request, binding, read version and Delta.

    An assisted spell save result is independently verified against its private
    ordered continuation before this call, then rechecked structurally here.
    """
    try:
        result = RuleEvaluationResult.model_validate(copy.deepcopy(result))
        # RE /24 verifies /2 stage coverage against this exact input. Uncovered
        # is a valid explicit limitation, never upgraded to sensory Evidence or
        # complete coverage by SM; existing operation admission remains unchanged.
        if preverified_spell_save:
            if (request.schema_version, getattr(request.payload, "spell_id", None)) not in (
                (FAERIE_FIRE_SCHEMA_VERSION, "faerie-fire"),
                (WARD_SPELL_SCHEMA_VERSION, "bane"),
            ) or result.status not in ("accepted", "rejected"):
                _invalid("Expected an independently verified spell save continuation")
        else:
            result.verify_request(request, loader=loader)
    except (ValidationError, ValueError, TypeError) as exc:
        raise StateMachineError(
            "invalid_rule_result", "Invalid Engine result envelope/binding/RNG"
        ) from exc
    required = (
        ReadVersion(
            kind="world", ref=request.session_id, version=request.state_snapshot.world_version
        ),
    )
    if result.read_set != required:
        _invalid("Expected the pinned Engine's complete whole-session read fence")
    if result.status == "needs_choice":
        # verify_request already binds the typed choice to this cast and target.
        if type(result.choice) not in (SpellWillingnessChoice, MultiSpellWillingnessChoice):
            _invalid("Unexpected choice after explicit command capability admission")
        return result, ()
    if request.spell_end_facts is not None:
        native_request = request.without_spell_ends()
        _, changes = validate_dnd_result(
            native_request, result.without_spell_ends(request, loader=loader), loader=loader
        )
        return result, changes
    actors = {a.entity_id for a in request.state_snapshot.character_states}
    for event in result.proposed_events:
        for field in ("actor_id", "target_id", "source_actor_id", "attacker_id", "killer_id"):
            value = getattr(event, field, None)
            if (
                request.schema_version == IDENTIFY_ACTIVITY_SCHEMA_VERSION
                and isinstance(event, IntentSubmitted)
                and field == "target_id"
                and value == request.payload.identify.target_id
            ):
                continue
            if value is not None and value not in actors:
                _invalid("Proposed mechanical event refers to an actor outside the snapshot")
    if result.status != "accepted":
        return result, ()
    attack_target = (
        _declared_attack_target(request)
        if request.operation_kind == "combat.intent" and request.payload.intent_type == "attack"
        else None
    )
    if closed_rounds(result) and not (
        request.operation_kind == "combat.close"
        or (request.operation_kind == "combat.intent" and request.payload.intent_type == "pass")
    ):
        _invalid("Only a Pass or CombatClose can propose a Round closure")
    if (
        request.operation_kind == "combat.intent"
        and request.payload.intent_type == "attack"
        and (
            any(type(op) is delta.TurnUpdate for op in result.state_delta.operations)
            or any(event.type in _TURN_EVENTS for event in result.proposed_events)
        )
    ):
        _invalid("A weapon attack cannot end its actor's turn")
    if request.operation_kind == "rules.check":
        return result, check_changes(request, result)
    if request.operation_kind == "rules.save":
        return result, save_changes(request, result)
    if request.operation_kind == "rules.rest":
        return result, rest_changes(request, result)
    if type(request.payload) is ExplorationCastActivityPayload:
        return result, casting_activity_changes(request, result, loader)
    if type(request.payload) is ExplorationItemUsePayload:
        if request.schema_version in (CHARGED_ITEM_SCHEMA_VERSION, STAFF_CAST_SCHEMA_VERSION):
            return result, charged_item_changes(request, result, loader)
        return result, exploration_potion_changes(request, result)
    if type(request.payload) is ExplorationEnvironmentalSpellCastPayload:
        return result, environmental_spell_changes(request, result)
    if type(request.payload) is ExplorationMultiSpellCastPayload:
        return result, multi_exploration_spell_changes(request, result, loader)
    if type(request.payload) is ExplorationSpellCastPayload:
        if request.payload.target_ids is not None:
            return result, ward_exploration_spell_changes(request, result, loader)
        return result, exploration_spell_changes(request, result, loader)
    if type(request.payload) is ItemUsePayload:
        changes = delta_changes(request, result)
        bottle = next(
            value
            for component, _, field, value in changes
            if component == "item" and field == "consume"
        )
        submitted = [event for event in result.proposed_events if event.type == "intent_submitted"]
        healed = [event for event in result.proposed_events if event.type == "healing_applied"]
        if (
            len(submitted) != 1
            or submitted[0].actor_id != request.actor_id
            or submitted[0].target_id != request.actor_id
            or submitted[0].intent_type != "use_item"
            or submitted[0].item_id != bottle["item_slug"]
            or len(healed) != 1
            or healed[0].target_id != request.actor_id
            or any(event.type in _TURN_EVENTS for event in result.proposed_events)
        ):
            _invalid("Potion events do not match the selected bottle and authorized drinker")
        actor = next(
            actor
            for actor in request.state_snapshot.character_states
            if actor.entity_id == request.actor_id
        )
        expected_healing = min(healed[0].amount, actor.hp_max - actor.hp_current)
        hp_changes = [
            value
            for component, identity, field, value in changes
            if component == "actor" and identity == request.actor_id and field == "hp_current"
        ]
        if hp_changes != ([actor.hp_current + expected_healing] if expected_healing else []):
            _invalid("Potion healing differs from the rolled event")
        return result, changes
    if request.operation_kind == "combat.intent" and getattr(
        request.payload, "intent_type", None
    ) in {"dash", "dodge", "disengage"}:
        return result, ordinary_defense_action_changes(request, result)
    if getattr(request.payload, "intent_type", None) == "cast_spell":
        if (graph := _concentration_cast_graph(request, result)) is not None:
            return result, _concentration_cast_changes(request, result, graph)
        if loader is None:
            _invalid("Spell result requires its bound rules loader")
        mechanism = ordinary_spell_mechanism(loader, request.payload.spell_id)
        if mechanism is None:
            _invalid("Accepted spell is outside the bound ordinary mechanism")
        spell = loader.get_spell(request.payload.spell_id)
        hit_effect = mechanism == "attack_damage" and spell_attack_has_speed_effect(
            loader, request.payload.spell_id
        )
        return result, ordinary_spell_changes(
            request, result, mechanism, spell, hit_effect=hit_effect
        )
    if (
        request.operation_kind == "combat.intent"
        and request.payload.intent_type == "drop_concentration"
    ):
        return result, concentration_release_changes(request, result)
    if (
        request.operation_kind == "combat.intent"
        and request.payload.intent_type == "pass"
        and any(effect.id == BURNING_EFFECT_ID for effect in request.state_snapshot.effect_states)
    ):
        if loader is None:
            _invalid("TurnStart damage requires its bound rules loader")
        try:
            plain, sources = burning_turn_input(request.state_snapshot, loader)
        except ValueError as exc:
            raise StateMachineError("invalid_rule_result", str(exc)) from exc
        ((target, source),) = sources.items()
        return result, _burning_pass_changes(request, result, plain, target, source, loader)
    if (
        request.operation_kind == "combat.intent"
        and request.payload.intent_type == "pass"
        and len(request.state_snapshot.combat_state.pending_reactions) == 1
        and isinstance(
            request.state_snapshot.combat_state.pending_reactions[0],
            (OpportunityAttackState, OpportunityDeclineState),
        )
    ):
        return result, opportunity_pass_changes(request, result)
    if (
        request.operation_kind == "combat.intent"
        and request.payload.intent_type in {"attack", "pass"}
        and (
            request.state_snapshot.combat_state.reaction_effects_pending_expiry
            or any(
                not isinstance(pending, (OpportunityAttackState, OpportunityDeclineState))
                for pending in request.state_snapshot.combat_state.pending_reactions
            )
        )
    ):
        if (
            loader is None
            or shield_support_failure(
                request.state_snapshot, loader, turn=request.payload.intent_type == "pass"
            )
            is not None
        ):
            _invalid("Shield result requires the bound Shield profile")
        dying = None
        plain_request = None
        plain_result = None
        preceding_start_events = ()
        if request.payload.intent_type == "pass":
            plain = plain_shield(request.state_snapshot)
            dying = _dying_pass_actor(plain, request.actor_id)
            if dying is not None:
                plain_request = request.model_copy(update={"state_snapshot": plain})
                delta_without_shield = result.state_delta.model_copy(
                    update={
                        "operations": tuple(
                            op for op in result.state_delta.operations if type(op) not in SHIELD_OPS
                        )
                    }
                )
                plain_result = result.model_copy(
                    update={
                        "state_delta": delta_without_shield,
                        "proposed_events": tuple(
                            event
                            for event in result.proposed_events
                            if event.type != "effect_expired"
                        ),
                    }
                )
                dying_changes = _dying_pass_changes(plain_request, plain_result, dying)
                graph = shield_graph(request.state_snapshot)
                if graph is not None and graph.expiry_owner_id == dying.entity_id:
                    phases, _ = _turn_phase_payloads(
                        result.proposed_events,
                        request.actor_id,
                        request.state_snapshot.combat_state.turn_serial,
                    )
                    preceding_start_events = next(
                        (
                            tuple(event for event in packet if event.type != "effect_expired")
                            for phase, packet in phases.items()
                            if phase[0] == dying.entity_id and phase[1] == "turn_start"
                        ),
                        (),
                    )
        adopted, retained_owner = shield_changes(
            request,
            result,
            lambda combat, actor, turn, events: _turn_handoff(
                combat, actor, turn, [event for event in events if event.type in _TURN_EVENTS]
            ),
            preceding_start_events=preceding_start_events,
            verified_followup_handoff=dying is not None,
        )
        if (
            request.payload.intent_type == "attack"
            and retained_owner is not None
            and attack_target == retained_owner
            and any(
                type(op) is delta.HPDelta
                and op.target_id == retained_owner
                and op.resulting_hp == 0
                for op in result.state_delta.operations
            )
        ):
            defender = next(
                a for a in request.state_snapshot.character_states if a.entity_id == retained_owner
            )
            if not _supports_dying_pass_roster(request.state_snapshot, defender):
                raise UnsupportedShieldKnockout
        if request.payload.intent_type == "pass":
            if dying is not None:
                return result, (*dying_changes, *adopted)
            _turn_intent_scope(request, result, effect_operations=SHIELD_OPS)
        return result, (*delta_changes(request, result, effect_operations=SHIELD_OPS), *adopted)
    if (
        request.operation_kind == "combat.intent"
        and request.payload.intent_type in {"pass", "attack"}
        and (
            source := _hold_source(request.state_snapshot)
            or (
                hold_poison_source(request.state_snapshot)
                if request.payload.intent_type == "pass"
                else None
            )
        )
        is not None
        and (request.payload.intent_type == "pass" or attack_target == source)
    ):
        return result, hold_effect_changes(request, result, source)
    if (
        request.operation_kind == "combat.intent"
        and request.payload.intent_type == "pass"
        and _poison_only(request.state_snapshot)
    ):
        return result, poison_effect_changes(request, result, loader)
    if request.operation_kind == "combat.intent" and request.payload.intent_type == "move":
        if request.state_snapshot.combat_state.pending_reactions:
            return result, reactive_walk_changes(request, result, loader)
        return result, ordinary_walk_changes(request, result, loader=loader)
    if (
        request.operation_kind == "combat.intent"
        and request.payload.intent_type == "attack"
        and has_haste_effects(request.state_snapshot)
    ):
        adopted, target = haste_attack_admission(request, result, attack_target)
        return result, (
            *delta_changes(
                request,
                result,
                effect_operations=HASTE_LIFECYCLE_OPERATIONS,
                effect_targets=(target,),
            ),
            *adopted,
        )
    if request.operation_kind == "combat.intent" and request.payload.intent_type == "pass":
        if has_haste_effects(request.state_snapshot):
            return result, haste_effect_changes(request, result)
        snapshot = request.state_snapshot
        if snapshot.duration_clocks or has_speed_effects(snapshot):
            if loader is None or speed_effect_support_failure(snapshot, loader) is not None:
                _invalid("Pass result requires the bound speed effect graph")
            adopted, final_effects = speed_effect_pass_admission(request, result)
            targets = {effect.target_id for effect in snapshot.effect_states}
            operations = (delta.EffectLifecycleUpdate, delta.CombatDurationClockUpdate)
            _turn_intent_scope(
                request,
                result,
                effect_operations=operations,
                effect_movement=(targets, final_effects),
                effect_speed=speed_with_effects,
            )
            base = delta_changes(
                request, result, effect_operations=operations, effect_targets=targets
            )
            return result, (*base, *adopted)
        dying = _dying_pass_actor(snapshot, request.actor_id)
        if dying is not None:
            return result, _dying_pass_changes(request, result, dying)
        _turn_intent_scope(request, result)
    return result, (
        closure_changes(request, result)
        if request.operation_kind == "combat.close"
        else delta_changes(
            request,
            result,
            reviewed_region_damage=(
                getattr(request.payload, "intent_type", None) == "attack"
                and loader is not None
                and supports_fixed_combat_regions(request.state_snapshot, loader)
            ),
        )
    )


class RulesAdapter:
    """Pinned history-free translation; facts and the outer transaction belong to SM."""

    def __init__(self, store, loader, characters, facts, records, world):
        """Bind the fixed rules loader and character, world and combat interfaces."""
        self.store = store
        self.loader = loader
        self.characters = characters
        self.characters.effects.roll_bonus_loader = loader
        self.facts = facts
        self.records = records
        self.world = world

    @property
    def _conn(self):
        """Return the shared rules adapter connection."""
        return self.store.connection

    def session_binding(self, row):
        """Translate SM's durable identity to the pinned RE contract."""
        return RulesetBinding(**asdict(_binding(row)))

    def prepare_environmental_spell(
        self, command, positions, world_needs: EnvironmentalSpellWorldNeeds | None = None
    ) -> EnvironmentalSpellPreparation:
        """Get RE's actor IDs using the already fixed World dependency declaration."""
        return prepare_environmental_spell(
            command.payload, command.actor_id, positions, self.loader, world_needs=world_needs
        )

    def environmental_spell_world_needs(self, command) -> EnvironmentalSpellWorldNeeds:
        """Ask RE which World occupancy facts the bound spatial spell requires."""
        return environmental_spell_world_needs(command.payload, self.loader)

    def prepare_check_sight(self, request, package):
        """Ask RE which World relationships this bound check still requires."""
        try:
            needs = check_fact_needs(request, self.loader)
        except RulesetBindingError as exc:
            raise StateMachineError(
                "ruleset_binding_mismatch", "Evaluator data/configuration differ"
            ) from exc
        return needs, self.check_sight_facts(request.session_id, request.actor_id, needs, package)

    def with_check_sight(self, request, package):
        """Attach RE-declared sight facts to one fixed check request for evaluation or preview."""
        needs, facts = self.prepare_check_sight(request, package)
        if facts:
            request = request.model_copy(update={"creature_sight_facts": facts})
        return request, needs, facts

    def check_sight_facts(self, sid, actor_id, needs, package):
        """Read only the declared pairs and preserve unknown as an absent fact."""
        if any(need.observer_id != actor_id for need in needs):
            raise StateMachineError("invalid_rule_request", "Check sight observer differs")
        return self.attack_sight_facts(sid, needs, package)

    def with_attack_sight(self, request, package):
        """Fill formal attack facts from each staged check on one fixed request."""
        return self._with_attack_stage_facts(request, package, attack_request_fact_needs)

    def with_attack_resolution_facts(self, request, plan, package, coverage_snapshot):
        """Recheck reached 104 inputs against the fixed combat owner scope.

        ``_combat_snapshot`` covers every initiative owner and its effects in
        the same read version. A newly declared sight need can be filled from
        that version; an unresolved need stops before attack RNG is drawn.
        """
        if request.state_snapshot != coverage_snapshot or {
            actor.entity_id for actor in coverage_snapshot.character_states
        } != set(coverage_snapshot.combat_state.initiative_ids):
            raise AttackStageFactError("104", "fixed combat owner coverage changed")
        for _ in range(2):
            snapshot = request.state_snapshot
            dice = prepare_attack_dice_stage(
                snapshot,
                request.payload,
                AttackAdmission(status="accepted", plan=plan),
                request.creature_sight_facts,
                directional=request.schema_version == "engine-evaluation/49",
                loader=self.loader,
                visual_facts=request.faerie_fire_visual_facts,
            )
            needs = attack_resolution_fact_needs(
                snapshot,
                plan,
                dice,
                covered_effect_owner_ids=frozenset(snapshot.combat_state.initiative_ids),
                gate_can_continue=True,
            )
            if (
                needs.dice_mode_target_id is None
                and not needs.dice_effect_owner_ids
                and not needs.hit_effect_owner_ids
            ):
                return request
            if needs.dice_mode_target_id is not None:
                filled = self.with_attack_sight(request, package)
                if filled != request:
                    request = filled
                    continue
            break
        raise AttackStageFactError("104", "required attack roll facts remain unavailable")

    def _with_attack_stage_facts(self, request, package, fact_needs):
        """Fetch each declared direction and visual target once per fixed request.

        A later check can discover more needs after earlier facts arrive.
        Unresolved directions remain absent for RE to adjudicate.
        """
        attempted = set()
        while True:
            try:
                stage = fact_needs(request, self.loader)
                sight = tuple(dict.fromkeys(need for need in stage.sight if need not in attempted))
            except RulesetBindingError as exc:
                raise StateMachineError(
                    "ruleset_binding_mismatch", "Evaluator data/configuration differ"
                ) from exc
            if not sight and stage.visual_target_id is None:
                return request
            attempted.update(sight)
            facts = self.attack_sight_facts(request.session_id, sight, package) if sight else ()
            updates = {}
            if facts:
                updates["creature_sight_facts"] = (*request.creature_sight_facts, *facts)
            if stage.visual_target_id is not None:
                updates["faerie_fire_visual_facts"] = self.attack_visual_facts(
                    request.session_id, stage.visual_target_id
                )
            if not updates:
                return request
            request = request.model_copy(update=updates)

    def attack_sight_facts(self, sid, needs, package):
        """Read declared observer groups and omit unresolved pairs without coercion."""
        by_observer = {}
        for need in needs:
            by_observer.setdefault(need.observer_id, []).append(need.source_id)
        visible = {
            (observer, source): value
            for observer, sources in by_observer.items()
            for source, value in read_creature_sight(
                self.world, sid, observer, sources, package
            ).items()
        }
        return tuple(
            CreatureSightFact(need=need, visible=visible[(need.observer_id, need.source_id)])
            for need in needs
            if (need.observer_id, need.source_id) in visible
        )

    def attack_visual_facts(self, sid, target_id):
        """Fix exact Faerie Fire target rows and expiry at the current World tick."""
        tick = self.world.facts.time_state(sid)[1]
        rows = self._conn.execute(
            "SELECT t.source_id,t.effect_id,s.spell_id,t.target_id,s.expires_tick,"
            "t.visible_attack_advantage,t.suppresses_invisible "
            "FROM target_visual_effects t JOIN visual_effect_sources s "
            "ON s.session_id=t.session_id AND s.source_id=t.source_id "
            "WHERE t.session_id=? AND t.target_kind='creature' AND t.target_id=? "
            "AND t.effect_id='outlined' AND s.spell_id='faerie-fire' "
            "ORDER BY t.source_id,t.effect_id",
            (sid, target_id),
        ).fetchall()
        return tuple(
            AttackVisualEffectFact(
                source_id=row["source_id"],
                effect_id=row["effect_id"],
                spell_id=row["spell_id"],
                target_id=row["target_id"],
                active=row["expires_tick"] > tick,
                visible_attack_advantage=bool(row["visible_attack_advantage"]),
                suppresses_invisible=bool(row["suppresses_invisible"]),
            )
            for row in rows
        )

    def _pinned_row(self, session_id, package):
        """Read the Session and verify its fixed Package pin."""
        row = self._conn.execute(
            "SELECT * FROM sessions WHERE session_id=?", (session_id,)
        ).fetchone()
        if row is None:
            raise StateMachineError("session_not_found", "Unknown session")
        self.world.sessions._check_package_pin(row, package)
        return row

    def _verify_dnd_binding(self, package, row=None):
        """Verify the persisted rules binding against the frozen dataset."""
        if package.legacy_audit_only:
            raise StateMachineError(
                "legacy_rules_audit_only", "Old mechanical facts require explicit migration"
            )
        # Only creation has no Session yet. Every live path supplies its row.
        binding = (
            RulesetBinding(**asdict(package.ruleset_binding))
            if row is None
            else self.session_binding(row)
        )
        if binding.ruleset_id != DND_RULESET:
            raise StateMachineError("unsupported_ruleset", "Expected a D&D evaluation package")
        try:
            verify_ruleset(binding, self.loader)
        except RulesetBindingError as exc:
            raise StateMachineError(
                "ruleset_binding_mismatch", "Evaluator data/configuration differ"
            ) from exc

    @scoped_read
    def _noncombat_snapshot(self, row, package=None, *, actor_ids=None):
        """Read the required mechanical actors and the current scene in one scope.

        A named dependency set limits actor and component assembly to its members.
        Callers supplying a Package request its effective lighting projection.
        """
        self.records.require_noncombat_save(row)
        sid = row["session_id"]
        if row["mechanical_schema_version"] not in (
            "engine-snapshot/17",
            "engine-snapshot/18",
            "engine-snapshot/19",
            "engine-snapshot/20",
        ):
            raise StateMachineError(
                "unsupported_mechanical_version", "Complete noncombat state was not initialized"
            )
        if actor_ids is None:
            actor_ids = tuple(
                a[0]
                for a in self._conn.execute(
                    "SELECT actor_id FROM actors WHERE session_id=? AND current_scene_id=? "
                    "ORDER BY actor_id",
                    (sid, row["current_scene_id"]),
                )
            )
        owners = set(actor_ids)
        components = self.characters.rule_components(sid, owners)
        actors = self.characters.rule_actors(sid, owners)
        scene_data = self.facts.mechanical_scene(sid, row["current_scene_id"])
        if scene_data is not None and package is not None:
            projected, unknown, _ = self.world.objects.lights.current_project(
                sid, scene_data["scene_id"], package
            )
            if unknown:
                raise StateMachineError(
                    "unsupported_light_geometry", "Mechanical lighting contains uncertainty"
                )
            scene_data = {**scene_data, "grid": projected}
        try:
            return NonCombatSnapshot.model_validate_json(
                canonical_json(
                    {
                        "snapshot_kind": "non_combat",
                        "snapshot_schema_version": row["mechanical_schema_version"],
                        "session_id": sid,
                        "world_version": row["world_version"],
                        "character_states": [actors[a] for a in actor_ids],
                        **components,
                        "combat_setup": None,
                        "scene_state": scene_data,
                    }
                )
            )
        except (ValidationError, KeyError, TypeError) as exc:
            raise StateMachineError(
                "invalid_mechanical_state", "Current scene lacks complete mechanical facts"
            ) from exc

    def validate_saved_mechanics(self, row):
        """Validate stored stocks without requiring every scene NPC to support RE.

        Resuming exploration is allowed in scenes containing ordinary NPCs with
        no mechanical profile. A later rule request still requires a complete
        local snapshot; recovery must not create those missing profiles.
        """
        if row["mechanical_schema_version"] not in (
            "engine-snapshot/17",
            "engine-snapshot/18",
            "engine-snapshot/19",
            "engine-snapshot/20",
        ):
            raise StateMachineError(
                "unsupported_mechanical_version", "Old mechanical facts need migration"
            )
        actors = self.characters.rule_actors(row["session_id"])
        if row["pc_actor_id"] not in actors:
            raise StateMachineError("incomplete_session", "Mechanical PC facts are missing")
        try:
            for actor in actors.values():
                CharacterStateV2.model_validate_json(canonical_json(actor))
        except (ValidationError, ValueError, TypeError) as exc:
            raise StateMachineError(
                "invalid_mechanical_state", "Stored Actor facts are invalid"
            ) from exc
        self.characters.rule_components(row["session_id"], set(actors), full_audit=True)
        for actor_id in actors:
            self.characters.effects.effect_roll_bonuses(row["session_id"], actor_id)

    @scoped_read
    def _combat_snapshot(
        self, row, *, for_pass=False, for_walk=False, attack_actors=None, package=None
    ):
        """Build fixed combat facts, projecting live cover on an attack's exact ray.

        An attack caller supplies its pinned Package so World can resolve only
        objects on that ray in the same scoped read as the combat Snapshot.
        """
        from .grid import cell_in_bounds

        sid = row["session_id"]
        if row["mechanical_schema_version"] not in (
            "engine-snapshot/17",
            "engine-snapshot/18",
            "engine-snapshot/19",
            "engine-snapshot/20",
        ):
            raise StateMachineError(
                "unsupported_mechanical_version", "Old save lacks proven current component facts"
            )
        combat = self._conn.execute("SELECT * FROM combats WHERE session_id=?", (sid,)).fetchone()
        if combat is None:
            raise StateMachineError("combat_not_initialized", "Session has no mechanical encounter")
        state = json.loads(combat["state_json"])
        dynamic = combat["region_json"] is not None or combat["withdrawal_distance_ft"] is not None
        roster = set(state["initiative_ids"])
        state.update(self.characters.effects.combat_fields(sid, roster))
        scene = self.facts.mechanical_scene(sid, combat["scene_id"])
        if not state["ended"]:
            prepared_grid = self.facts.maps.scene(sid, combat["scene_id"]).grid
            state["actor_zone"] = self._current_cells(
                sid,
                combat["scene_id"],
                state["initiative_ids"],
                prepared_grid,
            )
            ray = None
            if attack_actors is not None and not for_pass:
                attacker_id, target_id, target_cell = attack_actors
                start = state["actor_zone"].get(attacker_id)
                end = target_cell or state["actor_zone"].get(target_id)
                if target_cell is not None and not cell_in_bounds(
                    prepared_grid.topology, target_cell
                ):
                    # RE reports the invalid aim; no World ray fact applies to it.
                    end = None
                try:
                    ray = (
                        (start, *cover_ray_cells(start, end))
                        if start is not None and end is not None
                        else ()
                    )
                except ValueError:
                    # Let RE reject a malformed aim; it needs no passage or cover ray.
                    ray = ()
                if ray:
                    assert package is not None
                    contributions = self.world.objects.spatial.local_cover_contributions(
                        sid, combat["scene_id"], ray[1:], package
                    )
                    if contributions:
                        grid = scene["grid"]
                        cover = dict(grid["cover_cells"])
                        rank = {"half": 1, "three_quarters": 2, "total": 3}
                        for _, cell, degree in contributions:
                            if rank[degree] > rank.get(cover.get(cell), 0):
                                cover[cell] = degree
                        scene = {**scene, "grid": {**grid, "cover_cells": cover}}
            if dynamic and not for_pass and (attack_actors is None or ray):
                closed = self.world.closed_combat_passage_cells(sid, combat["scene_id"], cells=ray)
                if closed:
                    grid = scene["grid"]
                    scene = {
                        **scene,
                        "grid": {
                            **grid,
                            "blocked_cells": sorted(set(grid["blocked_cells"]) | closed),
                        },
                    }
        try:
            components = self.characters.rule_components(sid, roster)
            if self.loader.spell_turn_clock_ids:
                exact_effects = {
                    effect_reference(
                        effect["target_id"],
                        effect["id"],
                        effect["origin"],
                        effect.get("effect_instance_id"),
                    )
                    for effect in components["effect_states"]
                }
                clocks = [
                    asdict(clock)
                    for clock in self.characters.effects.combat_duration_clocks(
                        sid, state["combat_id"]
                    )
                    if clock.identity in exact_effects
                ]
                if clocks:
                    components["duration_clocks"] = clocks
            actors = self.characters.combat_rule_actors(
                sid,
                roster,
                components["inventory_state"]["entries"],
            )
            if dynamic and not state["ended"]:
                # Active rules can only resolve participant references. The owning
                # actor facts and original damage/death events retain attribution.
                actors = {
                    identity: (
                        {**actor, "last_damaged_by": None}
                        if actor["last_damaged_by"] not in roster
                        else actor
                    )
                    for identity, actor in actors.items()
                }
                state["deaths_recorded"] = [
                    {**death, "killer_id": None} if death["killer_id"] not in roster else death
                    for death in state["deaths_recorded"]
                ]
            snapshot = CombatSnapshot.model_validate_json(
                canonical_json(
                    {
                        "snapshot_schema_version": row["mechanical_schema_version"],
                        "snapshot_kind": "combat",
                        "session_id": sid,
                        "world_version": row["world_version"],
                        "character_states": [actors[a] for a in state["initiative_ids"]],
                        **components,
                        "scene_state": scene,
                        "combat_state": state,
                    }
                )
            )
            shield_fields = shield_combat_fields(snapshot, self.loader)
            if shield_fields:
                snapshot = snapshot.model_copy(
                    update={"combat_state": snapshot.combat_state.model_copy(update=shield_fields)}
                )
            if for_pass and not (snapshot.duration_clocks or has_speed_effects(snapshot)):
                independent = self.characters.effects.world_passive_identities(sid, roster)
                if independent:
                    snapshot = snapshot.model_copy(
                        update={
                            "effect_states": tuple(
                                effect
                                for effect in snapshot.effect_states
                                if effect_identity(effect) not in independent
                            )
                        }
                    )
            return self._project_walk_budgets(snapshot) if for_walk else snapshot
        except (ValidationError, KeyError, TypeError) as exc:
            raise StateMachineError(
                "invalid_mechanical_state", "Stored Engine state is incomplete"
            ) from exc

    @staticmethod
    def _project_walk_budgets(snapshot):
        """Project budgets for timed walk modifiers from the fixed combat ledgers."""
        try:
            bonuses = timed_walk_bonuses(snapshot)
        except ValueError:
            # Keep the complete fixed input for other mechanics and RE refusal of walking.
            return snapshot
        if not any(bonuses.values()):
            return snapshot
        ledgers = snapshot.combat_state.movement_ledgers

        def project(actor):
            """Update the walking mirror while leaving the expenditure ledger fixed."""
            bonus = bonuses.get(actor.entity_id, 0)
            if not bonus or (ledger := ledgers[actor.entity_id]).active_mode != "walk":
                return actor
            return actor.model_copy(
                update={"movement_remaining": ledger.remaining(walk_speed(actor, bonus))}
            )

        return snapshot.model_copy(
            update={
                "character_states": tuple(project(actor) for actor in snapshot.character_states)
            }
        )

    def _current_cells(self, sid, scene_id, roster, grid):
        """Read required actor cells and check map consistency and duplicate occupancy."""
        from .grid import cell_in_bounds

        topology = self.world.grid.reader.topology_for_grid(sid, scene_id, grid)
        positions = {}
        for actor_id in roster:
            position = self.characters.position(sid, actor_id)
            if (
                position.scene_id != scene_id
                or not cell_in_bounds(topology, position.cell)
                or not topology.is_valid_cell(position.cell)
            ):
                raise StateMachineError(
                    "invalid_spatial_state", "Current actor position is incomplete"
                )
            positions[actor_id] = position.cell
        if len(set(positions.values())) != len(positions):
            raise StateMachineError("invalid_spatial_state", "Encounter occupancy overlaps")
        return positions

    def _rng_context(self, row):
        """Delegate RNG context reading to the unified runtime."""
        return self.world.runtime.rng_context(row)

    def _prepare_combat(self, row, package):
        """Verify fixed bindings and combat foundations before preparing snapshot and RNG
        inputs.
        """
        self._verify_dnd_binding(package, row)
        if package.combat_foundation_json is None:
            raise StateMachineError("unsupported_operation", "Package has no reviewed encounter")
        data = json.loads(package.combat_foundation_json)
        original = validate_foundation(data)
        if original.scene_state.scene_id != row["current_scene_id"]:
            raise StateMachineError(
                "invalid_combat_foundation", "Encounter must be in its authored scene"
            )
        if original.combat_state.party_ids != {row["pc_template_id"]}:
            raise StateMachineError(
                "invalid_combat_foundation", "Encounter must use selected PC template"
            )
        data = _remap(data, row["pc_template_id"], row["pc_actor_id"])
        data["snapshot"]["session_id"] = row["session_id"]
        data["snapshot"]["world_version"] = row["world_version"]
        spatial = self.facts.spatial_scene(row["session_id"], row["current_scene_id"])
        if spatial is not None:
            self.world._spatial_combat_guard(row["session_id"], row["current_scene_id"], package)
            roster = data["snapshot"]["combat_state"]["initiative_ids"]
            present = {
                r[0]
                for r in self._conn.execute(
                    "SELECT actor_id FROM actors WHERE session_id=? AND current_scene_id=?",
                    (row["session_id"], row["current_scene_id"]),
                )
            }
            if present != set(roster):
                raise StateMachineError(
                    "invalid_spatial_state", "Encounter roster must cover present actors"
                )
            data["snapshot"]["scene_state"] = spatial
        if not self.facts.instances.session_value(row["session_id"], "has_noncombat"):
            exclude = (
                {"spells_known"}
                if original.snapshot_schema_version == "engine-snapshot/20"
                else None
            )
            data["snapshot"]["character_states"] = [
                self.characters.initial_rule_actor(row["session_id"], actor).model_dump(
                    mode="json", exclude=exclude
                )
                for actor in CombatSnapshot.model_validate_json(
                    canonical_json(data["snapshot"])
                ).character_states
            ]
        if self.facts.instances.session_value(row["session_id"], "has_noncombat"):
            try:
                roster = data["snapshot"]["combat_state"]["initiative_ids"]
                actors = self.characters.rule_actors(row["session_id"], set(roster))
                data["snapshot"]["character_states"] = [actors[a] for a in roster]
                data["snapshot"].update(
                    self.characters.rule_components(row["session_id"], set(roster))
                )
                data["snapshot"]["scene_state"] = self.facts.mechanical_scene(
                    row["session_id"], row["current_scene_id"]
                )
            except (KeyError, TypeError) as exc:
                raise StateMachineError(
                    "invalid_mechanical_state", "Encounter dependencies are missing"
                ) from exc
        data["snapshot"]["combat_state"]["actor_zone"] = self._current_cells(
            row["session_id"],
            row["current_scene_id"],
            data["snapshot"]["combat_state"]["initiative_ids"],
            data["snapshot"]["scene_state"]["grid"],
        )
        snapshot = CombatSnapshot.model_validate_json(canonical_json(data["snapshot"]))
        if snapshot.scene_state.scene_id != row["current_scene_id"]:
            raise StateMachineError(
                "invalid_combat_foundation", "Encounter must be in current scene"
            )
        if reason := template_support_failure(snapshot, self.loader):
            raise StateMachineError("unsupported_combat_foundation", reason)
        return (snapshot, RNGState.model_validate_json(canonical_json(data["rng_state"])))

    async def _evaluate_dnd(self, request):
        """Invoke stateless evaluation with the selected fixed rules loader."""
        return await evaluate(request, loader=self.loader)

    def _dnd_capability(self, payload, actor_id, snapshot):
        """Determine command support from actual actor, monster and operation state."""
        if type(payload) is SavePayload:
            return None
        if type(payload) is CheckPayload:
            return "pending_choice_unsupported" if payload.dc is None else None
        if type(payload) is CombatClosePayload:
            return None
        if type(payload) in (
            ExplorationItemUsePayload,
            ExplorationEnvironmentalSpellCastPayload,
            ExplorationMultiSpellCastPayload,
            ExplorationSpellCastPayload,
        ):
            return None  # RE validates the fixed exploration operation.
        if type(payload) is ItemUsePayload:
            if payload.target_id != actor_id or actor_id not in snapshot.combat_state.party_ids:
                return "item_unauthorized"
            if not any(
                e.instance_id == payload.instance_id for e in snapshot.inventory_state.entries
            ):
                return "item_missing"
            return None
        combat = snapshot.combat_state
        if payload.intent_type == "drop_concentration":
            return None  # RE validates the caster's current group and the exact intent.
        if payload.intent_type == "cast_spell":
            if payload.spell_id is None:
                return "intent.capability"
            if payload.spell_id == "haste":
                basic = type(payload)(
                    intent_type="cast_spell",
                    source_id=payload.source_id,
                    spell_id="haste",
                    target_id=payload.target_id,
                    target_ids=payload.target_ids,
                    slot_level=payload.slot_level,
                    spell_source_id=payload.spell_source_id,
                    willing_target_ids=payload.willing_target_ids,
                )
                if (
                    payload != basic
                    or snapshot.snapshot_schema_version != "engine-snapshot/20"
                    or payload.source_id not in (None, actor_id)
                    or payload.target_id not in combat.initiative_ids
                    or payload.target_ids not in (None, (payload.target_id,))
                    or payload.willing_target_ids != (payload.target_id,)
                    or payload.spell_source_id is None
                    or actor_id not in combat.party_ids
                    or combat.pending_reactions
                    or combat.active_reaction_responses
                    or combat.reaction_effects_pending_expiry
                    or combat.sap_marks
                    or _has_combat_effects(snapshot)
                ):
                    return "spell.capability"
                return None
            if payload.spell_id == "hold-person":
                # The bound rules engine admits the requested slot level and target count.
                basic = type(payload)(
                    intent_type="cast_spell",
                    source_id=payload.source_id,
                    spell_id="hold-person",
                    target_id=payload.target_id,
                    target_ids=payload.target_ids,
                    slot_level=payload.slot_level,
                    spell_source_id=payload.spell_source_id,
                )
                if (
                    payload != basic
                    or snapshot.snapshot_schema_version != "engine-snapshot/20"
                    or payload.source_id not in (None, actor_id)
                    or payload.target_id is None
                    or payload.spell_source_id is None
                    or actor_id not in combat.party_ids
                    or combat.pending_reactions
                    or combat.active_reaction_responses
                    or combat.reaction_effects_pending_expiry
                    or combat.sap_marks
                    or _has_combat_effects(snapshot)
                ):
                    return "spell.capability"
                return None
            canonical = get_default_ruleset()
            mechanism = ordinary_spell_mechanism(canonical, payload.spell_id)
            if mechanism is None:
                return "intent.capability"
            spell = canonical.get_spell(payload.spell_id)
            if spell is None:
                return "spell.capability"
            level = spell.level
            cure_wounds = spell.slug == "cure-wounds" and mechanism == "healing"
            point_save = mechanism == "area_save_damage"
            hit_speed_rider = spell_attack_has_speed_effect(canonical, payload.spell_id)
            basic = type(payload)(
                intent_type="cast_spell",
                source_id=payload.source_id,
                spell_id=payload.spell_id,
                target_id=None if point_save else payload.target_id,
                target_ids=payload.target_ids
                if mechanism == "healing" and spell.activities[0].target.affects.count != "1"
                else None,
                target_zone_id=payload.target_zone_id if point_save else None,
                slot_level=payload.slot_level,
                spell_source_id=payload.spell_source_id,
            )
            if (
                payload != basic
                or (
                    not cure_wounds
                    and payload.slot_level not in ((None, 0) if level == 0 else (level,))
                )
                or payload.source_id not in (None, actor_id)
                or payload.spell_source_id is None
                or (payload.target_zone_id is None if point_save else payload.target_id is None)
                or actor_id not in combat.party_ids
                or combat.pending_reactions
                or (snapshot.effect_states and not hit_speed_rider)
                or (
                    hit_speed_rider
                    and (
                        snapshot.snapshot_schema_version != "engine-snapshot/20"
                        or speed_cast_support_failure(snapshot, payload.target_id) is not None
                    )
                )
            ):
                return "spell.capability"
            return None
        if payload.intent_type == "move":
            if payload.source_id not in (None, actor_id):
                return "intent.capability"
            if combat.pending_reactions and (
                len(combat.pending_reactions) != 1
                or not isinstance(
                    combat.pending_reactions[0],
                    (OpportunityAttackState, OpportunityDeclineState),
                )
                or combat.pending_reactions[0].mover_id != actor_id
            ):
                return "intent.capability"
            if any(
                combat.actor_zone[identity] == payload.target_zone_id
                for identity in combat.dead_ids
            ):
                # RE leaves dead creatures out of its movement occupancy. SM
                # still holds their position and its World grid requires one actor per cell.
                return "position_conflict"
            return None
        if payload.intent_type in {"dash", "dodge", "disengage"}:
            if payload != type(payload)(
                intent_type=payload.intent_type, source_id=payload.source_id
            ) or payload.source_id not in (None, actor_id):
                return "intent.capability"
            return None
        if payload.intent_type != "attack":
            if payload.intent_type == "pass":
                basic = type(payload)(intent_type="pass", source_id=payload.source_id)
                if (
                    payload == basic
                    and payload.source_id in (None, actor_id)
                    and len(combat.pending_reactions) == 1
                    and isinstance(
                        combat.pending_reactions[0],
                        (OpportunityAttackState, OpportunityDeclineState),
                    )
                    and not _has_combat_effects(snapshot)
                ):
                    return None
                if (
                    payload == basic
                    and payload.source_id in (None, actor_id)
                    and snapshot.snapshot_schema_version == "engine-snapshot/20"
                    and combat.active_reaction_responses
                    and not combat.pending_reactions
                    and shield_support_failure(snapshot, self.loader, turn=True) is None
                ):
                    return None
                if (
                    payload == basic
                    and payload.source_id in (None, actor_id)
                    and snapshot.snapshot_schema_version == "engine-snapshot/20"
                    and combat.active_reaction_responses
                    and not combat.pending_reactions
                    and any(e.id == BURNING_EFFECT_ID for e in snapshot.effect_states)
                ):
                    try:
                        without_burning, sources = burning_turn_input(snapshot, self.loader)
                    except ValueError:
                        pass
                    else:
                        graph = (
                            shield_graph(without_burning)
                            if shield_support_failure(without_burning, self.loader, turn=True)
                            is None
                            else None
                        )
                        if graph is not None and sources:
                            return None
                if (
                    payload == basic
                    and payload.source_id in (None, actor_id)
                    and not (
                        combat.pending_reactions
                        or combat.active_reaction_responses
                        or combat.reaction_effects_pending_expiry
                        or combat.sap_marks
                    )
                    and (
                        not _has_combat_effects(snapshot)
                        or _hold_source(snapshot) is not None
                        or hold_poison_source(snapshot) is not None
                        or _poison_only(snapshot)
                        or has_haste_effects(snapshot)
                        or has_speed_effects(snapshot)
                        or snapshot.duration_clocks
                        or supports_fixed_combat_regions(snapshot, self.loader)
                        or any(effect.id == BURNING_EFFECT_ID for effect in snapshot.effect_states)
                    )
                ):
                    return None
            return "intent.capability"
        selected = (
            payload.weapon_instance_id
            if snapshot.snapshot_schema_version
            in ("engine-snapshot/18", "engine-snapshot/19", "engine-snapshot/20")
            else payload.weapon_id
        )
        if selected is None and payload.stat_block_action_id is None:
            return "pending_choice_unsupported"
        if payload.stat_block_action_id is not None:
            slug = snapshot.combat_state.monster_slug_by_entity.get(actor_id)
            monster = self.loader.get_monster(slug) if slug else None
            if monster is None or payload.stat_block_action_id not in {
                a.slug for a in monster.actions
            }:
                return "unsupported_stat_block_action"
        return None

    def _apply_dnd_changes(
        self,
        row,
        changes,
        *,
        command_id=None,
        snapshot=None,
        turn_starts=(),
        cast_spell_id=None,
        cast_slot_level=None,
    ):
        """Adopt verified rules changes through domain interfaces in the shared write
        scope.
        """
        self.store.require_write()
        sid = row["session_id"]
        effect_updates = any(
            component
            in {
                "hold_graph",
                "haste_graph",
                "combat_effect",
                "effect_lifecycle",
                "combat_duration_clock",
                "hold_concentration",
                "effect_follow_up",
                "shield_graph",
            }
            for component, _, _, _ in changes
        )
        for component, _, _, operation in changes:
            if component == "hold_concentration":
                self.characters.effects.assert_concentration(sid, operation)
        for component, identity, field, value in changes:
            if component == "actor" and field == "conditions":
                independent = [
                    condition for condition in value if condition["source_effect_id"] is None
                ]
                if (
                    not effect_updates
                    and self.characters.effects.actor_conditions(sid, identity, independent)
                    != value
                ):
                    _invalid("Delta changed effect-linked conditions")
        for component, identity, field, value in changes:
            if component == "item" and field == "consume":
                before = self.facts.object(sid, identity)
                if before is None or self.facts.item_entry(before) != value or command_id is None:
                    _invalid("Selected inventory instance changed")
                self.facts.consume_item(sid, before, command_id)
            elif component == "item" and field in ("spend_charge", "depleted_staff"):
                expected, amount = value
                before = self.facts.object(sid, identity)
                if before is None or self.facts.item_entry(before) != expected:
                    _invalid("Selected item charge pre-value changed")
                if field == "depleted_staff":
                    if command_id is None or expected["charges_remaining_per_unit"] != amount:
                        _invalid("Staff did not spend its last charge")
                    self.characters.set_held_weapon(sid, expected["owner_id"], None, "none")
                    self.facts.consume_item(sid, before, command_id, depleted_staff=True)
                else:
                    self.facts.spend_item_charge(sid, before, amount=amount)
            elif component == "xp":
                self.characters.award_xp(sid, identity, value)
            elif component == "resource":
                expected_current, amount = value
                self.characters.spend_resource(
                    sid, identity, field, amount, expected_current=expected_current
                )
            elif component == "resource_restore":
                self.characters.restore_resource(sid, identity, field, *value)
            elif component == "rest_effect":
                for expected in value:
                    self.characters.effects.apply_rest_expiry(sid, expected)
            elif component == "independent_condition":
                expected, remaining = value
                if self.characters.condition(
                    sid, identity, field
                ) != expected or not self.characters.remove_condition(sid, identity, field):
                    raise StateMachineError("version_conflict", "Selected condition changed")
                independent = self.characters.conditions(sid, identity)
                if (
                    self.characters.effects.actor_conditions(sid, identity, independent)
                    != remaining
                ):
                    _invalid("Exact condition removal changed another source")
            elif component == "world_effect" and field == "create":
                self.world.runtime.time.consumers["effects"].apply_verified(
                    sid, value, spell_id=cast_spell_id, cast_slot_level=cast_slot_level
                )
            elif component == "world_effect_group" and field == "create":
                self.world.runtime.time.consumers["effects"].apply_verified_group(
                    sid, value, spell_id=cast_spell_id, cast_slot_level=cast_slot_level
                )
            elif component == "combat_effect":
                self.characters.effects.apply_combat_creation(sid, value)
            elif component == "shield_graph":
                self.characters.effects.apply_shield(sid, value)
            elif component == "slot_ledger":
                self.records.spend_slot(
                    sid,
                    value.combat_id,
                    identity,
                    value.slot_kind,
                    value.level,
                    value.expected,
                    value.value,
                )
            elif component == "hold_graph":
                self.characters.effects.create_concentration(
                    sid,
                    command_id,
                    identity,
                    value.concentration_id,
                    value.rounds,
                    (
                        {
                            "effect": entry.effect.model_dump(mode="json"),
                            "conditions": list(entry.lineage.statuses),
                            "lifecycle": entry.clock.model_dump(mode="json")["state"]
                            if entry.clock
                            else None,
                        }
                        for entry in value.entries
                    ),
                )
            elif component == "haste_graph":
                self.characters.effects.create_concentration(
                    sid,
                    command_id,
                    identity,
                    value.concentration_id,
                    value.rounds,
                    (
                        {
                            "effect": value.effect.model_dump(mode="json"),
                            "conditions": value.lineage.statuses,
                            "lifecycle": value.lifecycle.model_dump(mode="json")["state"],
                        },
                    ),
                )
            elif component == "effect_lifecycle":
                self.characters.effects.apply_lifecycle(sid, value)
            elif component == "combat_duration_clock":
                self.characters.effects.apply_combat_duration(
                    sid, value.combat_id, expected=value.expected, clock=value.value
                )
            elif component == "effect_follow_up":
                self.characters.effects.apply_follow_up(sid, value)
            elif component == "hold_concentration":
                self.characters.effects.apply_concentration(sid, value)
            elif component == "position":
                position = self.characters.position(sid, identity)
                if (position.scene_id, position.cell) != (value.scene_id, value.expected):
                    raise StateMachineError("version_conflict", "Walking position changed")
                edges = require_walk_route(self.world, sid, value)
                self.characters.move(sid, identity, SpatialPosition(value.scene_id, value.value))
                adopt_combat_region_edges(
                    self.world, row, snapshot, identity, value.scene_id, edges
                )
            elif component == "actor" and field == "hp_current":
                self.characters.set_hp(sid, identity, value)
            elif component == "actor" and field == "hp_pair":
                self.characters.set_hp_pair(sid, identity, value)
            elif component == "actor":
                self.characters.update_rule_metadata(
                    sid,
                    identity,
                    field,
                    [condition for condition in value if condition["source_effect_id"] is None]
                    if field == "conditions"
                    else value,
                )
            elif component == "combat":
                if field == "ended" and value:
                    combat = self._conn.execute(
                        "SELECT scene_id,state_json FROM combats WHERE session_id=?", (sid,)
                    ).fetchone()
                    roster = json.loads(combat["state_json"])["initiative_ids"]
                    prepared = self.facts.maps.scene(sid, combat["scene_id"]).grid
                    cells = self._current_cells(sid, combat["scene_id"], roster, prepared)
                    self.records.freeze_positions(sid, cells)
                self.records.update_rule_state(sid, field, value)
            elif component == "ledger":
                self.records.update_ledger(sid, identity, value)
            else:
                _invalid("Unknown internal component edit")
        if effect_updates:
            for component, identity, field, value in changes:
                if component == "actor" and field == "conditions":
                    independent = [c for c in value if c["source_effect_id"] is None]
                    if (
                        self.characters.effects.actor_conditions(sid, identity, independent)
                        != value
                    ):
                        _invalid("Effect-linked conditions differ after adoption")
        for incoming in turn_starts:
            adopt_combat_region_turn_start(
                self.world, row, snapshot, incoming, effect_updates=effect_updates
            )

    def spell_end_applications(self, sid, actor_id):
        """Read only this caster's relevant target facts under the snapshot's read scope."""
        return tuple(
            application
            for need in cast_termination_needs(self.loader)
            for application in self.characters.effects.target_spell_applications(
                sid, actor_id, need
            )
        )

    def request(
        self,
        command,
        package,
        snapshot,
        rng,
        *,
        row=None,
        spell_positions=None,
        environmental_schema_version=None,
        multi_spell_positions=None,
        exploration_charge=False,
        spell_end_applications=(),
        item_area_facts=None,
        independent_condition=None,
        mechanism_save_source=None,
    ):
        """Build a rules request with the Session binding and isolated fixed inputs.

        Environmental casts use the schema chosen when RE declared their required actors.
        """
        row = row if row is not None else self._pinned_row(command.session_id, package)
        if type(command.payload) is ExplorationEnvironmentalSpellCastPayload:
            assert environmental_schema_version is not None
        cast_version = (
            IDENTIFY_ACTIVITY_SCHEMA_VERSION
            if type(command.payload) is ExplorationCastActivityPayload
            and command.payload.identify is not None
            else CAST_ACTIVITY_SCHEMA_VERSION
            if type(command.payload) is ExplorationCastActivityPayload
            else MULTI_SPELL_SCHEMA_VERSION
            if type(command.payload) is ExplorationMultiSpellCastPayload
            else environmental_schema_version
            if type(command.payload) is ExplorationEnvironmentalSpellCastPayload
            else "engine-evaluation/30"
            if command.command_type == "combat.intent"
            and snapshot.snapshot_schema_version == "engine-snapshot/20"
            and not (
                command.payload.intent_type == "attack" and command.payload.target_cell is not None
            )
            and (
                command.payload.spell_id == "haste"
                or (
                    command.payload.intent_type in {"pass", "drop_concentration", "attack"}
                    and has_haste_effects(snapshot)
                    and not (
                        command.payload.intent_type == "attack"
                        and any(
                            effect.id == "effect:warded"
                            and effect.target_id == command.payload.target_id
                            and not effect.disabled
                            for effect in snapshot.effect_states
                        )
                    )
                )
                or (
                    command.payload.intent_type == "cast_spell"
                    and command.payload.spell_id is not None
                    and spell_attack_has_speed_effect(self.loader, command.payload.spell_id)
                )
                or (
                    command.payload.intent_type in {"move", "pass"}
                    and (has_speed_effects(snapshot) or snapshot.duration_clocks)
                )
            )
            else ATTACK_RESOLUTION_SCHEMA_VERSION
            if command.command_type == "combat.intent"
            and snapshot.snapshot_schema_version == "engine-snapshot/20"
            and command.payload.intent_type == "attack"
            else WARD_SPELL_SCHEMA_VERSION
            if type(command.payload) is ExplorationSpellCastPayload
            and command.payload.target_ids is not None
            else CONDITION_CHOICE_SCHEMA_VERSION
            if type(command.payload) is ExplorationSpellCastPayload
            and command.payload.has_condition_choice
            else MATERIAL_SPELL_SCHEMA_VERSION
            if type(command.payload) is ExplorationSpellCastPayload
            and command.payload.material_instance_id is not None
            else "engine-evaluation/29"
            if type(command.payload) is ExplorationSpellCastPayload
            else STAFF_CAST_SCHEMA_VERSION
            if exploration_charge
            and any(
                e.instance_id == command.payload.instance_id and e.item_slug == "staff-of-healing"
                for e in snapshot.inventory_state.entries
            )
            else CHARGED_ITEM_SCHEMA_VERSION
            if exploration_charge
            else "engine-evaluation/28"
            if type(command.payload) is ExplorationItemUsePayload
            else "engine-evaluation/27"
            if snapshot.snapshot_schema_version == "engine-snapshot/20"
            else "engine-evaluation/26"
            if snapshot.snapshot_schema_version == "engine-snapshot/19"
            else "engine-evaluation/25"
            if snapshot.snapshot_schema_version == "engine-snapshot/18"
            else "engine-evaluation/24"
        )
        indexed_save = (
            type(command.payload) is SavePayload
            and mechanism_save_source is None
            and snapshot.snapshot_schema_version == "engine-snapshot/20"
        )
        request = RuleEvaluationRequest(
            schema_version=SAVE_ROLL_BONUS_SCHEMA_VERSION
            if indexed_save
            else SPELL_TERMINATION_SCHEMA_VERSION
            if spell_end_applications
            else cast_version,
            spell_end_facts=(
                SpellEndFacts(cast_schema_version=cast_version, applications=spell_end_applications)
                if spell_end_applications
                else None
            ),
            session_id=command.session_id,
            command_id=command.command_id,
            operation_kind=command.command_type,
            actor_id=command.actor_id,
            payload=copy.deepcopy(command.payload),
            state_snapshot=snapshot,
            ruleset_binding=self.session_binding(row),
            rng_context=rng,
            spell_positions=spell_positions,
            multi_spell_positions=multi_spell_positions,
            item_area_facts=item_area_facts,
            independent_condition=independent_condition,
            mechanism_save_source=mechanism_save_source,
        )
        if type(command.payload) is SavePayload:
            try:
                need = save_geometry_need(request, self.loader)
                bonus_need = save_roll_bonus_need(request, self.loader)
            except RulesetBindingError as exc:
                raise StateMachineError(
                    "ruleset_binding_mismatch", "Evaluator data/configuration differ"
                ) from exc
            if need is not None:
                request = request.model_copy(
                    update={"save_geometry": self._save_geometry(command, snapshot, need, package)}
                )
            elif command.payload.source_kind == "world_object":
                self._save_source_object(command.session_id, command.payload.source_id)
            elif command.payload.source_id is not None and not self.characters.actor_exists(
                command.session_id, command.payload.source_id
            ):
                raise StateMachineError("invalid_actor", "Save requires an existing actor source")
            if bonus_need is not None:
                request = request.model_copy(
                    update={
                        "save_roll_bonus": self.characters.effects.roll_bonus_dice(
                            command.session_id, bonus_need.holder_id, use=bonus_need.use
                        )
                    }
                )
        return request

    def _save_source_object(self, session_id, source_id):
        """Read the exact World source without exercising its capabilities."""
        source = self.facts.object(session_id, source_id) if source_id is not None else None
        if source is None:
            raise StateMachineError("invalid_target", "Save requires an existing World source")
        return source

    def _save_geometry(self, command, snapshot, need, package):
        """Fix the declared World endpoints and their relevant authored cover contributions."""
        from .grid import cell_in_bounds

        sid, scene_id = command.session_id, snapshot.scene_state.scene_id
        topology = self.world.grid.reader.topology_for_grid(
            sid, scene_id, snapshot.scene_state.grid.model_dump(mode="json")
        )
        if need.source_kind == "world_object":
            source = self.facts.placement(
                sid, need.source_id, row=self._save_source_object(sid, need.source_id)
            )
            source_scene, source_cell = source["scene_id"], source["cell"]
        else:
            if need.source_id == need.target_id:
                raise StateMachineError("invalid_actor", "Cover requires a distinct source actor")
            source = self.characters.position(sid, need.source_id)
            source_scene, source_cell = source.scene_id, source.cell
        target = self.characters.position(sid, need.target_id)
        if (
            source_scene != scene_id
            or target.scene_id != scene_id
            or not cell_in_bounds(topology, source_cell)
            or not cell_in_bounds(topology, target.cell)
        ):
            raise StateMachineError(
                "invalid_spatial_state", "Save source or target is outside the scene"
            )
        obstacles = ()
        if need.object_cover:
            ray = cover_ray_cells(source_cell, target.cell)
            obstacles = self.world.objects.spatial.local_cover_contributions(
                sid,
                scene_id,
                ray,
                package,
                exclude_object=need.source_id if need.source_kind == "world_object" else None,
            )
        return SaveGeometryFact(
            source_id=need.source_id,
            source_kind=need.source_kind,
            target_id=need.target_id,
            scene_id=scene_id,
            source_cell=source_cell,
            target_cell=target.cell,
            object_cover=tuple(
                SaveCoverObstacle(object_id=oid, cell=cell, degree=degree)
                for oid, cell, degree in obstacles
            ),
        )

    def query_availability(
        self,
        session_id,
        actor_id,
        payload,
        package,
        *,
        row=None,
        can_preview_attack_mechanics=False,
    ):
        """Build the snapshot after verifying the pinned binding, then query availability."""
        row = row if row is not None else self._pinned_row(session_id, package)
        self._verify_dnd_binding(package, row)
        attack_actors = (
            (actor_id, payload.target_id, getattr(payload, "target_cell", None))
            if payload.intent_type == "attack"
            else None
        )
        snapshot = self._combat_snapshot(row, attack_actors=attack_actors, package=package)
        owner = self._conn.execute(
            "SELECT process_id FROM combats WHERE session_id=?", (session_id,)
        ).fetchone()[0]
        try:
            request = ActionAvailabilityRequest(
                schema_version=(
                    "engine-availability/18"
                    if snapshot.snapshot_schema_version == "engine-snapshot/20"
                    else "engine-availability/15"
                    if snapshot.snapshot_schema_version == "engine-snapshot/19"
                    else "engine-availability/14"
                    if snapshot.snapshot_schema_version == "engine-snapshot/18"
                    else "engine-availability/13"
                ),
                session_id=session_id,
                operation_kind="combat.intent",
                actor_id=actor_id,
                payload=copy.deepcopy(payload),
                state_snapshot=snapshot,
                ruleset_binding=self.session_binding(row),
                include_hit_preview=can_preview_attack_mechanics,
            )
            capability = (
                self._dnd_capability(payload, actor_id, snapshot)
                if payload.intent_type == "attack"
                else "intent.capability"
            )
            if owner != process_id() and not snapshot.combat_state.ended:
                capability = "combat_unrestorable"
            if capability is not None:
                result = ActionAvailabilityResult(
                    schema_version=request.schema_version,
                    session_id=session_id,
                    actor_id=actor_id,
                    operation_kind=request.operation_kind,
                    snapshot_world_version=snapshot.world_version,
                    ruleset_binding=request.ruleset_binding,
                    status="unknown",
                    reason=RuleError(code=capability, reason="Capability is not supported"),
                )
            else:
                if can_preview_attack_mechanics:
                    request = self._with_attack_stage_facts(
                        request, package, availability_attack_request_fact_needs
                    )
                result = query_action_availability(request, loader=self.loader)
        except RulesetBindingError as exc:
            raise StateMachineError(
                "ruleset_binding_mismatch", "Availability evaluator binding differs"
            ) from exc
        except ValidationError as exc:
            raise StateMachineError("rule_schema_error", "Invalid availability schema") from exc
        except Exception as exc:
            raise StateMachineError("rule_query_failed", "Availability query failed") from exc
        try:
            result = ActionAvailabilityResult.model_validate(copy.deepcopy(result))
            if (
                result.session_id != request.session_id
                or result.actor_id != request.actor_id
                or result.operation_kind != request.operation_kind
                or result.schema_version != request.schema_version
                or result.snapshot_world_version != snapshot.world_version
                or result.ruleset_binding != request.ruleset_binding
            ):
                raise ValueError("Availability response differs from request")
        except (ValidationError, ValueError, TypeError) as exc:
            raise StateMachineError("invalid_rule_result", "Invalid availability result") from exc
        # Free-text Engine preflight errors may mention hidden mechanical inputs.
        # Expose a bounded code and a generic status description to the authorized actor.
        safe_preview = (
            result.hit_preview
            if can_preview_attack_mechanics and result.hit_preview is not None
            else AttackHitPreview(status="unknown")
        )
        return result.model_copy(
            update={
                "hit_preview": safe_preview,
                "reason": RuleError(
                    code=result.reason.code,
                    reason={
                        "available": "Available now; execution revalidates permission and state.",
                        "unavailable": "Unavailable on this snapshot.",
                        "unknown": "This capability cannot currently be determined.",
                    }[result.status],
                ),
            }
        )

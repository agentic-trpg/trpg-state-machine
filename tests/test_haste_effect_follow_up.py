"""Haste and Lethargy through the public combat command and character reads."""

from dataclasses import replace
from random import Random

import pytest
from dnd5e_engine import evaluation_delta as delta
from dnd5e_engine import evaluation_turn
from dnd5e_engine.evaluation_actor import combatant
from dnd5e_engine.evaluation_contracts import CombatIntentPayload
from dnd5e_engine.evaluation_pre_attack import sanctuary_application
from dnd5e_engine.evaluation_rng import RNGState
from dnd5e_engine.evaluation_ruleset import ruleset_binding
from dnd5e_engine.events import ConditionApplied
from dnd5e_engine.rules.character import proficiency_grants
from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader
from dnd_support import create, initialize
from item_support import NPC, item_data, item_loader
from test_hold_effect_atomicity import _effect_counts
from test_hold_effect_candidate import hold_attack_command, pass_command

from trpg_state_machine import StateMachine, StateMachineError, TypedCommand
from trpg_state_machine.choice_models import ChoiceRespondOperationPayload
from trpg_state_machine.package import _validate
from trpg_state_machine.perception import GameViewContext

HASTE_WEAPON = "object.haste_rapier"


@pytest.fixture
def haste_combat(tmp_path, context, request):
    """Initialize combat with a Wizard 5, prepared Haste and its material binding."""
    canonical = BundledAssetLoader()
    base = item_loader()
    wizard = canonical.get_class("wizard")
    evoker = canonical.get_subclass("evoker")
    features = sorted(
        {
            grant.slug
            for definition in (wizard, evoker)
            for grant in definition.granted_features
            if grant.ref_type == "feature" and grant.level <= 5
        }
    )
    component = "component-pouch"
    pouch_id = "object.pouch"
    seed, armed = getattr(request, "param", (0, False))
    assets = MemoryAssetLoader(
        items=[*base._items.values(), canonical.get_item(component)],
        monsters=list(base._monsters.values()),
        classes=[wizard],
        subclasses=[evoker],
        features=[canonical.get_feature(slug) for slug in features],
        spells=[
            canonical.get_spell("haste"),
            canonical.get_spell("fire-bolt"),
            canonical.get_spell("sanctuary"),
        ],
        conditions=[canonical.get_condition("incapacitated")],
    )
    data = item_data()
    data["manifest"]["ruleset_binding"] = ruleset_binding(assets).model_dump(mode="json")
    template = data["pc_templates"][0]
    template["character"]["inventory"] = [component]
    if armed:
        data["scenes"][0]["objects"].append(
            {
                "object_id": HASTE_WEAPON,
                "state": None,
                "movable": False,
                "blocks_passage": False,
                "initial_cell": "2,1",
            }
        )
        data["item_transfers"].append(
            {
                "instance_id": HASTE_WEAPON,
                "item_slug": "rapier",
                "initial_owner_id": NPC,
                "quantity": 1,
                "charges_remaining_per_unit": 0,
                "policy": "ordinary_public",
            }
        )
    if hasattr(request, "param"):
        data["actors"][0]["initial_cell"] = "1,0"
        template["character"]["hp"] = {"current": 30, "max": 30}
    data["scenes"][0]["objects"].append(
        {
            "object_id": pouch_id,
            "state": None,
            "movable": False,
            "blocks_passage": False,
            "initial_cell": "2,1",
        }
    )
    data["item_transfers"].append(
        {
            "instance_id": pouch_id,
            "item_slug": component,
            "initial_owner_id": template["pc_template_id"],
            "quantity": 1,
            "charges_remaining_per_unit": 0,
            "policy": "ordinary_public",
        }
    )
    proficiency = proficiency_grants([(wizard, 5, "primary")])
    slots = {1: 4, 2: 3, 3: 2}
    for foundation in data["rule_bindings"].values():
        foundation["rng_state"] = RNGState.capture(Random(seed)).model_dump(mode="json")
        snapshot = foundation["snapshot"]
        snapshot["snapshot_schema_version"] = "engine-snapshot/20"
        pc, npc = snapshot["character_states"]
        pc.update(
            class_slug="wizard",
            classes={"wizard": 5},
            character_level=5,
            subclass_slug="evoker",
            granted_features=features,
            intelligence=18,
            spellcasting_ability="int",
            spell_slots=slots,
            custom_counters={"feature_use:arcane-recovery": {"spent": 0}},
            save_proficiencies=sorted(proficiency.saves),
            weapon_proficiencies=sorted(proficiency.weapons),
            carried_item_slugs=[component],
            weapon_in_hands=None,
            weapon_grip="none",
            other_hand_occupied=False,
            ac=10 + (pc["dexterity"] - 10) // 2,
            proficiency_bonus_override=None,
            attack_bonus=None,
            stealth_disadvantage=False,
        )
        pc.pop("spells_known", None)
        npc.update(creature_type="humanoid", granted_features=[])
        npc.pop("spells_known", None)
        caster_id = pc["entity_id"]
        snapshot["inventory_state"]["entries"] = [
            {
                "instance_id": pouch_id,
                "owner_id": caster_id,
                "item_slug": component,
                "quantity": 1,
                "charges_remaining_per_unit": 0,
                "accessible": True,
            }
        ]
        snapshot["resource_state"] = {
            "pools": [
                {
                    "kind": "spell_slot",
                    "owner_id": caster_id,
                    "pool_id": f"spell:{level}",
                    "current": capacity,
                    "maximum": capacity,
                    "level": level,
                }
                for level, capacity in slots.items()
            ]
            + [
                {
                    "kind": "feature_uses",
                    "owner_id": caster_id,
                    "pool_id": "arcane-recovery",
                    "feature_slug": "arcane-recovery",
                    "current": 1,
                    "maximum": 1,
                }
            ]
        }
        snapshot["casting_state"] = {
            "actors": [
                {
                    "actor_id": caster_id,
                    "verbal_available": True,
                    "sources": [
                        {
                            "source_id": "class:wizard",
                            "class_slug": "wizard",
                            "ability": "int",
                            "spells": [
                                {
                                    "spell_id": "haste",
                                    "prepared_order": 0,
                                    "material": {
                                        "inventory_instance_id": pouch_id,
                                        "available": True,
                                    },
                                }
                            ],
                        }
                    ],
                }
            ]
        }
        if hasattr(request, "param"):
            pc.update(hp_current=30, hp_max=30)
        if armed:
            npc.update(
                carried_item_slugs=["rapier"],
                weapon_in_hands="rapier",
                weapon_grip="one_handed",
                held_weapon_instance_id=HASTE_WEAPON,
            )
            snapshot["inventory_state"]["entries"].append(
                {
                    "instance_id": HASTE_WEAPON,
                    "owner_id": NPC,
                    "item_slug": "rapier",
                    "quantity": 1,
                    "charges_remaining_per_unit": 0,
                    "accessible": True,
                }
            )
        snapshot["casting_state"]["actors"][0]["sources"][0]["spells"].append(
            {"spell_id": "fire-bolt", "prepared_order": 1, "material": None}
        )
    package = _validate(data)
    db = tmp_path / "haste.sqlite"
    with StateMachine(db, dnd_loader=assets) as sm:
        sid = create(sm, package, context)
        assert initialize(sm, sid, package, context).status == "committed"
        yield sm, sid, package, assets, db


def _actor(snapshot, actor_id):
    """Find the participant's fixed character state."""
    return next(actor for actor in snapshot.character_states if actor.entity_id == actor_id)


def _active_actor(snapshot):
    """Read the actor whose natural initiative turn is currently open."""
    combat = snapshot.combat_state
    return combat.initiative_ids[combat.current_turn_index]


def _cast_command(sid, before, caster, target_id):
    """Pin a combat Haste command to the current world version."""
    return TypedCommand(
        sid,
        "haste.cast",
        caster,
        "combat.intent",
        CombatIntentPayload(
            intent_type="cast_spell",
            spell_id="haste",
            target_id=target_id,
            willing_target_ids=(target_id,),
            slot_level=3,
            spell_source_id="class:wizard",
        ),
        before.world_version,
    )


def _cast(sm, sid, package, context, *, target_id=None):
    """Cast Haste on the selected willing target and return the committed snapshot."""
    before = sm.read_combat_snapshot(sid, package, context=context)
    caster = sm.read_session(sid, package, context=context).pc_actor_id
    target_id = target_id or caster
    assert _active_actor(before) == caster
    assert _actor(before, caster).spell_slots[3] == 2
    command = _cast_command(sid, before, caster, target_id)
    receipt = sm.submit_command(command, package, context=context)
    assert receipt.status == "committed", receipt
    after = sm.read_combat_snapshot(sid, package, context=context)
    (hasted,) = after.effect_states
    assert (hasted.id, hasted.name, hasted.target_id) == ("effect:hasted", "Hasted", target_id)
    assert after.combat_state.concentration_chain == {
        caster: [(target_id, hasted.id, hasted.origin)]
    }
    assert _actor(after, caster).spell_slots == {1: 4, 2: 3, 3: 1}
    assert sm.read_character_ac(sid, target_id, package, context=context).effects == 2
    assert sm.submit_command(command, package, context=context) == receipt
    assert sm.read_combat_snapshot(sid, package, context=context) == after
    return command, after


@pytest.mark.parametrize(
    ("operation_type", "keep_count"),
    [
        pytest.param(delta.HasteGraphCreate, 0, id="missing-graph"),
        pytest.param(delta.HasteGraphCreate, 2, id="duplicate-graph"),
        pytest.param(delta.ResourceUpdate, 0, id="missing-payment"),
        pytest.param(delta.SlotSpendLedgerUpdate, 0, id="missing-ledger"),
    ],
)
def test_haste_cast_rejects_incomplete_or_duplicate_creation(
    haste_combat, context, monkeypatch, operation_type, keep_count
):
    """Reject a typed cast with missing or repeated guarded operations before any writes."""
    sm, sid, package, assets, db = haste_combat
    before = sm.read_combat_snapshot(sid, package, context=context)
    caster = sm.read_session(sid, package, context=context).pc_actor_id
    command = _cast_command(sid, before, caster, caster)
    rng = sm.read_rng_context(sid, package, context=context)
    events = sm.read_events(sid, package, context=context)
    evaluate = sm._rules._evaluate_dnd

    async def forge(request):
        """Change one guarded operation's count in the real evaluator's result."""
        result = await evaluate(request)
        assert result.status == "accepted"
        operations = result.state_delta.operations
        (operation,) = (op for op in operations if type(op) is operation_type)
        index = operations.index(operation)
        changed = (*operations[:index], *((operation,) * keep_count), *operations[index + 1 :])
        forged = result.model_copy(
            update={"state_delta": result.state_delta.model_copy(update={"operations": changed})}
        )
        forged = type(result).model_validate_json(forged.model_dump_json())
        forged.verify_request(request)
        return forged

    with monkeypatch.context() as patch:
        patch.setattr(sm._rules, "_evaluate_dnd", forge)
        with pytest.raises(StateMachineError) as failure:
            sm.submit_command(command, package, context=context)
    assert failure.value.code == "invalid_rule_result"
    assert sm.read_combat_snapshot(sid, package, context=context) == before
    assert sm.read_rng_context(sid, package, context=context) == rng
    assert sm.read_events(sid, package, context=context) == events
    assert _effect_counts(sm, sid) == (0, 0)
    assert sm.get_command_receipt(sid, command.command_id, package, context=context) is None
    with StateMachine(db, dnd_loader=assets) as reopened:
        assert reopened.read_combat_snapshot(sid, package, context=context) == before

    assert _cast(sm, sid, package, context)[0] == command


def _pass(sm, sid, package, context, before, command_id, actor_id):
    """Advance the current actor through one public Pass and return the committed snapshot."""
    command = pass_command(sid, before, command_id)
    assert command.actor_id == actor_id
    receipt = sm.submit_command(command, package, context=context)
    assert receipt.status == "committed", receipt
    return sm.read_combat_snapshot(sid, package, context=context)


def _lethargy(snapshot, target_id):
    """Check the standalone follow-up and its sourced Incapacitated condition."""
    (effect,) = snapshot.effect_states
    assert (effect.id, effect.name, effect.target_id) == ("effect:lethargy", "Lethargy", target_id)
    assert not snapshot.combat_state.concentration_chain
    assert not snapshot.combat_state.concentration_rounds_remaining
    (condition,) = _actor(snapshot, target_id).conditions
    assert (condition.condition, condition.source_effect_id) == (
        "incapacitated",
        effect.id,
    )
    return effect


def _command_engine_events(events, command_id):
    """Read the command's engine events in committed order."""
    return [
        event.payload["engine_event"]
        for event in events
        if event.source_command_id == command_id and "engine_event" in event.payload
    ]


def _turn_phases(events):
    """Read actual actor phases, excluding Round markers."""
    return [
        (event["actor_id"], event["phase"])
        for event in events
        if event["type"] == "turn_phase" and event["actor_id"] is not None
    ]


def _assert_next_turn_expiry(sm, sid, package, context, before, target_id, intervening_id):
    """Pass into Lethargy, whose target starts and automatically ends a real turn."""
    lethargy = _lethargy(before, target_id)
    rng = sm.read_rng_context(sid, package, context=context)
    tick = sm.world_time.read(sid, package, context=context).game_tick
    command_id = "haste.pass.intervening"
    ended = _pass(sm, sid, package, context, before, command_id, intervening_id)
    assert _active_actor(ended) == intervening_id
    assert ended.combat_state.turn_serial == before.combat_state.turn_serial + 2
    assert ended.combat_state.last_ended_turn[1] == target_id
    assert ended.effect_states == ()
    assert _actor(ended, target_id).conditions == []
    assert ended.resource_state == before.resource_state
    assert _effect_counts(sm, sid) == (0, 0)
    assert sm.read_rng_context(sid, package, context=context) == rng
    assert sm.world_time.read(sid, package, context=context).game_tick == tick + 6
    events = _command_engine_events(sm.read_events(sid, package, context=context), command_id)
    assert _turn_phases(events) == [
        (intervening_id, "turn_end"),
        (target_id, "turn_start"),
        (target_id, "turn_end"),
        (intervening_id, "turn_start"),
    ]
    assert [event for event in events if event["type"] == "effect_expired"] == [
        {
            "type": "effect_expired",
            "effect_id": lethargy.id,
            "origin": lethargy.origin,
            "target_id": target_id,
            "reason": "duration",
        }
    ]


@pytest.mark.parametrize("haste_combat", [(4, True)], indirect=True)
def test_haste_grant_funds_exactly_one_attack_after_the_ordinary_attack(haste_combat, context):
    """Spend only the explicit grant and keep unauthorized requests draw-free."""
    sm, sid, package, _, _ = haste_combat
    cast, opening = _cast(sm, sid, package, context, target_id=NPC)
    caster = cast.actor_id
    if _active_actor(opening) == caster:
        opening = _pass(sm, sid, package, context, opening, "haste.grant.opening", caster)
    (hasted,) = opening.effect_states
    grant = (hasted.id, hasted.origin)
    attack = replace(
        cast,
        command_id="haste.grant.ordinary",
        actor_id=NPC,
        payload=CombatIntentPayload(
            intent_type="attack", target_id=caster, weapon_instance_id=HASTE_WEAPON
        ),
        expected_world_version=opening.world_version,
    )
    receipt = sm.submit_command(attack, package, context=context)
    assert receipt.status == "committed", receipt
    after = sm.read_combat_snapshot(sid, package, context=context)
    before_grant = _actor(after, NPC)
    assert _active_actor(after) == NPC
    assert not before_grant.action_available and before_grant.attack_rolls_made_this_turn == 1
    assert not before_grant.action_grants_spent
    granted = replace(
        attack,
        command_id="haste.grant.single",
        payload=attack.payload.model_copy(update={"action_grant": grant}),
        expected_world_version=after.world_version,
    )
    receipt = sm.submit_command(granted, package, context=context)
    assert receipt.status == "committed", receipt
    spent = sm.read_combat_snapshot(sid, package, context=context)
    assert _active_actor(spent) == NPC
    after_grant = _actor(spent, NPC)
    assert after_grant.action_grants_spent == (grant,)
    assert after_grant.attack_rolls_made_this_turn == 2
    assert after_grant.action_available == before_grant.action_available
    assert after_grant.attacks_remaining == before_grant.attacks_remaining
    assert after_grant.attack_action_attacks_made == before_grant.attack_action_attacks_made
    assert spent.resource_state == after.resource_state
    rng = sm.read_rng_context(sid, package, context=context)
    repeat = replace(
        granted, command_id="haste.grant.spent", expected_world_version=spent.world_version
    )
    denied = sm.submit_command(repeat, package, context=context)
    assert denied.status == "rejected", denied
    assert sm.read_combat_snapshot(sid, package, context=context) == spent
    assert sm.read_rng_context(sid, package, context=context) == rng
    assert sm.submit_command(granted, package, context=context) == receipt
    next_caster = _pass(sm, sid, package, context, spent, "haste.grant.end", NPC)
    next_npc = _pass(sm, sid, package, context, next_caster, "haste.grant.reset", caster)
    assert not _actor(next_npc, NPC).action_grants_spent


@pytest.mark.parametrize(
    ("haste_combat", "aim", "ward"),
    [
        ((4, True), "occupied", None),
        ((4, True), "empty", None),
        ((1, True), "occupied", "target"),
        ((4, True), "empty", "unrelated"),
    ],
    indirect=["haste_combat"],
)
def test_haste_grant_position_attack_uses_its_funding(haste_combat, context, aim, ward):
    """A live Haste grant funds either position aim without spending another action."""
    sm, sid, package, _, _ = haste_combat
    cast, opening = _cast(sm, sid, package, context, target_id=NPC)
    caster = cast.actor_id
    if _active_actor(opening) == caster:
        opening = _pass(sm, sid, package, context, opening, "haste.cell.opening", caster)
    (hasted,) = opening.effect_states
    grant = (hasted.id, hasted.origin)
    ordinary = replace(
        cast,
        command_id="haste.cell.ordinary",
        actor_id=NPC,
        payload=CombatIntentPayload(
            intent_type="attack", target_id=caster, weapon_instance_id=HASTE_WEAPON
        ),
        expected_world_version=opening.world_version,
    )
    assert sm.submit_command(ordinary, package, context=context).status == "committed"
    before = sm.read_combat_snapshot(sid, package, context=context)
    if ward is not None:
        ward_target = caster if ward == "target" else NPC
        applied = sanctuary_application(
            combatant(_actor(before, ward_target)), ward_target, "int", sm._rules.loader
        )
        with sm._transaction(write=True):
            sm._characters.effects.add_effect(sid, applied.model_dump(mode="json"))
        before = sm.read_combat_snapshot(sid, package, context=context)
    target_cell = before.combat_state.actor_zone[caster] if aim == "occupied" else "1,1"
    if aim == "empty":
        assert target_cell not in before.combat_state.actor_zone.values()
    actor_before = _actor(before, NPC)
    rng_before = sm.read_rng_context(sid, package, context=context)
    command = replace(
        ordinary,
        command_id=f"haste.cell.{aim}",
        payload=ordinary.payload.model_copy(
            update={"target_id": None, "target_cell": target_cell, "action_grant": grant}
        ),
        expected_world_version=before.world_version,
    )
    preview = sm.query_action_availability(sid, NPC, command.payload, package, context=context)
    assert preview.status == "available", preview
    assert sm.read_combat_snapshot(sid, package, context=context) == before
    assert sm.read_rng_context(sid, package, context=context) == rng_before
    receipt = sm.submit_command(command, package, context=context)
    assert receipt.status == "committed", receipt
    after = sm.read_combat_snapshot(sid, package, context=context)
    actor_after = _actor(after, NPC)
    assert actor_after.action_grants_spent == (grant,)
    assert actor_after.action_available == actor_before.action_available
    assert actor_after.attacks_remaining == actor_before.attacks_remaining
    assert actor_after.attack_action_attacks_made == actor_before.attack_action_attacks_made
    assert actor_after.attack_rolls_made_this_turn == actor_before.attack_rolls_made_this_turn + (
        aim == "occupied"
    )
    assert (sm.read_rng_context(sid, package, context=context) != rng_before) == (aim == "occupied")
    rolls = sm.get_command_rolls(sid, command.command_id, package, context=context)["rolls"]
    assert [roll["type"] for roll in rolls] == (
        ["save_rolled", "attack_rolled"]
        if ward == "target"
        else ["attack_rolled"]
        if aim == "occupied"
        else []
    )
    if aim == "empty":
        assert not rolls
    assert sm.submit_command(command, package, context=context) == receipt
    assert sm.read_combat_snapshot(sid, package, context=context) == after


@pytest.mark.parametrize("haste_combat", [(4, True)], indirect=True)
def test_haste_grant_position_rejects_invalid_aim_and_grant_without_drawing(haste_combat, context):
    """Reject invalid positions and unowned funding before RNG or a state write."""
    sm, sid, package, _, _ = haste_combat
    cast, opening = _cast(sm, sid, package, context, target_id=NPC)
    caster = cast.actor_id
    if _active_actor(opening) == caster:
        opening = _pass(sm, sid, package, context, opening, "haste.cell.bad.opening", caster)
    (hasted,) = opening.effect_states
    grant = (hasted.id, hasted.origin)
    ordinary = replace(
        cast,
        command_id="haste.cell.bad.ordinary",
        actor_id=NPC,
        payload=CombatIntentPayload(
            intent_type="attack", target_id=caster, weapon_instance_id=HASTE_WEAPON
        ),
        expected_world_version=opening.world_version,
    )
    assert sm.submit_command(ordinary, package, context=context).status == "committed"
    before = sm.read_combat_snapshot(sid, package, context=context)
    rng_before = sm.read_rng_context(sid, package, context=context)
    for name, cell, selected_grant in (
        ("outside", "100,100", grant),
        ("forged", "1,1", (hasted.id, "forged-origin")),
        ("missing", "1,1", None),
    ):
        command = replace(
            ordinary,
            command_id=f"haste.cell.bad.{name}",
            payload=ordinary.payload.model_copy(
                update={
                    "target_id": None,
                    "target_cell": cell,
                    "action_grant": selected_grant,
                }
            ),
            expected_world_version=before.world_version,
        )
        receipt = sm.submit_command(command, package, context=context)
        assert receipt.status == "rejected", (name, receipt)
        assert sm.read_combat_snapshot(sid, package, context=context) == before
        assert sm.read_rng_context(sid, package, context=context) == rng_before
        assert (
            sm.get_command_rolls(sid, command.command_id, package, context=context)["rolls"] == []
        )


@pytest.mark.parametrize("haste_combat", [(4, True)], indirect=True)
def test_haste_empty_position_rejects_extra_adoption_delta(haste_combat, context, monkeypatch):
    """A forged empty miss cannot add another state change to its Haste payment."""
    from trpg_state_machine import rule_execution

    sm, sid, package, _, _ = haste_combat
    cast, opening = _cast(sm, sid, package, context, target_id=NPC)
    caster = cast.actor_id
    if _active_actor(opening) == caster:
        opening = _pass(sm, sid, package, context, opening, "haste.cell.forge.opening", caster)
    (hasted,) = opening.effect_states
    ordinary = replace(
        cast,
        command_id="haste.cell.forge.ordinary",
        actor_id=NPC,
        payload=CombatIntentPayload(
            intent_type="attack", target_id=caster, weapon_instance_id=HASTE_WEAPON
        ),
        expected_world_version=opening.world_version,
    )
    assert sm.submit_command(ordinary, package, context=context).status == "committed"
    before = sm.read_combat_snapshot(sid, package, context=context)
    rng_before = sm.read_rng_context(sid, package, context=context)
    command = replace(
        ordinary,
        command_id="haste.cell.forge.extra",
        payload=ordinary.payload.model_copy(
            update={
                "target_id": None,
                "target_cell": "1,1",
                "action_grant": (hasted.id, hasted.origin),
            }
        ),
        expected_world_version=before.world_version,
    )
    evaluate = rule_execution.evaluate_attack_with_gate

    async def forge(request, *, loader, after_gate):
        evaluated = await evaluate(request, loader=loader, after_gate=after_gate)
        admitted, result = evaluated
        assert result.status == "accepted"
        (payment,) = result.state_delta.operations
        assert type(payment) is delta.ActionBudgetUpdate
        extra = result.state_delta.model_copy(update={"operations": (payment, payment)})
        return admitted, result.model_copy(update={"state_delta": extra})

    with monkeypatch.context() as patch:
        patch.setattr(rule_execution, "evaluate_attack_with_gate", forge)
        with pytest.raises(StateMachineError, match="Empty Haste aim differs") as failure:
            sm.submit_command(command, package, context=context)
    assert failure.value.code == "invalid_rule_result"
    assert sm.read_combat_snapshot(sid, package, context=context) == before
    assert sm.read_rng_context(sid, package, context=context) == rng_before
    assert sm.get_command_receipt(sid, command.command_id, package, context=context) is None


@pytest.mark.parametrize(
    ("haste_combat", "expected_gate"),
    [((1, True), "committed"), ((4, True), "pending_choice")],
    indirect=["haste_combat"],
)
def test_haste_extra_attack_with_bound_ward_preserves_grant(haste_combat, expected_gate, context):
    """The public extra attack can pay its Haste grant through a prehit Ward."""
    sm, sid, package, _, _ = haste_combat
    cast, opening = _cast(sm, sid, package, context, target_id=NPC)
    caster = cast.actor_id
    if _active_actor(opening) == caster:
        opening = _pass(sm, sid, package, context, opening, "haste.ward.opening", caster)
    (hasted,) = opening.effect_states
    grant = (hasted.id, hasted.origin)
    attack = replace(
        cast,
        command_id="haste.ward.ordinary",
        actor_id=NPC,
        payload=CombatIntentPayload(
            intent_type="attack", target_id=caster, weapon_instance_id=HASTE_WEAPON
        ),
        expected_world_version=opening.world_version,
    )
    ordinary = sm.submit_command(attack, package, context=context)
    assert ordinary.status == "committed", ordinary
    before = sm.read_combat_snapshot(sid, package, context=context)
    ward = sanctuary_application(combatant(_actor(before, caster)), caster, "int", sm._rules.loader)
    with sm._transaction(write=True):
        sm._characters.effects.add_effect(sid, ward.model_dump(mode="json"))
    fixed = sm.read_combat_snapshot(sid, package, context=context)
    granted = replace(
        attack,
        command_id="haste.ward.granted",
        payload=attack.payload.model_copy(update={"action_grant": grant}),
        expected_world_version=fixed.world_version,
    )
    rng_before = sm.read_rng_context(sid, package, context=context)
    result = sm.submit_command(granted, package, context=context)
    assert result.status == expected_gate, result
    if result.status == "pending_choice":
        assert sm.read_combat_snapshot(sid, package, context=context) == fixed
        assert sm.read_rng_context(sid, package, context=context) == rng_before
        reply = TypedCommand(
            sid,
            "haste.ward.forgo",
            NPC,
            "choice.respond",
            ChoiceRespondOperationPayload(granted.command_id, "forgo"),
            fixed.world_version,
        )
        result = sm.submit_command(reply, package, context=context)
    assert result.status == "committed", result
    assert sm.read_rng_context(sid, package, context=context) != rng_before
    rolls = sm.get_command_rolls(sid, granted.command_id, package, context=context)["rolls"]
    assert [roll["type"] for roll in rolls] == (
        ["save_rolled", "attack_rolled"] if expected_gate == "committed" else ["save_rolled"]
    )
    after = sm.read_combat_snapshot(sid, package, context=context)
    assert grant in _actor(after, NPC).action_grants_spent


def test_haste_grant_cannot_fund_magic(haste_combat, context):
    """Try to pay for a prepared cantrip with the caster's own active Haste grant."""
    sm, sid, package, _, _ = haste_combat
    cast, before = _cast(sm, sid, package, context)
    if _active_actor(before) == NPC:
        before = _pass(sm, sid, package, context, before, "haste.magic.opening", NPC)
    (hasted,) = before.effect_states
    rng = sm.read_rng_context(sid, package, context=context)
    magic = replace(
        cast,
        command_id="haste.grant.magic",
        payload=CombatIntentPayload(
            intent_type="cast_spell",
            target_id=NPC,
            spell_id="fire-bolt",
            spell_source_id="class:wizard",
            action_grant=(hasted.id, hasted.origin),
        ),
        expected_world_version=before.world_version,
    )
    assert sm.submit_command(magic, package, context=context).status in {"rejected", "unsupported"}
    assert sm.read_combat_snapshot(sid, package, context=context) == before
    assert sm.read_rng_context(sid, package, context=context) == rng


@pytest.mark.parametrize(
    ("haste_combat", "success"),
    [((27, False), False), ((6, False), True)],
    indirect=["haste_combat"],
)
def test_haste_damage_checks_concentration_and_commits_follow_up_atomically(
    haste_combat, context, success
):
    """Exercise both save outcomes and roll back HP, effect and RNG after failure."""
    sm, sid, package, assets, db = haste_combat
    cast, before = _cast(sm, sid, package, context)
    caster = cast.actor_id
    if _active_actor(before) == caster:
        before = _pass(sm, sid, package, context, before, "haste.damage.opening", caster)
    command = hold_attack_command(sid, caster, before.world_version, command_id="haste.damage")
    rng = sm.read_rng_context(sid, package, context=context)
    initial_events = sm.read_events(sid, package, context=context)
    if not success:
        sm._conn.execute(
            "CREATE TEMP TRIGGER fail_haste_damage BEFORE INSERT ON command_receipts "
            "WHEN NEW.command_id='haste.damage' AND "
            "NOT EXISTS(SELECT 1 FROM effect_concentrations WHERE session_id=NEW.session_id) AND "
            "EXISTS(SELECT 1 FROM ongoing_effects WHERE session_id=NEW.session_id "
            "AND effect_id='effect:lethargy' AND concentration_id IS NULL) "
            "BEGIN SELECT RAISE(ABORT,'injected Haste damage receipt failure'); END"
        )
        with pytest.raises(StateMachineError) as failure:
            sm.submit_command(command, package, context=context)
        assert failure.value.code == "storage_error"
        assert str(failure.value.__cause__) == "injected Haste damage receipt failure"
        assert sm.read_combat_snapshot(sid, package, context=context) == before
        assert sm.read_rng_context(sid, package, context=context) == rng
        assert sm.read_events(sid, package, context=context) == initial_events
        assert sm.get_command_receipt(sid, command.command_id, package, context=context) is None
        with StateMachine(db, dnd_loader=assets) as reopened:
            assert reopened.read_combat_snapshot(sid, package, context=context) == before
        sm._conn.execute("DROP TRIGGER fail_haste_damage")

    receipt = sm.submit_command(command, package, context=context)
    assert receipt.status == "committed", receipt
    after = sm.read_combat_snapshot(sid, package, context=context)
    assert 0 < _actor(after, caster).hp_current < _actor(before, caster).hp_current
    assert after.resource_state == before.resource_state
    assert sm.read_rng_context(sid, package, context=context) != rng
    assert sm.submit_command(command, package, context=context) == receipt
    if success:
        assert after.effect_states == before.effect_states
        assert after.combat_state.concentration_chain == before.combat_state.concentration_chain
    else:
        _lethargy(after, caster)
        assert _actor(after, caster).movement_remaining == 0
        assert sm.read_character_ac(sid, caster, package, context=context).effects == 0
        assert _effect_counts(sm, sid) == (0, 1)
        _assert_next_turn_expiry(sm, sid, package, context, after, caster, NPC)


def test_haste_duration_ends_on_target_turn_and_lethargy_uses_the_following_turn(
    haste_combat, context
):
    """Let Haste run its duration and keep Lethargy through the next target TurnEnd."""
    sm, sid, package, _, _ = haste_combat
    cast, snapshot = _cast(sm, sid, package, context)
    caster = cast.actor_id
    cast_completed_turn = _active_actor(snapshot) == NPC
    if cast_completed_turn:
        snapshot = _pass(sm, sid, package, context, snapshot, "haste.pass.opening", NPC)

    remaining = snapshot.combat_state.concentration_rounds_remaining[caster]
    assert remaining == (9 if cast_completed_turn else 10)
    for turn in range(remaining):
        assert snapshot.combat_state.concentration_rounds_remaining[caster] == remaining - turn
        (effect,) = snapshot.effect_states
        assert effect.id == "effect:hasted"
        snapshot = _pass(sm, sid, package, context, snapshot, f"haste.pass.caster.{turn}", caster)
        if turn + 1 < remaining:
            snapshot = _pass(sm, sid, package, context, snapshot, f"haste.pass.npc.{turn}", NPC)

    _assert_next_turn_expiry(sm, sid, package, context, snapshot, caster, NPC)


def test_haste_duration_applies_and_expires_follow_up_within_one_pass(
    haste_combat, context, monkeypatch
):
    """An adjacent target skips its own real turn, consuming the new child before handoff."""
    sm, sid, package, assets, db = haste_combat
    cast, before = _cast(sm, sid, package, context, target_id=NPC)
    caster = cast.actor_id
    remaining = before.combat_state.concentration_rounds_remaining[caster]
    for _ in range(2 * remaining):
        if before.combat_state.concentration_rounds_remaining[caster] == 1 and (
            _active_actor(before) == caster
        ):
            break
        serial = before.combat_state.turn_serial
        before = _pass(
            sm, sid, package, context, before, f"haste.duration.{serial}", _active_actor(before)
        )
    assert before.combat_state.concentration_rounds_remaining[caster] == 1
    assert _active_actor(before) == caster

    (haste,) = before.effect_states
    (lethargy,) = haste.end_effects
    command = pass_command(sid, before, "haste.duration.transient")
    rng = sm.read_rng_context(sid, package, context=context)
    tick = sm.world_time.read(sid, package, context=context).game_tick
    initial_events = sm.read_events(sid, package, context=context)
    evaluate = evaluation_turn.evaluate_turn_phase
    created = []

    def omit_child_expiry(snapshot, **kwargs):
        """Drop the actual child's End edit after retaining its earlier creation."""
        result = evaluate(snapshot, **kwargs)
        evaluation = result.evaluation
        assert evaluation["status"] == "accepted", evaluation["error"]
        state_delta = evaluation["state_delta"]
        operations = state_delta.operations
        creates = [op for op in operations if type(op) is delta.EffectFollowUpCreate]
        if creates:
            (child,) = creates
            (parent_end,) = [op for op in operations if type(op) is delta.EffectLifecycleUpdate]
            assert parent_end.identity == child.ended_identity
            assert child.effect == lethargy and child.lineage.statuses == ["incapacitated"]
            clock = child.lifecycle.state
            assert (clock.application.source_id, clock.expiry_actor_id) == (caster, NPC)
            assert (clock.applied_turn_serial, clock.applied_round) == (
                before.combat_state.turn_serial,
                before.combat_state.round_number,
            )
            created.append(child)
            return result
        if not created or kwargs["actor_id"] != NPC or kwargs["phase"] != "turn_end":
            return result
        (child,) = created
        (child_end,) = [
            op
            for op in operations
            if type(op) is delta.EffectLifecycleUpdate and op.identity == child.lifecycle.identity
        ]
        assert child.effect == child_end.expected_effect
        assert child.lifecycle == child_end.expected_lifecycle
        assert child.lineage == child_end.expected_lineage
        return replace(
            result,
            evaluation={
                **evaluation,
                "state_delta": state_delta.model_copy(
                    update={
                        "operations": tuple(op for op in operations if op is not child_end),
                    }
                ),
            },
        )

    with monkeypatch.context() as patch:
        patch.setattr(evaluation_turn, "evaluate_turn_phase", omit_child_expiry)
        with pytest.raises(StateMachineError) as failure:
            sm.submit_command(command, package, context=context)
    assert failure.value.code == "invalid_rule_result", failure.value.__cause__
    assert "Turn candidate differs" in str(failure.value)
    pending_end = sm.read_combat_snapshot(sid, package, context=context)
    assert _active_actor(pending_end) == NPC
    assert pending_end.combat_state.turn_serial == before.combat_state.turn_serial + 1
    assert pending_end.combat_state.last_ended_turn == (before.combat_state.round_number, caster)
    assert _lethargy(pending_end, NPC) == lethargy
    assert _effect_counts(sm, sid) == (0, 1)
    assert sm.read_rng_context(sid, package, context=context) == rng
    assert sm.world_time.read(sid, package, context=context).game_tick == tick
    before_expiry_events = sm.read_events(sid, package, context=context)
    assert before_expiry_events[: len(initial_events)] == initial_events
    assert _turn_phases(_command_engine_events(before_expiry_events, command.command_id)) == [
        (caster, "turn_end"),
        (NPC, "turn_start"),
    ]
    assert sm.get_command_receipt(sid, command.command_id, package, context=context) is None

    sm._conn.execute(
        "CREATE TEMP TRIGGER fail_transient_haste BEFORE INSERT ON command_receipts "
        "WHEN NEW.command_id='haste.duration.transient' AND "
        "NOT EXISTS(SELECT 1 FROM ongoing_effects WHERE session_id=NEW.session_id) AND "
        "NOT EXISTS(SELECT 1 FROM effect_concentrations WHERE session_id=NEW.session_id) "
        "BEGIN SELECT RAISE(ABORT,'injected transient Haste receipt failure'); END"
    )
    with pytest.raises(StateMachineError) as failure:
        sm.submit_command(command, package, context=context)
    assert failure.value.code == "storage_error"
    assert str(failure.value.__cause__) == "injected transient Haste receipt failure"
    pending_start = sm.read_combat_snapshot(sid, package, context=context)
    assert _active_actor(pending_start) == caster
    assert pending_start.combat_state.last_ended_turn == (before.combat_state.round_number, NPC)
    assert pending_start.combat_state.turn_serial == before.combat_state.turn_serial + 2
    assert pending_start.combat_state.round_number == before.combat_state.round_number + 1
    assert pending_start.effect_states == ()
    assert _actor(pending_start, NPC).conditions == []
    assert sm.read_rng_context(sid, package, context=context) == rng
    assert sm.world_time.read(sid, package, context=context).game_tick == tick + 6
    before_start_events = sm.read_events(sid, package, context=context)
    assert before_start_events[: len(before_expiry_events)] == before_expiry_events
    assert _turn_phases(_command_engine_events(before_start_events, command.command_id)) == [
        (caster, "turn_end"),
        (NPC, "turn_start"),
        (NPC, "turn_end"),
    ]
    assert _effect_counts(sm, sid) == (0, 0)
    assert sm.get_command_receipt(sid, command.command_id, package, context=context) is None
    with StateMachine(db, dnd_loader=assets) as reopened:
        assert reopened.read_combat_snapshot(sid, package, context=context) == pending_start
    sm._conn.execute("DROP TRIGGER fail_transient_haste")

    receipt = sm.submit_command(command, package, context=context)
    assert receipt.status == "committed", receipt
    committed_events = sm.read_events(sid, package, context=context)
    assert committed_events[: len(before_start_events)] == before_start_events
    recorded = [
        event for event in committed_events if event.source_command_id == command.command_id
    ]
    assert tuple(event.event_seq for event in recorded) == receipt.event_seqs
    events = [
        event.payload["engine_event"] for event in recorded if "engine_event" in event.payload
    ]
    phases = [
        (i, event["actor_id"], event["phase"])
        for i, event in enumerate(events)
        if event["type"] == "turn_phase" and event["actor_id"] is not None
    ]
    assert [(actor, phase) for _, actor, phase in phases] == [
        (caster, "turn_end"),
        (NPC, "turn_start"),
        (NPC, "turn_end"),
        (caster, "turn_start"),
    ]
    caster_end, child_start, child_end, caster_start = [i for i, _, _ in phases]
    parent_payload = events[caster_end + 1 : child_start]
    assert [event["type"] for event in parent_payload[:4]] == [
        "concentration_dropped",
        "effect_expired",
        "effect_applied",
        "condition_applied",
    ]
    assert parent_payload[1]["origin"] == haste.origin
    assert parent_payload[2]["effect"]["origin"] == lethargy.origin
    assert parent_payload[3]["target_id"] == NPC
    assert parent_payload[3]["condition"] == "incapacitated"
    expiry, condition_removed = events[child_end + 1 : child_end + 3]
    assert expiry == {
        "type": "effect_expired",
        "effect_id": lethargy.id,
        "origin": lethargy.origin,
        "target_id": NPC,
        "reason": "duration",
    }
    assert condition_removed == {
        "type": "condition_removed",
        "target_id": NPC,
        "condition": "incapacitated",
        "all_sources": False,
    }
    assert child_start < child_end < caster_start

    after = sm.read_combat_snapshot(sid, package, context=context)
    assert _active_actor(after) == caster
    assert after.combat_state.turn_serial == before.combat_state.turn_serial + 2
    assert after.combat_state.round_number == before.combat_state.round_number + 1
    assert not after.effect_states and not after.combat_state.effect_lifecycles
    assert not after.combat_state.conditions_by_effect
    assert not after.combat_state.concentration_chain
    assert _effect_counts(sm, sid) == (0, 0)
    assert _actor(after, NPC).conditions == []
    assert _actor(after, caster).action_available
    assert _actor(after, caster).movement_remaining == _actor(after, caster).base_speed
    assert _actor(after, caster).attacks_remaining == 1
    assert after.resource_state == before.resource_state
    assert sm.read_rng_context(sid, package, context=context) == rng
    assert sm.world_time.read(sid, package, context=context).game_tick == tick + 6
    assert sm.submit_command(command, package, context=context) == receipt
    with StateMachine(db, dnd_loader=assets) as reopened:
        assert reopened.read_combat_snapshot(sid, package, context=context) == after
        assert reopened.submit_command(command, package, context=context) == receipt


def _prepare_drop(sm, sid, package, context, *, target_id=None):
    """Start the affected target's turn and pin its caster's release command."""
    cast, before = _cast(sm, sid, package, context, target_id=target_id)
    target_id = target_id or cast.actor_id
    active = _active_actor(before)
    if active != target_id:
        before = _pass(sm, sid, package, context, before, "haste.pass.opening", active)
    assert _active_actor(before) == target_id
    command = replace(
        cast,
        command_id="haste.drop",
        payload=CombatIntentPayload(intent_type="drop_concentration"),
        expected_world_version=before.world_version,
    )
    return command, before


def test_haste_drop_follow_up_survives_later_receipt_failure_and_replays(haste_combat, context):
    """Keep the committed effect replacement when a later phase cannot write the receipt."""
    sm, sid, package, assets, db = haste_combat
    command, before = _prepare_drop(sm, sid, package, context)
    caster = command.actor_id
    rng = sm.read_rng_context(sid, package, context=context)
    events = sm.read_events(sid, package, context=context)
    tick = sm.world_time.read(sid, package, context=context).game_tick
    assert _effect_counts(sm, sid) == (1, 1)
    sm._conn.execute(
        "CREATE TEMP TRIGGER fail_haste_drop BEFORE INSERT ON command_receipts "
        "WHEN NEW.command_id='haste.drop' AND "
        "NOT EXISTS(SELECT 1 FROM effect_concentrations WHERE session_id=NEW.session_id) AND "
        "NOT EXISTS(SELECT 1 FROM ongoing_effects "
        "WHERE session_id=NEW.session_id AND effect_id='effect:hasted') AND "
        "EXISTS(SELECT 1 FROM ongoing_effects WHERE session_id=NEW.session_id "
        "AND effect_id='effect:lethargy' AND concentration_id IS NULL "
        "AND conditions_json IS NOT NULL AND lifecycle_json IS NOT NULL) "
        "BEGIN SELECT RAISE(ABORT,'injected Haste receipt failure'); END"
    )
    with pytest.raises(StateMachineError) as failure:
        sm.submit_command(command, package, context=context)
    assert failure.value.code == "storage_error"
    assert str(failure.value.__cause__) == "injected Haste receipt failure"
    pending = sm.read_combat_snapshot(sid, package, context=context)
    lethargy = _lethargy(pending, caster)
    assert _effect_counts(sm, sid) == (0, 1)
    assert pending.combat_state.last_ended_turn == (before.combat_state.round_number, caster)
    assert pending.combat_state.turn_serial == before.combat_state.turn_serial + 1
    assert _active_actor(pending) == NPC
    assert sm.read_rng_context(sid, package, context=context) == rng
    assert sm.world_time.read(sid, package, context=context).game_tick == tick
    pending_events = sm.read_events(sid, package, context=context)
    assert pending_events[: len(events)] == events
    assert _turn_phases(_command_engine_events(pending_events, command.command_id)) == [
        (caster, "turn_end"),
    ]
    assert sm.get_command_receipt(sid, command.command_id, package, context=context) is None
    with StateMachine(db, dnd_loader=assets) as reopened:
        assert reopened.read_combat_snapshot(sid, package, context=context) == pending

    sm._conn.execute("DROP TRIGGER fail_haste_drop")
    receipt = sm.submit_command(command, package, context=context)
    assert receipt.status == "committed", receipt
    after = sm.read_combat_snapshot(sid, package, context=context)
    assert after.world_version == pending.world_version + 1 == receipt.world_version
    assert _active_actor(after) == NPC
    assert _lethargy(after, caster) == lethargy
    assert after.combat_state.turn_serial == pending.combat_state.turn_serial
    committed = sm.read_events(sid, package, context=context)
    assert committed[: len(pending_events)] == pending_events
    assert tuple(event.event_seq for event in committed[len(events) :]) == receipt.event_seqs
    command_events = _command_engine_events(committed, command.command_id)
    assert _turn_phases(command_events) == [(caster, "turn_end"), (NPC, "turn_start")]
    assert sum(event["type"] == "concentration_dropped" for event in command_events) == 1
    assert sum(event["type"] == "effect_applied" for event in command_events) == 1
    assert sum(event["type"] == "effect_expired" for event in command_events) == 1
    assert sm.world_time.read(sid, package, context=context).game_tick == tick
    assert after.resource_state == before.resource_state
    assert sm.read_rng_context(sid, package, context=context) == rng
    assert sm.read_character_ac(sid, caster, package, context=context).effects == 0
    assert _effect_counts(sm, sid) == (0, 1)
    assert before.effect_states[0].id == "effect:hasted"
    assert sm.read_session(sid, package, context=context).character.effects == (
        lethargy.model_dump(mode="json"),
    )
    viewer = GameViewContext(context.principal_id, sid, context.player_id, "player")
    assert sm.get_scene_view(sid, package, context=viewer).own_character.effects == (
        {"id": lethargy.id, "name": lethargy.name},
    )
    with StateMachine(db, dnd_loader=assets) as reopened:
        assert reopened.read_combat_snapshot(sid, package, context=context) == after
        assert reopened.submit_command(command, package, context=context) == receipt
        assert _effect_counts(reopened, sid) == (0, 1)

    assert sm.submit_command(command, package, context=context) == receipt
    _assert_next_turn_expiry(sm, sid, package, context, after, caster, NPC)
    assert sm.get_scene_view(sid, package, context=viewer).own_character.effects == ()


def test_haste_drop_uses_affected_target_turn_when_caster_and_target_differ(haste_combat, context):
    """Keep Lethargy after the target's current turn and across the caster's turn."""
    sm, sid, package, _, _ = haste_combat
    command, before = _prepare_drop(sm, sid, package, context, target_id=NPC)
    caster = command.actor_id
    assert _actor(before, caster).concentration_effect_id == "effect:hasted"
    tick = sm.world_time.read(sid, package, context=context).game_tick
    rng = sm.read_rng_context(sid, package, context=context)
    receipt = sm.submit_command(command, package, context=context)
    assert receipt.status == "committed", receipt
    after = sm.read_combat_snapshot(sid, package, context=context)
    _lethargy(after, NPC)
    assert _active_actor(after) == caster
    assert after.combat_state.last_ended_turn == (before.combat_state.round_number, NPC)
    assert after.combat_state.turn_serial == before.combat_state.turn_serial + 1
    assert sm.world_time.read(sid, package, context=context).game_tick == tick + 6
    assert sm.read_rng_context(sid, package, context=context) == rng
    events = _command_engine_events(
        sm.read_events(sid, package, context=context), command.command_id
    )
    assert _turn_phases(events) == [(NPC, "turn_end"), (caster, "turn_start")]
    assert _actor(after, caster).conditions == []
    assert _actor(after, caster).concentration_effect_id is None

    assert sm.submit_command(command, package, context=context) == receipt
    _assert_next_turn_expiry(sm, sid, package, context, after, NPC, caster)


def test_haste_drop_rejects_follow_up_with_forged_empty_condition_lineage(
    haste_combat, context, monkeypatch
):
    """Reject a shape-valid Lethargy proposal that suppresses Incapacitated."""
    sm, sid, package, assets, db = haste_combat
    command, before = _prepare_drop(sm, sid, package, context)
    assert "incapacitated" not in _actor(before, command.actor_id).condition_immunities
    rng = sm.read_rng_context(sid, package, context=context)
    events = sm.read_events(sid, package, context=context)
    evaluate = sm._rules._evaluate_dnd

    async def forge(request):
        """Keep the real child and clock while omitting all evidence of its condition."""
        result = await evaluate(request)
        assert result.status == "accepted"
        operations = result.state_delta.operations
        (follow_up,) = (op for op in operations if type(op) is delta.EffectFollowUpCreate)
        assert follow_up.lineage.statuses == ["incapacitated"]
        assert sum(type(op) is delta.ConditionsUpdate for op in operations) == 1
        assert sum(isinstance(event, ConditionApplied) for event in result.proposed_events) == 1
        empty = follow_up.lineage.model_copy(update={"statuses": []})
        operations = tuple(
            follow_up.model_copy(update={"lineage": empty}) if op is follow_up else op
            for op in operations
            if type(op) is not delta.ConditionsUpdate
        )
        forged = result.model_copy(
            update={
                "state_delta": result.state_delta.model_copy(update={"operations": operations}),
                "proposed_events": tuple(
                    event
                    for event in result.proposed_events
                    if not isinstance(event, ConditionApplied)
                ),
            }
        )
        forged = type(result).model_validate_json(forged.model_dump_json())
        forged.verify_request(request)
        return forged

    with monkeypatch.context() as patch:
        patch.setattr(sm._rules, "_evaluate_dnd", forge)
        with pytest.raises(StateMachineError, match="Follow-up condition lineage") as failure:
            sm.submit_command(command, package, context=context)
    assert failure.value.code == "invalid_rule_result"
    assert sm.read_combat_snapshot(sid, package, context=context) == before
    assert sm.read_rng_context(sid, package, context=context) == rng
    assert sm.read_events(sid, package, context=context) == events
    assert _effect_counts(sm, sid) == (1, 1)
    assert sm.get_command_receipt(sid, command.command_id, package, context=context) is None
    with StateMachine(db, dnd_loader=assets) as reopened:
        assert reopened.read_combat_snapshot(sid, package, context=context) == before

    assert sm.submit_command(command, package, context=context).status == "committed"
    _lethargy(sm.read_combat_snapshot(sid, package, context=context), command.actor_id)

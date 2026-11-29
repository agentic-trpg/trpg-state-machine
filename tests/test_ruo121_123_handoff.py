"""RUO-121 and RUO-123 handoff through real creation, damage, and field reads."""

import pytest
from dnd5e_engine.evaluation_contracts import CombatIntentPayload
from dnd5e_engine.evaluation_temp_hp import TempHPGrantRequest, decide_temp_hp_grant
from dnd5e_srd_data.schema.common import PassiveEffectChange
from test_timed_spell_cast import (
    ABILITY_SPELL,
    NPC,
    cast_command,
    initialize,
    pass_command,
    submit,
)
from test_timed_spell_cast import (
    timed_spell_world as timed_spell_world,
)

from trpg_state_machine import AdvanceSessionTime, TypedCommand
from trpg_state_machine.effect_hp_adoption import apply_confirmed_effect_end


def _dexterity_and_ac(spell):
    """Bind two independently observable contributions to one accepted timed effect."""
    (passive,) = spell.passive_effects
    dexterity = PassiveEffectChange(key="system.abilities.dex.value", value="+2", mode=2)
    armor_class = PassiveEffectChange(key="system.attributes.ac.bonus", value="+2", mode=2)
    configured = passive.model_copy(update={"changes": [dexterity, armor_class]})
    return spell.model_copy(update={"passive_effects": [configured]})


def _end(session, effect, deadline, *, clear_temp_hp=False):
    """Confirm only the caller-side facts supplied at the boundary of RUO-123."""
    sm, sid, package, _ = session
    with sm._store.transaction(write=True):
        return apply_confirmed_effect_end(
            sm._world,
            sid,
            expected=effect,
            expected_expires_tick=deadline,
            reason="dismissed",
            clears_temp_hp_on_end=clear_temp_hp,
            package=package,
            command_id=f"handoff.end.{effect.effect_instance_id}",
        )


def test_ruo121_123_create_multifield_recast_then_end_exact_instance(timed_spell_world):
    """I1: remove the latest instance and pick the still-active predecessor."""
    session = timed_spell_world(spell_id=ABILITY_SPELL, configure_spell=_dexterity_and_ac)
    sm, sid, package, context = session
    with sm:
        actor = sm.read_session(sid, package, context=context).pc_actor_id
        initial = sm.read_character_ac(sid, actor, package, context=context)
        assert (
            sm.submit_command(
                cast_command(session, spell_id=ABILITY_SPELL, command_id="handoff.first"),
                package,
                context=context,
            ).status
            == "committed"
        )
        assert submit(session, AdvanceSessionTime(1), "handoff.tick").status == "committed"
        assert (
            sm.submit_command(
                cast_command(session, spell_id=ABILITY_SPELL, command_id="handoff.second"),
                package,
                context=context,
            ).status
            == "committed"
        )
        first, latest = sm.read_noncombat_snapshot(sid, package, context=context).effect_states
        assert first.effect_instance_id != latest.effect_instance_id
        assert len(first.changes) == len(latest.changes) == 2
        effective_ac = sm.read_character_ac(sid, actor, package, context=context)
        assert effective_ac.effective == initial.effective + 3

        _end(session, latest, 61)

        assert sm.read_noncombat_snapshot(sid, package, context=context).effect_states == (first,)
        assert sm.read_character_ac(sid, actor, package, context=context) == effective_ac
        time = sm._session_runtime.time.consumers["effects"]
        assert time.next_boundary(sid, package) == 60

        _end(session, first, 60)

        assert sm.read_noncombat_snapshot(sid, package, context=context).effect_states == ()
        assert sm.read_character_ac(sid, actor, package, context=context) == initial
        assert time.next_boundary(sid, package) is None


def _give_fixed_temp_hp(sm, sid, actor, source, amount, *, balance=0, prior=None):
    """Model an already-approved grant while public spell grants are pending RUO-125."""
    with sm._store.transaction(write=True):
        request = TempHPGrantRequest(
            target_id=actor,
            effect_instance_id=source,
            amount=amount,
            expected_balance=balance,
            expected_source=prior,
            choice="replace" if balance else None,
        )
        sm._characters.adopt_temp_hp_grant(sid, decide_temp_hp_grant(request))


def _attack_temp_hp_holder(session, actor):
    """Use the seeded legal NPC attack that deals five points of actual damage."""
    sm, sid, package, context = session
    assert initialize(sm, sid, package, context).status == "committed"
    before = sm.read_combat_snapshot(sid, package, context=context)
    assert (
        sm.submit_command(
            pass_command(sid, before, "handoff.open.npc"), package, context=context
        ).status
        == "committed"
    )
    current = sm.read_combat_snapshot(sid, package, context=context)
    attack = CombatIntentPayload(
        intent_type="attack",
        source_id=NPC,
        target_id=actor,
        stat_block_action_id="scimitar",
    )
    command = TypedCommand(
        sid, "handoff.damage", NPC, "combat.intent", attack, current.world_version
    )
    assert sm.submit_command(command, package, context=context).status == "committed"


@pytest.mark.parametrize("end_policy", ["keep", "clear", "replaced"])
def test_ruo121_123_end_after_real_damage_uses_current_temp_hp_source(
    timed_spell_world, end_policy
):
    """I1b: check real post-damage HP against the exact requested ending."""
    session = timed_spell_world(seed=9)
    sm, sid, package, context = session
    with sm:
        actor = sm.read_session(sid, package, context=context).pc_actor_id
        assert (
            sm.submit_command(
                cast_command(session, command_id="handoff.active"), package, context=context
            ).status
            == "committed"
        )
        if end_policy == "replaced":
            assert submit(session, AdvanceSessionTime(1), "handoff.tick").status == "committed"
            assert (
                sm.submit_command(
                    cast_command(session, command_id="handoff.next"), package, context=context
                ).status
                == "committed"
            )
        active, *others = sm.read_noncombat_snapshot(sid, package, context=context).effect_states
        source = active.effect_instance_id
        assert source is not None
        _give_fixed_temp_hp(sm, sid, actor, source, 9)

        _attack_temp_hp_holder(session, actor)

        before = sm.read_combat_snapshot(sid, package, context=context)
        holder = next(state for state in before.character_states if state.entity_id == actor)
        assert (holder.temp_hp, holder.hp_current) == (4, 8)
        assert sm._characters.life(sid, actor)["temp_hp_source"] == source
        if end_policy == "replaced":
            (replacement,) = others
            replacement_id = replacement.effect_instance_id
            assert replacement_id is not None
            _give_fixed_temp_hp(sm, sid, actor, replacement_id, 4, balance=4, prior=source)
            expected_source = replacement_id
        else:
            expected_source = source if end_policy == "keep" else None

        # An explicitly confirmed end policy is a fixed fact for this internal entry.
        _end(session, active, 3600, clear_temp_hp=end_policy != "keep")

        after = sm.read_combat_snapshot(sid, package, context=context)
        holder = next(state for state in after.character_states if state.entity_id == actor)
        assert after.effect_states == tuple(others)
        assert (holder.temp_hp, holder.hp_current) == (0 if end_policy == "clear" else 4, 8)
        assert sm._characters.life(sid, actor)["temp_hp_source"] == expected_source

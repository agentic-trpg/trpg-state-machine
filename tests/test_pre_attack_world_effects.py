"""Public check of a bound ward alongside an actual elapsed spell cast."""

from dataclasses import replace

import pytest
from dnd5e_engine.evaluation_actor import combatant
from dnd5e_engine.evaluation_pre_attack import sanctuary_application
from dnd_support import initialize
from item_support import NPC
from test_dnd_npc_availability import npc_command
from test_hold_effect_candidate import pass_command
from test_timed_spell_cast import cast_command, submit
from test_timed_spell_cast import timed_spell_world as timed_spell_world

from trpg_state_machine import AdvanceSessionTime


@pytest.mark.parametrize("with_speed", [False, True])
@pytest.mark.parametrize("seed, save_succeeds", [(31, False), (5, True)])
def test_original_attack_gate_can_compose_with_world_speed(
    timed_spell_world, seed, save_succeeds, with_speed
):
    """Only an actual successful save proceeds to the original target's attack roll."""
    sm, sid, package, context = timed_spell_world(seed=seed, additional_spells=("sanctuary",))
    host = replace(context, can_preview_attack_mechanics=True)
    session = sm, sid, package, host
    with sm:
        world_spell = cast_command(session)
        if with_speed:
            cast = sm.submit_command(world_spell, package, context=host)
            assert cast.status == "committed", cast
        assert submit(session, AdvanceSessionTime(3588), "before-open").status == "committed"
        opened = initialize(sm, sid, package, host)
        assert opened.status == "committed", opened
        state = sm.read_combat_snapshot(sid, package, context=host)
        turn = pass_command(sid, state, "open-npc-turn")
        assert sm.submit_command(turn, package, context=host).status == "committed"
        state = sm.read_combat_snapshot(sid, package, context=host)
        target = next(
            actor for actor in state.character_states if actor.entity_id == world_spell.actor_id
        )
        ward = sanctuary_application(combatant(target), target.entity_id, "int", sm._rules.loader)
        with sm._store.transaction(write=True):
            sm._characters.effects.add_effect(sid, ward.model_dump(mode="json"))
        before = sm.read_combat_snapshot(sid, package, context=host)
        assert (
            "effect:longstrider" in {effect.id for effect in before.effect_states}
        ) is with_speed

        command = npc_command(sm, sid, package, host, action="scimitar")
        rng = sm.read_rng_context(sid, package, context=host)
        preview = sm.query_action_availability(sid, NPC, command.payload, package, context=host)
        assert preview.status == "available", preview
        assert preview.pre_attack_gate.status == "known", preview
        assert preview.pre_attack_gate.rule == "sanctuary"
        assert sm.read_rng_context(sid, package, context=host) == rng

        receipt = sm.submit_command(command, package, context=host)
        rolls = sm.get_command_rolls(sid, command.command_id, package, context=host)["rolls"]
        if save_succeeds:
            assert receipt.status == "committed", receipt
            assert [roll["type"] for roll in rolls] == ["save_rolled", "attack_rolled"]
            assert rolls[1]["target_id"] == target.entity_id
            if with_speed:
                after = sm.read_combat_snapshot(sid, package, context=host)
                assert any(effect.id == "effect:longstrider" for effect in after.effect_states)
        else:
            assert receipt.status == "pending_choice", receipt
            assert [roll["type"] for roll in rolls] == ["save_rolled"]
            assert sm.read_rng_context(sid, package, context=host) == rng
            assert sm.read_combat_snapshot(sid, package, context=host) == before

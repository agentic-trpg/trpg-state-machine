"""Switch admitted elapsed effect applications at actual encounter boundaries."""

from dnd5e_engine.evaluation_duration_clock import CombatDurationClock, convert_elapsed_duration

from .time_binding import TimeBinding, deadline_after_seconds


def convert_opening_effect_clocks(world, ruleset, session_id, combat):
    """Convert eligible Effects records before the encounter's first actual TurnStart."""
    inputs = opening_clock_inputs(world, ruleset, session_id, combat.initiative_ids)
    adopt_opening_effect_clocks(
        world, session_id, combat, propose_opening_effect_clocks(ruleset, inputs)
    )


def opening_clock_inputs(world, ruleset, session_id, roster):
    """Fix the settled tick and elapsed applications within the encounter roster."""
    if not ruleset.spell_turn_clock_ids:
        return None, ()
    time_binding, tick = world.facts.time_state(session_id)
    if type(time_binding) is not TimeBinding:
        return None, ()
    return tick, world.characters.effects.elapsed_combat_candidates(session_id, roster, tick)


def propose_opening_effect_clocks(ruleset, inputs):
    """Calculate conversion from fixed elapsed sources without changing Effects records."""
    tick, applications = inputs
    conversions = []
    for application in applications:
        clock = convert_elapsed_duration(
            ruleset,
            spell_id=application.cast_spell_id,
            identity=application.identity,
            source_actor_id=application.cast_by,
            remaining_seconds=application.expires_tick - tick,
        )
        if clock is not None:
            conversions.append((application.expires_tick, clock))
    return tuple(conversions)


def adopt_opening_effect_clocks(world, session_id, combat, conversions):
    """Install verified conversions under their original absolute-deadline fences."""
    for expected_expires_tick, clock in conversions:
        world.characters.effects.convert_combat_duration(
            session_id, combat.combat_id, expected_expires_tick=expected_expires_tick, clock=clock
        )


def restore_elapsed_effect_clocks(world, ruleset, session_id, combat_id) -> bool:
    """Restore deadlines from the settled final game tick and report any writes."""
    if not ruleset.spell_turn_clock_ids:
        return False
    owner = world.characters.effects
    clocks = owner.combat_duration_clocks(session_id, combat_id)
    if not clocks:
        return False
    time_binding, tick = world.facts.time_state(session_id)
    for stored in clocks:
        clock = CombatDurationClock(
            identity=stored.identity,
            anchor_actor_id=stored.anchor_actor_id,
            phase=stored.phase,
            remaining_rounds=stored.remaining_rounds,
            last_consumed_turn_serial=stored.last_consumed_turn_serial,
        )
        deadline = deadline_after_seconds(time_binding, tick, clock.remaining_seconds(ruleset))
        owner.apply_combat_duration(
            session_id,
            combat_id,
            expected=clock,
            restored_expires_tick=deadline,
            expected_tick=tick,
        )
    return True

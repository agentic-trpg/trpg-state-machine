"""Adopt configured fixed-area conditions at verified combat boundaries."""

from dataclasses import asdict

from dnd5e_engine.evaluation_ruleset import RulesetBinding

from .errors import StateMachineError
from .session_access import _binding


def adopt_combat_region_edges(world, row, snapshot, actor_id, scene, edges):
    """Apply ordered source membership changes in the command's existing transaction.

    The combat-enabled Poisoned rule leaves movement and turn processing unchanged.
    Effects verifies each exact source against its current target row and binding.
    """
    if not edges:
        return
    sid = row["session_id"]
    if snapshot is None or snapshot.snapshot_schema_version != "engine-snapshot/20":
        raise StateMachineError(
            "combat.region_capability",
            "Fixed Poisoned regions require the current combat snapshot schema",
        )
    immunities = world.characters.condition_immunities(sid, actor_id)
    if immunities is None:
        raise StateMachineError(
            "invalid_mechanical_state", "Combat region actor lacks mechanical facts"
        )
    binding = RulesetBinding(**asdict(_binding(row)))
    for entering, source, rule in edges:
        world.characters.effects.transition_region_effect(
            sid,
            actor_id,
            scene,
            source,
            rule=rule,
            entering=entering,
            condition_immunities=immunities,
            ruleset_binding=binding,
            loader=world.loader,
        )


def adopt_combat_region_turn_start(world, row, snapshot, actor_id):
    """Apply missing covered effects when initiative hands control to this actor."""
    sid = row["session_id"]
    position = world.characters.position(sid, actor_id)
    sources = world.environment.region_condition_sources(
        sid, position.scene_id, position.cell, combat=True
    )
    adopt_combat_region_edges(
        world,
        row,
        snapshot,
        actor_id,
        position.scene_id,
        tuple((True, source, rule) for source, rule in sources),
    )

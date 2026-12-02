"""Read exact current creature sight facts for trusted check and combat preparation."""

from .errors import StateMachineError
from .grid import cell_in_bounds
from .perception import sight_ray_occlusion_unresolved
from .spatial import SpatialPosition
from .visual_observer_state import sight_conditions_unknown
from .visual_target_state import target_is_invisible


def read_creature_sight(world, sid, observer_id, source_ids, package):
    """Read Directed Line of Sight from the shared current observer View when available."""
    directed_view = getattr(world, "directed_creature_visibility", None)
    if directed_view is not None:
        return directed_view(sid, observer_id, source_ids, package)
    return compute_creature_sight(world, sid, observer_id, source_ids, package)


def compute_creature_sight(world, sid, observer_id, source_ids, package):
    """Resolve Directed Line of Sight facts for an already authorized rule observer.

    Omit unresolved sources, placements or sight profiles. The fixed facts may
    affect the rule roll and are never candidates for public target disclosure.
    The caller holds the same scope as the request's mechanical snapshot.
    """
    placement = world.facts.carrier_position(sid, observer_id)
    if placement is None:
        return {}
    position = SpatialPosition(*placement)
    scene_id = position.scene_id
    proof = world.store.connection.execute(
        "SELECT complete FROM scene_integrity WHERE session_id=? AND scene_id=?", (sid, scene_id)
    ).fetchone()
    if proof is None or not proof[0]:
        return {}
    definition = world.facts.instances.actor(sid, observer_id)
    if (
        definition and (definition.senses is None or not dict(definition.senses)["visual"])
    ) or sight_conditions_unknown(world, sid, observer_id, observer=True):
        return {}
    targets = {}
    for identity in source_ids:
        target = world.facts.carrier_position(sid, identity)
        if target is not None and target[0] == scene_id and target[1] is not None:
            targets[identity] = target[1]
    if not targets:
        return {}
    try:
        sight = world._prepare_visibility(
            sid, observer_id, position, package, cells=tuple(targets.values())
        )
    except StateMachineError as exc:
        if exc.code == "spatial_unconfigured":
            return {}
        raise
    if not cell_in_bounds(sight.topology, position.cell):
        return {}
    known = {}
    for identity, cell in targets.items():
        if not cell_in_bounds(sight.topology, cell):
            continue
        if sight_conditions_unknown(world, sid, identity, observer=False):
            # A sight blocker can settle the direction without this target fact.
            if not sight.can_see(cell):
                known[identity] = False
            continue
        visible = sight.can_see_creature(cell, invisible=target_is_invisible(world, sid, identity))
        if not visible or not sight_ray_occlusion_unresolved(world, sid, position, cell, package):
            known[identity] = visible
    return known

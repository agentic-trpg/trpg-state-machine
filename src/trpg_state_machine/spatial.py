"""Candidate SM spatial-world/1. SQLite facts, ephemeral upstream topology views.

No geometry algorithm or rule cost is implemented here. A movement-only projection
must never be passed to the Engine or perception as a mechanical Grid.
"""

from dataclasses import dataclass, replace
from typing import NamedTuple

from dnd5e_engine.activities.passive_stats import CombatantSenses
from dnd5e_engine.evaluation_state import InventoryEntry
from dnd5e_engine.visual_sight import can_see_creature

from ._execution import _execution_data
from ._operations import (
    DismissWorldSpell,
    DropItem,
    DropWorldConcentration,
    EnterScene,
    FoundationOperation,
    LockDoor,
    MoveActor,
    PickupItem,
    PlaceObject,
    SetObjectState,
    SetSceneFlag,
    StepActor,
    TraversePassage,
    UnlockDoor,
)
from .environment_commands import ENVIRONMENT_OPERATIONS
from .errors import StateMachineError
from .game_time import AdvanceGameTime
from .grid import GridService, cell_in_bounds
from .grid_maps import ObserverTopology
from .instance_data import passage_index
from .models import TrustedContext
from .package import AdventurePackage
from .scoped_reads import scoped_read
from .visual_observer_state import (
    CHECK_NEUTRAL_CONDITIONS,
    can_see_invisible,
    observer_blinded,
    sight_conditions_unknown,
)
from .visual_target_state import target_is_invisible
from .world_commands import WORLD_CAPABILITY_OPERATIONS, PutItem, TakeItem


@dataclass(frozen=True, slots=True)
class SpatialPosition:
    """Represent an actor's actual scene/cell position at a world version."""

    scene_id: str
    cell: str | None


class ObserverVisibility(NamedTuple):
    """Hold one observer's sight rays, environmental inputs and effective senses."""

    position: SpatialPosition
    topology: ObserverTopology
    senses: CombatantSenses
    blinded: bool = False
    can_see_invisible: bool = False

    def can_see(self, cell: str | None) -> bool:
        """Check ordinary sight for a target in the prepared scope."""
        return self.can_see_creature(cell)

    def can_see_creature(self, cell: str | None, *, invisible: bool = False) -> bool:
        """Use RE sight with this observer's typed grant and supplied target state."""
        return (
            cell is not None
            and cell in self.topology._clear_rays
            and can_see_creature(
                self.topology,
                self.position.cell,
                cell,
                self.senses,
                blinded=self.blinded,
                invisible=invisible,
                can_see_invisible=self.can_see_invisible,
            )
        )


@dataclass(frozen=True, slots=True)
class WorldActionAvailability:
    """Report disclosed eligibility for a specific world operation."""

    status: str
    reason: str
    world_version: int


@dataclass(frozen=True, slots=True)
class SpatialDoor:
    """Expose a door/passage relation permitted in a spatial view."""

    passage_id: str
    object_id: str
    state: str
    standing_cell: str
    threshold_cell: str
    locked: bool | None = None


@dataclass(frozen=True, slots=True)
class SpatialView:
    """Expose authorized geometry and separate anonymous vibration cells."""

    actor_position: SpatialPosition
    world_version: int
    objects: tuple[tuple[str, str, bool, bool], ...]
    exits: tuple[tuple[str, str, str, str], ...]
    doors: tuple[SpatialDoor, ...] = ()
    detection_clues: tuple[str, ...] = ()
    tremor_cells: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CarriedItemsView:
    """Expose authorized carried item entries at a fixed world version."""

    actor_id: str
    world_version: int
    entries: tuple[InventoryEntry, ...]


class WorldHandler:
    """Coordinate world domain operations through existing facts and capability services."""

    def __init__(
        self,
        store,
        sessions,
        characters,
        facts,
        combats,
        capture,
        npc_bootstrap,
        activities=None,
        loader=None,
        runtime=None,
    ):
        """Bind world object, grid, time, scene, activity and shared submission
        collaborators.
        """
        from .activity_records import ActivityRecords
        from .event_persistence import EventPersistence
        from .session_runtime import SessionRuntime

        self.runtime = (
            runtime
            if runtime is not None
            else SessionRuntime(store, sessions, EventPersistence(store))
        )
        self.store = store
        self.sessions = sessions
        self.characters = characters
        self.facts = facts
        self.combats = combats
        self.capture = capture
        self.npc_bootstrap = npc_bootstrap
        self.activities = activities if activities is not None else ActivityRecords(store)
        self.loader = loader
        from .world_objects import WorldObjectService

        self.objects = WorldObjectService(self)
        self.grid = GridService(self)
        from .world_time import WorldTimeService

        self.time = WorldTimeService(store, sessions, facts)
        from .scene_lifecycle import SceneLifecycleService

        self.scenes = SceneLifecycleService(
            store, sessions, characters, facts, capture, npc_bootstrap, self.runtime
        )

        from .detection import PassiveDetection
        from .environment import EnvironmentService
        from .spell_cast_activity import SpellCastActivities
        from .world_magic import WorldMagic

        self.environment = EnvironmentService(self)
        self.spell_casts = SpellCastActivities(self)
        self.magic = WorldMagic(self)
        self.detection = PassiveDetection(self)
        self.capture.lights = self.objects.lights

    @property
    def _conn(self):
        """Return the shared World connection."""
        return self.store.connection

    def _transaction(self, *, write=False):
        """Delegate Store transaction scope management."""
        return self.store.transaction(write=write)

    def _session(self, sid, package, context):
        """Delegate authorized Session access."""
        return self.sessions._session(sid, package, context)

    def _npc_authorized(self, sid, package, context):
        """Delegate authenticated NPC access checks."""
        return self.sessions._npc_authorized(sid, package, context)

    def _active_combat(self, sid):
        """Read the active combat record."""
        return self.combats.active(sid)

    def _capture_event(self, *args, **kwargs):
        """Delegate capture of actual event-stage facts."""
        return self.capture._capture_event(*args, **kwargs)

    def _world_operation_capability(self, row, operation):
        """Delegate world operation support validation."""
        return self.sessions._world_operation_capability(row, operation)

    def _initialize_scene(self, sid, scene_id, package):
        """Delegate creation/loading of required scene instances."""
        return self.scenes.ensure_scene(sid, scene_id, package)

    @scoped_read
    def _world_actor_ready(
        self, sid, actor_id, *, navigation_scope=None, movement=False, rule_check=False
    ):
        """Check activity occupancy, actor state and authoritative position for action
        readiness. A rule check may carry reviewed conditions into RE adjudication.
        Life, activity, concentration and remaining condition gates apply here.
        Region statuses still need to preserve the movement capability.
        """
        qualified = self.activities.qualifies(navigation_scope, sid, actor_id)
        if self.activities.active(sid, actor_id) and not qualified:
            raise StateMachineError("unsupported_actor_activity", "Navigation owns actor execution")
        core = self._conn.execute(
            "SELECT current_hp,effects_json FROM characters WHERE session_id=? AND actor_id=?",
            (sid, actor_id),
        ).fetchone()
        mechanical = self._conn.execute(
            "SELECT actor_id FROM mechanical_actors WHERE session_id=? AND actor_id=?",
            (sid, actor_id),
        ).fetchone()
        life = self.characters.life(sid, actor_id) if mechanical else None
        check_conditions_ready = False
        if rule_check and mechanical:
            check_conditions_ready = (
                set(self.characters.condition_names(sid, actor_id)) <= CHECK_NEUTRAL_CONDITIONS
                and set(self.characters.effects.linked_condition_names(sid, actor_id))
                <= CHECK_NEUTRAL_CONDITIONS
            )
        if (
            (core and (core[0] <= 0 or self.store.memory.json(core[1])))
            or mechanical
            and (
                not life["is_alive"]
                or (not check_conditions_ready and self.characters.has_conditions(sid, actor_id))
                or (
                    not check_conditions_ready
                    and self.characters.effects.has_linked_conditions(
                        sid, actor_id, capability="movement" if movement else None
                    )
                )
                or self.characters.effects.has_round_concentration(sid, actor_id)
            )
        ):
            raise StateMachineError(
                "unsupported_actor_state", "Actor state needs unsupported rules"
            )
        npc = self._conn.execute(
            "SELECT runtime_json FROM npc_states WHERE session_id=? AND npc_id=?", (sid, actor_id)
        ).fetchone()
        if (
            self._actor_position(sid, actor_id).cell is not None
            and npc
            and npc[0]
            and self.store.memory.json(npc[0])["current_activity"] is not None
            and not qualified
        ):
            raise StateMachineError(
                "unsupported_actor_activity", "Active NPC activity needs adjudication"
            )

    @scoped_read
    def _public_scope(self, sid, actor_id, package, *, rule_check=False):
        """Validate public spatial eligibility in the actor's scene.

        A rule check accepts reviewed sight-neutral conditions and still requires
        proved object visibility and target authorization.
        """
        proof = self._conn.execute(
            "SELECT complete FROM scene_integrity WHERE session_id=? AND scene_id="
            "(SELECT current_scene_id FROM actors WHERE session_id=? AND actor_id=?)",
            (sid, sid, actor_id),
        ).fetchone()
        if proof is None or not proof[0]:
            raise StateMachineError(
                "incomplete_session", "Scene requires explicit integrity acceptance"
            )
        position = self._actor_position(sid, actor_id)
        if not self.facts.instances.scene(sid, position.scene_id).public_interactions:
            raise StateMachineError(
                "unsupported_interaction_scope", "Public spatial scope is required"
            )
        definition = self.facts.instances.actor(sid, actor_id)
        if definition and (
            definition.senses is None
            or not dict(definition.senses)["visual"]
            and self.characters.effective_senses(sid, actor_id).blindsight is None
        ):
            raise StateMachineError(
                "unsupported_target_visibility", "Target authorization is unproven"
            )
        mechanical = self._conn.execute(
            "SELECT actor_id FROM mechanical_actors WHERE session_id=? AND actor_id=?",
            (sid, actor_id),
        ).fetchone()
        if mechanical and sight_conditions_unknown(
            self.characters,
            sid,
            actor_id,
            neutral_conditions=CHECK_NEUTRAL_CONDITIONS if rule_check else frozenset(),
        ):
            raise StateMachineError(
                "unsupported_target_visibility",
                "Condition-aware target authorization is unavailable",
            )
        return position

    def _prepare_visible_targets(self, sid, actor_id, package, *, cells):
        """Check public scope and prepare sight once for the requested targets."""
        position = self._public_scope(sid, actor_id, package)
        return self._prepare_visibility(sid, actor_id, position, package, cells=cells)

    def _prepare_visibility(self, sid, actor_id, position, package, *, cells):
        """Prepare sight from the authorized actor's position and current special senses."""
        topology = self.grid.visibility_topology(
            sid, position.scene_id, package, position.cell, cells
        )
        return ObserverVisibility(
            position,
            topology,
            self.characters.effective_senses(sid, actor_id),
            observer_blinded(self.characters, sid, actor_id),
            can_see_invisible(self.characters, sid, actor_id),
        )

    def _visible_target(self, sid, actor_id, cell, package, *, prepared=None):
        """Check target cell bounds and actual visibility."""
        visibility = (
            self._prepare_visible_targets(sid, actor_id, package, cells=(cell,))
            if prepared is None
            else prepared
        )
        position, topology = visibility.position, visibility.topology
        if not cell_in_bounds(topology, cell) or not cell_in_bounds(topology, position.cell):
            raise StateMachineError(
                "invalid_spatial_state", "Position is missing or outside its map"
            )
        if not visibility.can_see(cell):
            raise StateMachineError(
                "unsupported_target_visibility", "Target authorization is unproven"
            )
        return position

    def _validate_step(self, sid, actor_id, operation, package):
        """Validate a one-step destination against local topology and movement
        prerequisites.
        """
        position = self._public_scope(sid, actor_id, package)
        if position.scene_id != operation.scene_id or position.cell != operation.expected_cell:
            raise StateMachineError("position_conflict", "Position precondition differs")
        base = self.grid.base_topology(sid, position.scene_id)
        if not cell_in_bounds(base, operation.to_cell):
            raise StateMachineError("invalid_cell", "Target is outside this local map")
        if position.cell == operation.to_cell:
            return position
        topology = self.grid.local_topology(
            sid,
            position.scene_id,
            package,
            (position.cell, operation.to_cell),
            exclude_actor=actor_id,
        )
        if topology.edge_distance(position.cell, operation.to_cell) is None:
            raise StateMachineError("movement_unavailable", "No legal adjacent step")
        # No cost, time or battle-budget calculation is performed for exploration.
        return SpatialPosition(position.scene_id, operation.to_cell)

    def _validate_placement(self, sid, actor_id, operation, package):
        """Validate visibility, capability and spatial placement prerequisites."""
        position = self._public_scope(sid, actor_id, package)
        obj = self._conn.execute(
            "SELECT scene_id,cell FROM objects WHERE session_id=? AND object_id=?",
            (sid, operation.object_id),
        ).fetchone()
        if obj is None or obj[0] != position.scene_id or operation.scene_id != position.scene_id:
            raise StateMachineError("invalid_target", "No authorized local object")
        try:
            self._visible_target(sid, actor_id, obj[1], package)
        except StateMachineError as exc:
            raise StateMachineError("invalid_target", "No authorized local object") from exc
        self.facts.require_ordinary_object(sid, operation.object_id)
        if self.objects.spatial.config(sid, operation.object_id):
            raise StateMachineError(
                "unsupported_object_capability", "Use authorized placement policy"
            )
        definition = self.facts.instances.legacy_object(sid, operation.object_id)
        if not definition.movable:
            raise StateMachineError("unsupported_object_capability", "Object cannot be adjusted")
        if obj[1] != operation.expected_cell:
            raise StateMachineError("position_conflict", "Object position precondition differs")
        self._visible_target(sid, actor_id, operation.to_cell, package)
        handled_thresholds = {
            (p.passage_id, e.threshold_cell)
            for p in self.facts.instances.passages(sid, scene_id=position.scene_id)
            for e in p.endpoints
            if e.scene_id == position.scene_id
            and e.standing_cell == position.cell
            and e.threshold_cell in (obj[1], operation.to_cell)
        }
        topology = self.grid.local_topology(
            sid,
            position.scene_id,
            package,
            (position.cell, obj[1], operation.to_cell),
            exclude_actor=actor_id,
            exclude_object=operation.object_id,
            handled_thresholds=handled_thresholds,
        )
        # Reach to both old and new positions, and a legal adjacent object shift.
        # Excluding the handled object allows reaching its occupied square.
        for cell in (obj[1], operation.to_cell):
            if cell != position.cell and topology.edge_distance(position.cell, cell) is None:
                raise StateMachineError(
                    "object_out_of_reach", "Object adjustment requires clear adjacent reach"
                )
        if (
            obj[1] != operation.to_cell
            and topology.edge_distance(obj[1], operation.to_cell) is None
        ):
            raise StateMachineError(
                "movement_unavailable", "Object must move by a legal adjacent step"
            )
        actors, _ = self.grid.reader.cell_occupants(sid, position.scene_id, operation.to_cell)
        if actors:
            raise StateMachineError("movement_unavailable", "Object destination is occupied")
        self.objects.spatial.check_candidate(
            sid,
            operation.object_id,
            package,
            replace(
                self.objects.spatial.state(sid, operation.object_id, package),
                anchor=operation.to_cell,
            ),
        )
        return position

    def _validate_item_transfer(self, row, actor_id, operation, package):
        """Validate ground transfer placement, visibility and binding after dispatch checks
        world capability.
        """
        sid = row["session_id"]
        self._world_actor_ready(sid, actor_id)
        position = self._public_scope(sid, actor_id, package)
        # Establish local visibility before reporting any target-specific reason.
        item = self._conn.execute(
            "SELECT * FROM objects WHERE session_id=? AND object_id=?", (sid, operation.instance_id)
        ).fetchone()
        if operation.scene_id != position.scene_id or item is None:
            raise StateMachineError("invalid_target", "No authorized local item")
        if type(operation) is PickupItem:
            if item["carrier_id"] is not None or item["scene_id"] != position.scene_id:
                raise StateMachineError("invalid_target", "No authorized local item")
            target = item["cell"]
            try:
                self._visible_target(sid, actor_id, target, package)
            except StateMachineError as exc:
                raise StateMachineError("invalid_target", "No authorized local item") from exc
        else:
            if item["carrier_id"] != actor_id:
                raise StateMachineError("invalid_target", "No authorized carried item")
            target = operation.to_cell
            self._visible_target(sid, actor_id, target, package)
        if not self.facts.instances.is_portable(sid, operation.instance_id):
            raise StateMachineError(
                "unsupported_object_capability", "No approved portable capability"
            )
        self.facts.require_item_unit(item)
        if type(operation) is PickupItem and target != operation.expected_cell:
            raise StateMachineError("position_conflict", "Item position precondition differs")
        base = self.grid.base_topology(sid, position.scene_id)
        topology = self.grid.local_topology(
            sid, position.scene_id, package, (position.cell, target), exclude_actor=actor_id
        )
        if not base.is_valid_cell(target) or (
            target != position.cell and topology.edge_distance(position.cell, target) is None
        ):
            raise StateMachineError(
                "item_out_of_reach", "Item transfer requires clear adjacent reach"
            )
        if (
            type(operation) is DropItem
            and self._conn.execute(
                "SELECT 1 FROM actors WHERE session_id=? AND current_scene_id=? "
                "AND cell=? AND actor_id<>? LIMIT 1",
                (sid, position.scene_id, target, actor_id),
            ).fetchone()
        ):
            raise StateMachineError("item_out_of_reach", "Item destination is occupied")
        if type(operation) is DropItem:
            self.objects.containers.require_unbound(sid, actor_id, operation.instance_id, drop=True)
        else:
            # Pickup has no moving owned subtree, but still requires the actor's
            # typed mechanical facts and the original active-effect boundary.
            if self.characters.binding_actor(sid, actor_id) is None:
                raise StateMachineError(
                    "unsupported_actor_state", "Carrier needs explicit mechanical facts"
                )
            components = self.characters.binding_components(sid, actor_id)
            if any(e["target_id"] == actor_id for e in components["effect_states"]):
                raise StateMachineError(
                    "unsupported_actor_state", "Active effects need unsupported adjudication"
                )
        return position, item

    def _operate_item_transfer(self, row, actor_id, operation, package):
        """Coordinate world item ownership and character inventory projection with transfer
        events.
        """
        sid = row["session_id"]
        position, before = self._validate_item_transfer(row, actor_id, operation, package)
        pickup = type(operation) is PickupItem
        payload = {
            "actor_id": actor_id,
            "actor_cell": position.cell,
            "instance_id": before["object_id"],
            "scene_id": position.scene_id,
            "cell": before["cell"] if pickup else operation.to_cell,
            "execution": _execution_data(actor_id, None),
        }
        events = []
        if pickup:
            events.append(
                self._capture_event(
                    sid,
                    package,
                    "item.picked_up",
                    payload,
                    phase="world.before_item_pickup",
                    source_actor_id=before["object_id"],
                )
            )
        inventory_change = self.characters.prepare_inventory_change(sid, (before["object_id"],))
        after = self.facts.transfer_item(
            sid,
            before,
            carrier_id=actor_id if pickup else None,
            scene_id=None if pickup else position.scene_id,
            cell=None if pickup else operation.to_cell,
        )
        self.characters.project_item_transfer(sid, before, after, prepared=inventory_change)
        if not pickup:
            events.append(
                self._capture_event(
                    sid,
                    package,
                    "item.dropped",
                    payload,
                    phase="world.after_item_drop",
                    source_actor_id=before["object_id"],
                )
            )
        return events

    def read_carried_items(self, session_id, actor_id, package, *, context):
        """Authorize and read visible carried entries at the current world version."""
        with self._transaction():
            self._spatial_reader(session_id, actor_id, package, context)
            known = self._conn.execute(
                "SELECT 1 FROM mechanical_actors m JOIN characters c "
                "USING(session_id,actor_id) WHERE m.session_id=? AND m.actor_id=?",
                (session_id, actor_id),
            ).fetchone()
            if known is None:
                raise StateMachineError(
                    "unsupported_mechanical_version", "Explicit inventory is unavailable"
                )
            inventory = self.characters.inventory_model(session_id, actor_id)
            version = self._conn.execute(
                "SELECT world_version FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()[0]
            visible = tuple(
                entry
                for entry in inventory.entries
                if entry.accessible
                or not (
                    (obj := self.facts.object(session_id, entry.instance_id)) is not None
                    and obj["container_id"] is not None
                )
            )
            return CarriedItemsView(actor_id, version, visible)

    def _door_ports(self, scene_id, object_id, package, *, sid):
        """Select passage endpoints for this door and scene."""
        return tuple(
            (p, e)
            for p in self.facts.instances.passages(sid, scene_id=scene_id, object_id=object_id)
            if p.door_object_id == object_id
            for e in p.endpoints
            if e.scene_id == scene_id
        )

    def _manual_object_target(
        self, sid, actor_id, operation, package, *, navigation_scope=None, rule_check=False
    ):
        """Return the target and local passage, carrying only check-scoped readiness."""
        position = self._actor_position(sid, actor_id)
        if operation.scene_id != position.scene_id:
            raise StateMachineError("invalid_target", "Interaction must be in the actor's scene")
        definition = self.facts.object_definition(sid, operation.object_id)
        fine = self.facts.instances.scene(sid, position.scene_id).has_grid
        if fine:
            self._world_actor_ready(
                sid, actor_id, navigation_scope=navigation_scope, rule_check=rule_check
            )
            self._public_scope(sid, actor_id, package, rule_check=rule_check)
        obj = self.facts.object(sid, operation.object_id)
        if obj is None:
            raise StateMachineError("invalid_target", "No authorized local object")
        target = (obj["scene_id"], obj["state"], obj["cell"])
        if obj["container_id"] is not None or obj["carrier_id"] is not None:
            self.objects.containers.reachable(
                sid, actor_id, operation.object_id, package, rule_check=rule_check
            )
            return target, None
        ports = self._door_ports(position.scene_id, operation.object_id, package, sid=sid)
        if ports:
            sight = self._prepare_visibility(
                sid, actor_id, position, package, cells=tuple(e.threshold_cell for _, e in ports)
            )
            visible = [(p, e) for p, e in ports if sight.can_see(e.threshold_cell)]
            if not visible:
                raise StateMachineError("invalid_target", "No authorized local door")
            matches = [(p, e) for p, e in visible if e.standing_cell == position.cell]
            if not matches:
                raise StateMachineError("object_out_of_reach", "Door needs its standing point")
            for passage, endpoint in matches:
                handled = {
                    (p.passage_id, e.threshold_cell)
                    for p, e in ports
                    if e.threshold_cell == endpoint.threshold_cell
                }
                topology = self.grid.local_topology(
                    sid,
                    position.scene_id,
                    package,
                    (position.cell, endpoint.threshold_cell),
                    exclude_actor=actor_id,
                    handled_thresholds=handled,
                )
                if topology.edge_distance(position.cell, endpoint.threshold_cell) is not None:
                    return target, passage
            raise StateMachineError("object_out_of_reach", "Door requires clear adjacent reach")
        actor = self._conn.execute(
            "SELECT kind FROM actors WHERE session_id=? AND actor_id=?", (sid, actor_id)
        ).fetchone()
        if (actor[0] != "pc" and definition is None) or obj["scene_id"] != position.scene_id:
            raise StateMachineError("invalid_target", "No authorized local switch")
        if fine:
            self._validate_switch_range(sid, actor_id, operation, package, rule_check=rule_check)
        return target, None

    def _validate_switch_range(self, sid, actor_id, operation, package, *, rule_check=False):
        """Check readiness and contact, retaining check scope for an actual rule check."""
        self._world_actor_ready(sid, actor_id, rule_check=rule_check)
        self.objects.spatial.contact_cell(
            sid, actor_id, operation.object_id, package, rule_check=rule_check
        )

    def _validate_door_occupancy(self, sid, operation, package):
        """Check entity occupancy in the door threshold."""
        if operation.state.value == "closed":
            for passage in self.facts.instances.passages(sid, object_id=operation.object_id):
                if passage.door_object_id == operation.object_id:
                    for endpoint in passage.endpoints:
                        occupied = self._conn.execute(
                            "SELECT 1 FROM actors WHERE session_id=? AND current_scene_id=? "
                            "AND cell=? LIMIT 1",
                            (sid, endpoint.scene_id, endpoint.threshold_cell),
                        ).fetchone()
                        initialized = self._conn.execute(
                            "SELECT 1 FROM scene_instances WHERE session_id=? AND scene_id=?",
                            (sid, endpoint.scene_id),
                        ).fetchone()
                        pending_occupied = False
                        if initialized is None:
                            pending_occupied = any(
                                cell == endpoint.threshold_cell
                                and self._conn.execute(
                                    "SELECT 1 FROM actors WHERE session_id=? AND actor_id=?",
                                    (sid, actor),
                                ).fetchone()
                                is None
                                for actor, cell in self.facts.instances.scene(
                                    sid, endpoint.scene_id
                                ).pending_actors
                            )
                        if occupied or pending_occupied:
                            raise StateMachineError(
                                "passage_unavailable", "Door threshold is occupied"
                            )

    def _passage_route(self, sid, actor_id, to_scene_id, package, passage_id=None):
        """Validate passage direction, endpoints and destination eligibility."""
        position = self._actor_position(sid, actor_id)
        source = self.facts.instances.scene(sid, position.scene_id)
        # Retain the abstract API's unknown-scene rejection.
        if not source.has_grid:
            self.facts.instances.scene(sid, to_scene_id)
        if to_scene_id not in source.exits:
            raise StateMachineError(
                "invalid_target" if source.has_grid else "scene_unreachable",
                "No authorized directed exit",
            )
        target = self.facts.instances.scene(sid, to_scene_id)
        if not source.has_grid and not target.has_grid:
            return SpatialPosition(target.scene_id, None)
        if not source.has_grid or not target.has_grid:
            raise StateMachineError(
                "unsupported_spatial_transition", "Abstract/fine conversion is unsupported"
            )
        self._public_scope(sid, actor_id, package)
        pid = dict(source.exit_passages).get(to_scene_id)
        if not pid or passage_id is not None and passage_id != pid:
            raise StateMachineError("scene_unreachable", "No authorized spatial passage")
        passage = next(
            p for p in self.facts.instances.passages(sid, passage_id=pid) if p.passage_id == pid
        )
        a = next(e for e in passage.endpoints if e.scene_id == source.scene_id)
        b = next(e for e in passage.endpoints if e.scene_id == target.scene_id)
        try:
            self._visible_target(sid, actor_id, a.standing_cell, package)
        except StateMachineError as exc:
            raise StateMachineError("invalid_target", "No authorized spatial passage") from exc
        if not target.public_interactions:
            raise StateMachineError(
                "unsupported_interaction_scope", "Target scene has no public spatial interactions"
            )
        if position.cell != a.standing_cell:
            raise StateMachineError(
                "passage_out_of_reach", "Actor must be at the declared standing point"
            )
        for endpoint in (a, b):
            topology = self.grid.local_topology(
                sid,
                endpoint.scene_id,
                package,
                (endpoint.standing_cell, endpoint.threshold_cell),
                exclude_actor=actor_id,
            )
            if (
                not topology.is_valid_cell(endpoint.standing_cell)
                or topology.edge_distance(endpoint.standing_cell, endpoint.threshold_cell) is None
            ):
                raise StateMachineError("passage_unavailable", "Passage is currently unavailable")
        return SpatialPosition(target.scene_id, b.standing_cell)

    def _world_destination(self, row, actor_id, operation, package, *, navigation_scope=None):
        """Resolve the validated world destination for the operation kind."""
        sid = row["session_id"]
        self._world_operation_capability(row, operation)
        movement = type(operation) in (StepActor, TraversePassage, EnterScene, MoveActor)
        self._world_actor_ready(sid, actor_id, navigation_scope=navigation_scope, movement=movement)
        position = self._actor_position(sid, actor_id)
        # Establish caller capability before looking up any target reference.
        if self.facts.instances.scene(row["session_id"], position.scene_id).has_grid:
            self._public_scope(sid, actor_id, package)
        if type(operation) is StepActor:
            return self._validate_step(sid, actor_id, operation, package)
        if type(operation) is PlaceObject:
            return self._validate_placement(sid, actor_id, operation, package)
        if type(operation) in (PickupItem, DropItem):
            return self._validate_item_transfer(row, actor_id, operation, package)[0]
        if type(operation) in (UnlockDoor, LockDoor):
            return self.objects.openable.validate_lock(row, actor_id, operation, package)[0]
        if type(operation) is SetObjectState:
            self.objects.openable.validate_open(
                row, actor_id, operation, package, navigation_scope=navigation_scope
            )
            return position
        if type(operation) is TraversePassage:
            passage = next(
                (
                    p
                    for p in self.facts.instances.passages(
                        row["session_id"], passage_id=operation.passage_id
                    )
                    if p.passage_id == operation.passage_id
                ),
                None,
            )
            if passage is None or position.scene_id not in {e.scene_id for e in passage.endpoints}:
                raise StateMachineError("invalid_target", "No authorized passage")
            endpoint = next(e for e in passage.endpoints if e.scene_id == position.scene_id)
            try:
                self._visible_target(sid, actor_id, endpoint.standing_cell, package)
            except StateMachineError as exc:
                raise StateMachineError("invalid_target", "No authorized spatial passage") from exc
            if (
                position.scene_id != operation.from_scene_id
                or position.cell != operation.expected_cell
            ):
                raise StateMachineError("position_conflict", "Passage source precondition differs")
            target = next(e.scene_id for e in passage.endpoints if e.scene_id != position.scene_id)
            return self._passage_route(sid, actor_id, target, package, passage.passage_id)
        target = operation.scene_id if type(operation) is EnterScene else operation.to_scene_id
        if position.scene_id == target:
            return position
        # Admission is read-only. The admitted move ensures its destination in
        # the same savepoint before changing position, including NPC-only moves.
        return self._passage_route(sid, actor_id, target, package)

    def query_world_action(self, session_id, actor_id, operation, package, *, context):
        """Same decision as execution, generic reasons and no hidden entity/path data."""
        from .commands import OPERATIONS, TypedCommand, validate_command

        kind = next((k for k, v in OPERATIONS.items() if type(operation) is v), None)
        if type(operation) in WORLD_CAPABILITY_OPERATIONS:
            return self.objects.query(session_id, actor_id, operation, package, context=context)
        if type(operation) not in (
            StepActor,
            PlaceObject,
            PickupItem,
            DropItem,
            UnlockDoor,
            LockDoor,
            TraversePassage,
            EnterScene,
            MoveActor,
            SetObjectState,
        ):
            raise StateMachineError("unsupported_operation", "Unsupported spatial query")
        validate_command(TypedCommand(session_id, "query", actor_id, kind, operation, 0))
        with self._transaction():
            self._spatial_reader(session_id, actor_id, package, context)
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            if (
                type(operation) is EnterScene
                and actor_id != row["pc_actor_id"]
                or (type(operation) is MoveActor and operation.actor_id != actor_id)
            ):
                raise StateMachineError("invalid_actor", "Operation actor differs")
            if (
                type(operation) is MoveActor
                and self._conn.execute(
                    "SELECT kind FROM actors WHERE session_id=? AND actor_id=?",
                    (session_id, actor_id),
                ).fetchone()[0]
                != "npc"
            ):
                raise StateMachineError("invalid_target", "Expected an existing NPC")
            try:
                self._world_destination(row, actor_id, operation, package)
            except StateMachineError as exc:
                return WorldActionAvailability("unavailable", exc.code, row["world_version"])
            return WorldActionAvailability("available", "available", row["world_version"])

    def get_spatial_view(self, session_id, actor_id, package, *, context):
        """Read authorized actor geometry and private detection clues at one world version."""
        with self._transaction():
            self._spatial_reader(session_id, actor_id, package, context)
            if self._active_combat(session_id):
                raise StateMachineError(
                    "unsupported_spatial_view", "Active combat needs its perception adapter"
                )
            position = self._public_scope(session_id, actor_id, package)
            scene_id = position.scene_id
            object_rows = self._conn.execute(
                "SELECT object_id,cell FROM objects WHERE session_id=? AND scene_id=? "
                "ORDER BY object_id",
                (session_id, scene_id),
            ).fetchall()
            passages = self.facts.instances.passages(session_id, scene_id=scene_id)
            endpoints = {
                p.passage_id: tuple(e for e in p.endpoints if e.scene_id == scene_id)
                for p in passages
            }
            exit_targets = tuple(
                (target, pid, e)
                for target, pid in self.facts.instances.scene(session_id, scene_id).exit_passages
                for e in endpoints.get(pid, ())
            )
            door_targets = tuple(
                (p, e) for p in passages if p.door_object_id for e in endpoints[p.passage_id]
            )
            cells = [obj[1] for obj in object_rows if obj[1] is not None]
            cells.extend(e.standing_cell for _, _, e in exit_targets)
            cells.extend(e.threshold_cell for _, e in door_targets)
            sight = self._prepare_visibility(session_id, actor_id, position, package, cells=cells)
            visible = frozenset(cell for cell in dict.fromkeys(cells) if sight.can_see(cell))
            objects = []
            for obj in object_rows:
                if obj[1] in visible and sight.can_see_creature(
                    obj[1],
                    invisible=target_is_invisible(self, session_id, obj[0], target_kind="object"),
                ):
                    definition = self.facts.instances.legacy_object(session_id, obj[0])
                    blocking = self.objects.spatial.blocks(session_id, obj[0], package)
                    objects.append(
                        (
                            obj[0],
                            obj[1],
                            definition.movable,
                            definition.blocks_passage if blocking is None else blocking,
                        )
                    )
            exits = tuple(
                (target, pid, e.standing_cell, e.threshold_cell)
                for target, pid, e in exit_targets
                if e.standing_cell in visible
            )
            doors = tuple(
                SpatialDoor(
                    p.passage_id,
                    p.door_object_id,
                    self._conn.execute(
                        "SELECT state FROM objects WHERE session_id=? AND object_id=?",
                        (session_id, p.door_object_id),
                    ).fetchone()[0],
                    e.standing_cell,
                    e.threshold_cell,
                    self.objects.openable.lock_status(session_id, p.door_object_id, package),
                )
                for p, e in door_targets
                if e.threshold_cell in visible
                and sight.can_see_creature(
                    e.threshold_cell,
                    invisible=target_is_invisible(
                        self, session_id, p.door_object_id, target_kind="object"
                    ),
                )
            )
            version = self._conn.execute(
                "SELECT world_version FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()[0]
            clues = self.detection.clues(session_id, scene_id, actor_id, package)
            from .world_surfaces import location_clues

            tremor_cells = location_clues(
                self,
                session_id,
                actor_id,
                position,
                sight.senses,
            )
            return SpatialView(position, version, tuple(objects), exits, doors, clues, tremor_cells)

    def _operate_spatial(self, row, package, operation, actor_id, *, navigation_scope=None):
        """Apply validated movement, placement or transfer and coordinate scene-entry
        events.
        """
        sid = row["session_id"]
        if type(operation) in (PickupItem, DropItem):
            return self._operate_item_transfer(row, actor_id, operation, package)
        before = self._actor_position(sid, actor_id)
        destination = self._world_destination(
            row, actor_id, operation, package, navigation_scope=navigation_scope
        )
        if type(operation) is PlaceObject:
            if operation.expected_cell == operation.to_cell:
                return []
            self.facts.place(sid, operation.object_id, operation.to_cell)
            return [
                self._capture_event(
                    sid,
                    package,
                    "object.placed",
                    {
                        "scene_id": before.scene_id,
                        "object_id": operation.object_id,
                        "actor_id": actor_id,
                        "from_cell": operation.expected_cell,
                        "to_cell": operation.to_cell,
                    },
                    phase="world.after_object_placement",
                    source_actor_id=operation.object_id,
                )
            ]
        return self.scenes.move_admitted(
            row, package, actor_id, destination, environment=self.environment, loader=self.loader
        )

    @scoped_read
    def _actor_position(self, sid, actor_id):
        """Read the sole authoritative actor position through character facts."""
        return self.characters.position(sid, actor_id)

    def _spatial_scene(self, sid, scene_id):
        """Read the selected spatial scene configuration."""
        return self.facts.spatial_scene(sid, scene_id)

    def _current_actor_cells(self, sid, scene_id, roster):
        """Read required actor cells and check map and occupancy consistency."""
        topology = self.grid.base_topology(sid, scene_id)
        positions = {}
        for actor_id in roster:
            position = self._actor_position(sid, actor_id)
            if position.scene_id != scene_id or not cell_in_bounds(topology, position.cell):
                raise StateMachineError("invalid_spatial_state", "Encounter position is incomplete")
            if not topology.is_valid_cell(position.cell):
                raise StateMachineError("invalid_spatial_state", "Actor cannot stand on this cell")
            positions[actor_id] = position.cell
        if len(set(positions.values())) != len(positions):
            raise StateMachineError("invalid_spatial_state", "Encounter occupancy overlaps")
        return positions

    def _spatial_combat_guard(self, sid, scene_id, package):
        """Guard the authored combat initialization against unsupported live geometry."""
        if self.magic.has_exploration_concentration(sid):
            raise StateMachineError(
                "unsupported_combat_dynamic_lighting",
                "Active exploration concentration needs combat integration",
            )
        if self._spatial_scene(sid, scene_id) is None:
            return
        if self.facts.instances.scene_daylight(sid, scene_id) is not None:
            raise StateMachineError(
                "unsupported_combat_dynamic_lighting",
                "Outdoor daylight needs combat integration",
            )
        if self.magic.has_scene_effects(sid, scene_id):
            raise StateMachineError(
                "unsupported_combat_dynamic_lighting",
                "Active exploration light effects need combat integration",
            )
        if self.objects.lights.sources(sid, scene_id, package):
            raise StateMachineError(
                "unsupported_combat_dynamic_lighting",
                "Local emitter lighting needs combat integration",
            )
        if self.objects.spatial.movement_cells(sid, scene_id, package):
            raise StateMachineError(
                "unsupported_combat_dynamic_obstacles",
                "Dynamic object geometry needs RE integration",
            )
        # Combat attack snapshots project current object cover for the selected
        # ray. Movement costs and visual occlusion still have no RE projection.
        if any(
            p.difficult_terrain_cells or p.vision_occlusion_cells
            for p in self.objects.spatial.scene_contributions(sid, scene_id, package).values()
        ):
            raise StateMachineError(
                "unsupported_combat_dynamic_obstacles",
                "Object spatial properties need RE integration",
            )
        passages = self.facts.instances.passages(sid, scene_id=scene_id)
        objects = self._conn.execute(
            "SELECT object_id FROM objects WHERE session_id=? AND scene_id=?", (sid, scene_id)
        ).fetchall()
        if any(self.facts.instances.legacy_object(sid, o[0]).blocks_passage for o in objects):
            raise StateMachineError(
                "unsupported_combat_dynamic_obstacles",
                "Movement-only objects cannot be represented by the pinned combat evaluator",
            )
        if self._closed_passage_cells(sid, scene_id, passages, package):
            raise StateMachineError(
                "unsupported_combat_dynamic_obstacles",
                "Closed passage door needs combat integration",
            )

    def combat_placement_blocked(self, sid, scene_id, cells):
        """Check live object and shared-door blocking only at selected opening cells."""
        if self.closed_combat_passage_cells(sid, scene_id, cells=cells):
            return True
        doors = passage_index(self.store, sid).by_door
        _, occupants = self.grid.reader.region_occupants(sid, scene_id, cells)
        return any(blocks and oid not in doors for oid, _, blocks in occupants)

    def closed_combat_passage_cells(self, sid, scene_id, *, cells=None):
        """Project live shared-door blockers for selected cells or the whole Scene."""
        if cells is None:
            passages = self.facts.instances.passages(sid, scene_id=scene_id)
            return self._closed_passage_cells(sid, scene_id, passages, None)
        if not cells:
            return set()
        thresholds = passage_index(self.store, sid).doors_by_threshold
        cells_by_door = {}
        for cell in cells:
            for door_id in thresholds.get((scene_id, cell), ()):
                cells_by_door.setdefault(door_id, []).append(cell)
        return {
            cell
            for door_id, door_cells in cells_by_door.items()
            if self._door_blocks_passage(sid, door_id, None)
            for cell in door_cells
        }

    def _closed_passage_cells(self, sid, scene_id, passages, package):
        """Return thresholds closed by live shared-door state in the current read scope."""
        return {
            endpoint.threshold_cell
            for passage in passages
            if passage.door_object_id and self._door_closed(sid, passage, package)
            for endpoint in passage.endpoints
            if endpoint.scene_id == scene_id
        }

    def _door_closed(self, sid, passage, package):
        """Determine shared-door closure from object blocking and lock state."""
        return self._door_blocks_passage(sid, passage.door_object_id, package)

    def _door_blocks_passage(self, sid, door_id, package):
        """Read a specific shared door's current blocking state and verify compatible locks."""
        blocking = self.objects.spatial.blocks(sid, door_id, package)
        if blocking is not None:
            return blocking
        self.objects.openable.lock_status(sid, door_id, package)
        door = self._conn.execute(
            "SELECT state FROM objects WHERE session_id=? AND object_id=?",
            (sid, door_id),
        ).fetchone()
        if door:
            return door[0] == "closed"
        # An unvisited Scene has not instantiated its objects yet. This is an
        # initial fact only, never a replacement for an existing runtime row.
        return self.facts.instances.pending_object(sid, door_id)[1].state == "closed"

    def _spatial_reader(self, sid, actor_id, package, context):
        """Verify self/control authority before reading the actor's actual position."""
        if type(actor_id) is not str or not actor_id:
            raise StateMachineError("invalid_query", "Actor identity is required")
        if type(context) is TrustedContext:
            row = self._session(sid, package, context)
            if actor_id != row["pc_actor_id"] and actor_id not in context.controlled_npc_ids:
                raise StateMachineError("unauthorized", "Actor control is required")
        else:
            npc = self._npc_authorized(sid, package, context)
            if actor_id != npc:
                raise StateMachineError(
                    "unauthorized", "Only this NPC's spatial view is authorized"
                )
        return self._actor_position(sid, actor_id)

    def read_actor_position(self, session_id, actor_id, package, *, context):
        """Own/control-granted position only; never a global entity catalogue."""
        with self._transaction():
            return self._spatial_reader(session_id, actor_id, package, context)

    def _assert_spatial_consistency(self, sid, package):
        """Audit complete spatial instances and actor occupancy at an explicit audit
        boundary.
        """
        self.objects.spatial.audit(sid, package)
        definitions = {o.object_id: o for s in self.facts.instances.scenes(sid) for o in s.objects}
        for scene in self.facts.instances.scenes(sid):
            if scene.grid_json is None:
                continue
            if self._spatial_scene(sid, scene.scene_id) is None:
                continue  # Lazy initialization is still allowed.
            topology = self.grid.base_topology(sid, scene.scene_id)
            cells = []
            for actor in self._conn.execute(
                "SELECT cell FROM actors WHERE session_id=? AND current_scene_id=?",
                (sid, scene.scene_id),
            ):
                if not cell_in_bounds(topology, actor[0]) or not topology.is_valid_cell(actor[0]):
                    raise StateMachineError("invalid_spatial_state", "Invalid actor occupancy")
                cells.append(actor[0])
            if len(cells) != len(set(cells)):
                raise StateMachineError("invalid_spatial_state", "Actor occupancy overlaps")
            for obj in self._conn.execute(
                "SELECT object_id,cell FROM objects WHERE session_id=? AND scene_id=?",
                (sid, scene.scene_id),
            ):
                if not cell_in_bounds(topology, obj[1]):
                    raise StateMachineError("invalid_spatial_state", "Invalid object location")
                if (
                    self.objects.spatial.config(sid, obj[0]) is None
                    and definitions[obj[0]].blocks_passage
                    and obj[1] in cells
                ):
                    raise StateMachineError("invalid_spatial_state", "Object overlaps an actor")

    def _operate(
        self,
        row,
        package: AdventurePackage,
        operation: FoundationOperation,
        *,
        actor_id=None,
        effect_origin=None,
        navigation_scope=None,
        source_command_id=None,
    ):
        """Dispatch supported world, environment, time and object operations in the shared
        write scope.
        """
        self.store.require_write()
        if navigation_scope is not None and (
            effect_origin is not None
            or type(operation) not in (StepActor, TraversePassage, SetObjectState)
            or not self.activities.qualifies(
                navigation_scope, row["session_id"], actor_id, operation
            )
        ):
            raise StateMachineError("unauthorized", "No persisted navigation step qualification")
        _execution_data(actor_id, effect_origin)
        automatic = effect_origin is not None
        if automatic and type(operation) not in (SetSceneFlag, SetObjectState):
            raise StateMachineError("unsupported_operation", "Unsupported automatic world effect")
        # Container transfers check world capability in their shared validator.
        if type(operation) not in (PutItem, TakeItem):
            self._world_operation_capability(row, operation)
        if type(operation) is DismissWorldSpell:
            return self.runtime.time.consumers["effects"].dismiss(
                row, package, actor_id, operation, command_id=source_command_id
            )
        if type(operation) is DropWorldConcentration:
            return self.magic.drop_concentration(
                row["session_id"], actor_id, package, command_id=source_command_id
            )
        if type(operation) in ENVIRONMENT_OPERATIONS:
            return self.environment.operate(row, operation, package)
        if type(operation) in WORLD_CAPABILITY_OPERATIONS:
            return self.objects.operate(
                row, actor_id, operation, package, source_command_id=source_command_id
            )
        if type(operation) in (UnlockDoor, LockDoor):
            return self.objects.openable.operate_lock(row, actor_id, operation, package)
        from .time_coordination import AdvanceSessionTime, SetTimeRunning

        if (
            type(operation) in (AdvanceGameTime, AdvanceSessionTime, SetTimeRunning)
            and self.runtime.time is None
        ):
            raise StateMachineError(
                "time_coordinator_unavailable", "Time writes require Runtime boundary wiring"
            )
        if type(operation) is SetTimeRunning:
            return self.runtime.time.control(row, operation, package, source_command_id)
        if type(operation) in (AdvanceGameTime, AdvanceSessionTime):
            return self.runtime.time.advance(row, operation, package, source_command_id)
        if isinstance(
            operation,
            (EnterScene, MoveActor, StepActor, TraversePassage, PlaceObject, PickupItem, DropItem),
        ):
            return self._operate_spatial(
                row, package, operation, actor_id, navigation_scope=navigation_scope
            )
        if isinstance(operation, SetSceneFlag):
            return self.scenes.set_flag(
                row, package, operation, actor_id=actor_id, effect_origin=effect_origin
            )
        if isinstance(operation, SetObjectState):
            if automatic and operation.scene_id != row["current_scene_id"]:
                raise StateMachineError("invalid_target", "Only the current scene can be modified")
            return self.objects.openable.operate_open(
                row,
                actor_id,
                operation,
                package,
                origin=effect_origin,
                navigation_scope=navigation_scope,
            )
        raise StateMachineError("unsupported_operation", "Unknown world operation")

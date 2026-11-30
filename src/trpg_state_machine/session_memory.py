"""Bounded, transaction-versioned runtime reads over the domain-owned records.

The persistent connection remains private to SqliteStore.  Domain SQL is an
internal compatibility interface: loaded equality ranges are served by indexed
RAM relations, not executed again.  Other queries have dependency-tracked,
bounded results.  TEMP change triggers include cascades and derived-table writes.
Candidates contain sparse row changes; old rows and returned inputs are never
mutated. Publication updates private indices under the gate after durable COMMIT.
"""

import json
import re
import sqlite3
from collections import OrderedDict
from copy import deepcopy
from dataclasses import replace
from itertools import combinations
from weakref import WeakValueDictionary

from .errors import StateMachineError
from .version_map import VersionMap


class Rows:
    """Detached cursor interface. SQL cursors never outlive their reading scope."""

    def __init__(self, rows=(), *, rowcount=-1, lastrowid=None, description=None):
        """Retain detached row iteration and cursor metadata."""
        self.rows = iter(rows)
        self.rowcount, self.lastrowid, self.description = rowcount, lastrowid, description
        self.arraysize = 1

    def __iter__(self):
        """Return this row iterator."""
        return self.rows

    def fetchone(self):
        """Read the next row, returning None at exhaustion."""
        return next(self.rows, None)

    def fetchall(self):
        """Read all remaining rows."""
        return list(self.rows)

    def fetchmany(self, size=None):
        """Read up to the requested number of following rows."""
        result = []
        for _ in range(self.arraysize if size is None else size):
            row = self.fetchone()
            if row is None:
                break
            result.append(row)
        return result

    def close(self):
        """Discard the remaining row iterator."""
        self.rows = iter(())


class Record:
    """sqlite.Row-compatible immutable scalar record, including positional reads."""

    __slots__ = ("_names", "_values")

    def __init__(self, names, values):
        """Freeze column names and scalar row values."""
        object.__setattr__(self, "_names", tuple(names))
        object.__setattr__(self, "_values", tuple(values))

    def __setattr__(self, name, value):
        """Reject changes to immutable record attributes."""
        raise AttributeError("Runtime records are immutable")

    def __delattr__(self, name):
        """Reject deletion of immutable record attributes."""
        raise AttributeError("Runtime records are immutable")

    def __getitem__(self, key):
        """Read a record value by column name or numeric position."""
        if isinstance(key, str):
            key = self._names.index(key)
        return self._values[key]

    def __iter__(self):
        """Iterate record values."""
        return iter(self._values)

    def __len__(self):
        """Return the record column count."""
        return len(self._values)

    def keys(self):
        """Return record column names."""
        return self._names

    def __deepcopy__(self, memo):
        """Share the immutable record when deep-copied."""
        return self


class ActiveItem:
    """Bounded internal identity with an immutable committed row payload.

    Only a current read scope can dereference it. Fixed snapshots retain their
    detached values, and an evicted or recovery-invalidated identity cannot be read.
    """

    __slots__ = ("_memory", "_payload", "_valid", "__weakref__")

    def __init__(self, memory, row):
        self._memory = memory
        self._payload = self._row_payload(row)
        self._valid = True

    @property
    def object_id(self):
        """Read immutable identity even from a fixed older relationship view."""
        return self._payload[1]

    @property
    def charges(self):
        """Read the committed balance through the active item identity."""
        return self._current()[2]

    @property
    def item_slug(self):
        """Read the current bound item definition identity without a storage lookup."""
        return self._current()[3]

    @property
    def retained_item_bytes(self):
        """Charge identity and scalar support fields to each bounded relationship."""
        sid, oid, _, slug = self._payload
        return len(sid.encode()) + len(oid.encode()) + len(slug.encode()) + 64

    def _current(self):
        self._memory.guard(self._payload[0])
        if not self._valid or not self._memory.in_current_read(self._payload[0]):
            raise StateMachineError(
                "invalid_transaction", "Active item requires a current read scope"
            )
        return self._payload

    def _publish(self, row):
        """Swap one immutable payload after durable SQL commit."""
        self._payload = self._row_payload(row)

    @staticmethod
    def _row_payload(row):
        """Keep the same bounded item fields on load and publication."""
        return (
            row["session_id"],
            row["object_id"],
            row["item_charges"],
            row["item_slug"],
        )

    def _invalidate(self):
        """Retire a stale identity on eviction or recovery."""
        self._valid = False

    def __deepcopy__(self, memo):
        """Preserve the same internal item identity in immutable owner tuples."""
        return self


class ActiveContents(tuple):
    """Immutable direct-member identity tuple shared on warm owner-field reads."""

    __slots__ = ()

    @property
    def retained_item_bytes(self):
        """Charge bounded identity and balance payloads to the owning field."""
        return sum(item.retained_item_bytes for item in self)

    def __deepcopy__(self, memo):
        """Share the bounded immutable membership tuple without per-item copying."""
        return self


class Range:
    """Private mutable index; only detached Record values leave the runtime.

    Candidates are sparse change lists. Publication updates dictionary entries
    and index buckets, without copying/scanning a loaded Scene/Session relation.
    """

    def __init__(self, table, predicates, rows, primary, stage=0):
        """Initialize a fact range with primary-key and attribute indices."""
        self.table, self.predicates, self.primary, self.stage = table, predicates, primary, stage
        self.rows, self.indices = {}, {}
        self.size = 0
        for row in rows:
            self.apply(None, row)

    def matches(self, row):
        """Return whether the row matches the fixed range predicate."""
        return all(row[name] == value for name, value in self.predicates)

    def identity(self, row):
        """Extract the row's composite primary key."""
        return tuple(row[name] for name in self.primary)

    def apply(self, old, new):
        """Apply old/new row changes to the range and its indices."""
        if old is not None:
            identity = self.identity(old)
            before = self.rows.pop(identity, None)
            if before is not None:
                self.size -= len(repr(tuple(before)).encode("utf-8")) + 128
                for name, buckets in self.indices.items():
                    bucket = buckets[before[name]]
                    bucket.discard(identity)
                    if not bucket:
                        del buckets[before[name]]
        if new is not None and self.matches(new):
            identity = self.identity(new)
            self.rows[identity] = new
            self.size += len(repr(tuple(new)).encode("utf-8")) + 128
            for name in new.keys():  # noqa: SIM118
                if name.endswith("_id") or name in ("domain", "kind", "cell"):
                    self.indices.setdefault(name, {}).setdefault(new[name], set()).add(identity)

    def read(self, predicates, changes, stats):
        """Read facts through range indices and candidate changes, recording work counters."""
        buckets = [
            self.indices[name].get(value, set())
            for name, value in predicates
            if name in self.indices
        ]
        identities = min(buckets, key=len) if buckets else self.rows
        result = {}
        for identity in identities:
            row = self.rows[identity]
            stats["ram_rows"] += 1
            if all(row[name] == value for name, value in predicates):
                result[identity] = row
        for table, old, new in changes[self.stage :]:
            if table != self.table:
                continue
            if old is not None:
                result.pop(self.identity(old), None)
            if new is not None and all(new[name] == value for name, value in predicates):
                result[self.identity(new)] = new
        return tuple(result.values())


def _simple(sql, parameters, columns):
    """Recognize a deliberately closed subset; never guess SQL semantics.

    NULL equality, expressions, collations, joins and aggregates stay with SQLite.
    Equality ranges include all columns, allowing different projections to share
    the same facts without reloading or parsing them.
    """
    match = re.fullmatch(
        r"SELECT\s+([\w *,]+)\s+FROM\s+(\w+)\s+WHERE\s+(.+?)"
        r"(?:\s+ORDER\s+BY\s+([\w ,]+))?\s*;?",
        sql.strip(),
        re.I,
    )
    if match is None or not isinstance(parameters, (tuple, list)):
        return None
    projection, table, where, order = match.groups()
    if table not in columns:
        return None
    selected = (
        tuple(columns[table])
        if projection.strip() == "*"
        else tuple(v.strip() for v in projection.split(","))
    )
    ordering = tuple(v.strip() for v in order.split(",")) if order else ()
    if any(v not in columns[table] for v in (*selected, *ordering)):
        return None
    predicates, position = [], 0
    for term in re.split(r"\s+AND\s+", where, flags=re.I):
        m = re.fullmatch(r"(\w+)\s*(=\s*(\?|'.*?'|\d+)|IS\s+NULL)", term.strip(), re.I)
        if not m or m[1] not in columns[table]:
            return None
        value = m[3]
        if value == "?":
            if position >= len(parameters) or parameters[position] is None:
                return None
            value = parameters[position]
            position += 1
        elif value is not None:
            value = value[1:-1] if value.startswith("'") else int(value)
        predicates.append((m[1], value))
    if position != len(parameters):
        return None
    return table, tuple(sorted(predicates)), selected, ordering


class SessionMemory:
    """Manage bounded fact ranges, candidates and derived owner publication for one Store."""

    def __init__(self, store, *, capacity=2048, byte_limit=32 * 1024 * 1024):
        """Initialize bounded facts, parsed values, versions and candidate change capture."""
        self.store = store
        self.capacity, self.byte_limit = capacity, byte_limit
        self.columns, self.primary = {}, {}
        self.values = OrderedDict()
        self.item_refs = WeakValueDictionary()
        self.range_keys = {}
        self.range_shapes = {}
        self.dependency_shapes = {}
        self.projection_shapes = {}
        self.sizes, self.bytes = {}, 0
        self.versions = VersionMap()
        self.collectors = []
        self.paused = False
        self.paused_sessions = store._coordinator.paused_sessions
        self.generation = 0
        self.recovery_generations = {}
        self.recovery_generation = store._coordinator.recovery_generation
        self.stats = {
            "hits": 0,
            "cold_queries": 0,
            "cold_rows": 0,
            "publications": 0,
            "ram_rows": 0,
            "published_rows": 0,
            "parsed_hits": 0,
            "parsed_builds": 0,
            "snapshot_builds": 0,
            "commit_ns": 0,
            "publication_ns": 0,
            "write_scope_ns": 0,
            "json_parses": 0,
            "model_parses": 0,
            "instance_hits": 0,
            "instance_builds": 0,
            "weight_invalidations": 0,
            "mechanism_invalidations": 0,
            "capability_nodes": 0,
            "capability_patches": 0,
        }
        self.install()

    def install(self):
        """Register controlled columns/keys and install TEMP change-capture callbacks and
        triggers.
        """
        conn = self.store._conn
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        names = {row[0] for row in tables}
        self.columns = {k: v for k, v in self.columns.items() if k in names}
        self.primary = {k: v for k, v in self.primary.items() if k in names}
        conn.create_function("session_memory_change", -1, self.changed)
        for (table,) in tables:
            info = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
            names = tuple(row[1] for row in info)
            self.columns[table] = names
            self.primary[table] = tuple(
                row[1] for row in sorted(info, key=lambda r: r[5]) if row[5]
            )
            # TEMP triggers have connection lifetime, never alter the saved schema,
            # and also observe writes performed by persistent integrity triggers.
            # Object removal captures subtree contributions before capability
            # removal; all changes still share the caller's rollback/publication.
            for kind in ("INSERT", "UPDATE", "DELETE"):
                args = [f"'{table}'", f"'{kind}'"]
                for prefix in ("OLD", "NEW"):
                    args.extend(
                        "NULL"
                        if (kind == "INSERT" and prefix == "OLD")
                        or (kind == "DELETE" and prefix == "NEW")
                        else f'{prefix}."{name}"'
                        for name in names
                    )
                conn.execute(
                    f'CREATE TEMP TRIGGER IF NOT EXISTS "ram_{table}_{kind}" '
                    f"{'BEFORE' if table == 'objects' and kind == 'DELETE' else 'AFTER'} "
                    f'{kind} ON main."{table}" BEGIN '
                    f"SELECT session_memory_change({','.join(args)}); END"
                )

    def clear(self):
        """Discard rebuildable caches/version structures and advance their generation."""
        for item in tuple(self.item_refs.values()):
            item._invalidate()
        self.item_refs.clear()
        self.values.clear()
        self.range_keys.clear()
        self.range_shapes.clear()
        self.sizes.clear()
        self.bytes = 0
        self.versions.clear()
        self.dependency_shapes.clear()
        self.projection_shapes.clear()
        self.generation += 1

    def guard(self, sid=None):
        """Check transaction usability and Session pause state before serving current
        facts.
        """
        if self.store._scope is not None:
            self.store._scope.check_usable()
        if self.paused or sid in self.paused_sessions:
            raise StateMachineError(
                "session_reconciliation_required",
                "Persistent commit needs reconciliation; current RAM is unavailable",
            )

    def release(self, sid):
        """Release the Session's facts, fields, parsed values and versions."""
        for key, item in tuple(self.item_refs.items()):
            if key[0] == sid:
                item._invalidate()
                del self.item_refs[key]
        for key, item in tuple(self.values.items()):
            if isinstance(item, Range):
                owns = dict(item.predicates).get("session_id") in (sid, None)
            else:
                dependencies = item[1] if key[0] == "parsed" else item[2]
                owns = (key[0] == "instance" and key[1] == sid) or any(
                    session in (sid, None) for _, session in dependencies
                )
                if key[0] == "parsed" and not dependencies:
                    owns = _references(key[3], sid)
            if owns:
                self.forget(key)
        self.versions = VersionMap((d, v) for d, v in self.versions.items() if d[1] != sid)

    def pause(self, scope):
        """Pause affected Sessions and advance the cross-connection recovery generation."""
        if scope.memory_sessions:
            self.paused_sessions.update(scope.memory_sessions)
            coordinator = self.store._coordinator
            for sid in scope.memory_sessions:
                coordinator.recovery_generations[sid] = (
                    coordinator.recovery_generations.get(sid, 0) + 1
                )
        else:
            self.paused = True
            self.store._coordinator.recovery_generation += 1

    def sync_recovery(self):
        """Invalidate on this connection's own thread, including partial publications.

        data_version alone is insufficient: a failed publisher may already have
        observed the committed database version before another context recovers.
        """
        coordinator = self.store._coordinator
        if self.recovery_generation != coordinator.recovery_generation:
            self.clear()
            if self.store._grid_maps is not None:
                self.store._grid_maps.clear()
            for listener in self.store._recovery_listeners:
                listener(None)
            self.recovery_generation = coordinator.recovery_generation
        for sid, generation in coordinator.recovery_generations.items():
            if self.recovery_generations.get(sid, 0) != generation:
                self.release(sid)
                if self.store._grid_maps is not None:
                    self.store._grid_maps.release(sid)
                for listener in self.store._recovery_listeners:
                    listener(sid)
                self.recovery_generations[sid] = generation

    def dependency(self, table, sid):
        """Register a table dependency for the current read scope."""
        self.guard(sid)
        if sid is not None and self.store._scope is not None:
            self.store._scope.memory_sessions.add(sid)
        dependency = (table, sid)
        for collector in self.collectors:
            collector.add(dependency)
        return dependency

    def range_dependency(self, table, predicates):
        """Register a local dependency on the specified relationship predicate."""
        sid = dict(predicates).get("session_id")
        shape = tuple(name for name, _ in predicates)
        self.dependency_shapes.setdefault(table, set()).add(shape)
        tag = f"{table}#{predicates!r}"
        dependency = self.dependency(tag, sid)
        scope = self.store._scope
        scope.memory_versions.setdefault(dependency, 0)
        return dependency

    def projection_dependency(self, table, predicates, columns):
        """A relation projection changes only with membership or selected columns."""
        shape = tuple(name for name, _ in predicates)
        columns = tuple(sorted(columns))
        self.projection_shapes.setdefault(table, set()).add((shape, columns))
        tag = f"{table}@{(predicates, columns)!r}"
        dependency = self.dependency(tag, dict(predicates).get("session_id"))
        self.store._scope.memory_versions.setdefault(dependency, 0)
        return dependency

    def scene_association(self, table, sid, scene):
        """Read and register the maintained scene-association version."""
        dependency = self.dependency(f"{table}~scene:{scene!r}", sid)
        self.store._scope.memory_versions.setdefault(dependency, 0)
        return dependency

    def maintained_dependency(self, domain, sid, identity, parameter):
        """O(1) validity; only domains with a complete change protocol opt in."""
        if domain == "capabilities":
            return self.scene_association(parameter[0][0], sid, identity)
        if domain not in (
            "weight",
            "mechanism_index",
            "light_candidates",
            "light_sources",
            "light_result",
            "inventory",
            "container_members",
            "passage_index",
            "linked_conditions",
            "effect_roll_bonuses",
        ):
            raise ValueError("Unknown maintained field protocol")
        dependency = self.dependency(f"{domain}:{identity!r}", sid)
        self.store._scope.memory_versions.setdefault(dependency, 0)
        if domain == "light_result":
            for source in ("light_sources", "light_candidates"):
                self.store._scope.memory_versions.setdefault((f"{source}:{identity!r}", sid), 0)
        return dependency

    def _inventory_changes(self, table, old, new):
        """Invalidate affected owners along the changed object's ancestry only.

        Component membership and layout versions are checked by version();
        no owner list is scanned to propagate unrelated changes.
        """
        if table == "mechanical_components":
            for sid in {r["session_id"] for r in (old, new) if r is not None}:
                dep = ("inventory_components", sid)
                versions = self.store._scope.memory_versions
                versions[dep] = versions.get(dep, 0) + 1
            return
        if table in ("characters", "mechanical_actors", "actors"):
            if old is not None and new is not None:
                identity = ("session_id", "actor_id")
                if table == "characters":
                    relevant = (*identity, "effects_json")
                    if all(old[c] == new[c] for c in relevant):
                        return
                elif all(old[c] == new[c] for c in identity):
                    # Position, HP, actions and equipment metadata are not fields
                    # of InventoryState. Mechanical rows supply owner existence;
                    # preserve refusal if an update changes the JSON object shape.
                    if table == "actors" or all(
                        r["state_json"].lstrip().startswith("{") for r in (old, new)
                    ):
                        return
            for row in (old, new):
                if row is not None:
                    self._advance_field("inventory", row["session_id"], row["actor_id"])
            return
        rows = ()
        if table == "objects":
            columns = (
                "session_id",
                "object_id",
                "container_id",
                "carrier_id",
                "item_slug",
                "item_charges",
                "item_accessible",
                "item_attuned_actor_id",
                "state",
            )
            if old is not None and new is not None and all(old[c] == new[c] for c in columns):
                return
            rows = (old, new)
        elif table in ("object_durability", "object_openables", "door_locks"):
            if old is not None and new is not None:
                if (
                    table == "object_durability"
                    and all(old[c] == new[c] for c in ("session_id", "object_id"))
                    and (old["current_hp"] == 0) == (new["current_hp"] == 0)
                ):
                    return
                relevant = (
                    "barred"
                    if table == "object_openables"
                    else "locked"
                    if table == "door_locks"
                    else "current_hp"
                )
                if all(old[c] == new[c] for c in ("session_id", "object_id", relevant)):
                    return
            rows = tuple(
                self._object(r["session_id"], r["object_id"]) for r in (old, new) if r is not None
            )
        elif table == "instance_configs":
            for r in (old, new):
                if r is None:
                    continue
                sid, identity = r["session_id"], r["instance_id"]
                if r["domain"] == "actor":
                    self._advance_field("inventory", sid, identity)
                elif r["domain"] == "session":
                    dep = ("inventory_layout", sid)
                    versions = self.store._scope.memory_versions
                    versions[dep] = versions.get(dep, 0) + 1
            rows = tuple(
                self._object(r["session_id"], r["instance_id"])
                for r in (old, new)
                if r is not None and r["domain"] == "object"
            )
        owners = set()
        for row in rows:
            seen = set()
            while row is not None and row["object_id"] not in seen:
                seen.add(row["object_id"])
                if row["carrier_id"] is not None:
                    owners.add((row["session_id"], row["carrier_id"]))
                    break
                if row["container_id"] is None:
                    break
                row = self._object(row["session_id"], row["container_id"])
        for sid, actor in owners:
            self._advance_field("inventory", sid, actor)

    def _advance_field(self, domain, sid, identity):
        """Advance the named instance field's version in the current candidate."""
        dependency = (f"{domain}:{identity!r}", sid)
        versions = self.store._scope.memory_versions
        if dependency in versions:
            versions[dependency] += 1
            if domain in ("weight", "mechanism_index"):
                self.stats[
                    "weight_invalidations" if domain == "weight" else "mechanism_invalidations"
                ] += 1

    def _linked_condition_changes(self, old, new):
        """Invalidate only the owners of changed effect-linked condition evidence."""
        rows = tuple(
            row for row in (old, new) if row is not None and row["conditions_json"] is not None
        )
        columns = (
            "session_id",
            "target_id",
            "effect_id",
            "origin",
            "conditions_json",
            "concentration_id",
            "lifecycle_json",
            "expires_tick",
        )
        if len(rows) == 2 and all(old[column] == new[column] for column in columns):
            return
        for sid, actor in {(row["session_id"], row["target_id"]) for row in rows}:
            self._advance_field("linked_conditions", sid, actor)

    def _effect_roll_bonus_changes(self, old, new):
        """Invalidate the affected holder when a signed dice application changes."""
        from dnd5e_engine.evaluation_roll_bonus import is_bound_roll_bonus_effect

        owners = {
            (row["session_id"], row["target_id"])
            for row in (old, new)
            if row is not None and is_bound_roll_bonus_effect(row["effect_id"])
        }
        for sid, actor in owners:
            self._advance_field("effect_roll_bonuses", sid, actor)

    def _light_profile(self, row, config=None, hp=...):
        """Compare one object's ground geometry and effective shared-door closure."""
        if row is None:
            return None, None
        sid, oid = row["session_id"], row["object_id"]
        if config is None:
            config = self.select(
                "SELECT config_json FROM instance_configs "
                "WHERE session_id=? AND domain='object' AND instance_id=?",
                (sid, oid),
            ).fetchone()
            config = self.json(config[0]) if config else {}
        definition = self.json(config["definition"]) if config.get("definition") else None
        capabilities = {
            c["type"]: c["fields"]
            for c in (definition["fields"]["capabilities"]["tuple"] if definition else ())
        }
        spatial = capabilities.get("SpatialObject")
        durability = capabilities.get("Durability")
        destroyed = False
        if durability and durability["destruction_policy_ref"] == "disable_spatial_policy":
            if hp is ...:
                persisted = self.select(
                    "SELECT current_hp FROM object_durability WHERE session_id=? AND object_id=?",
                    (sid, oid),
                ).fetchone()
                hp = persisted[0] if persisted else None
            destroyed = hp == 0
        closed_door = row["state"] == "closed" and not destroyed
        declared, blocks = None, False
        if spatial is not None:
            state = "destroyed" if destroyed else "open" if row["state"] == "open" else "closed"
            props = spatial.get(state + "_properties", {}).get("fields", {})
            declared = props.get("light_opaque")
            blocks = spatial[state + "_blocks_movement"]
        ground = None
        if row["scene_id"] is not None and row["cell"] is not None:
            if declared or (declared is None and blocks):
                ground = (
                    row["scene_id"],
                    row["cell"],
                    row["orientation"],
                    spatial["footprint"],
                    "opaque" if declared else "uncertain",
                )
            elif declared is None and config.get("blocks_passage"):
                ground = (row["scene_id"], row["cell"], None, None, "uncertain")
        return ground, closed_door

    def _light_source_config(self, config):
        """Select configuration fields affecting light-source contributions."""
        definition = self.json(config["definition"]) if config.get("definition") else None
        return tuple(
            (
                c["type"],
                c["fields"]
                if c["type"] == "LightEmitter"
                else (
                    c["fields"]["light_transmission_open"],
                    c["fields"]["light_transmission_closed"],
                ),
            )
            for c in (definition["fields"]["capabilities"]["tuple"] if definition else ())
            if c["type"] in ("LightEmitter", "Container")
        )

    def _light_source_changes(self, rows):
        """Maintain source-collection versions for affected light contributions and scenes."""
        rows = [row for row in rows if row is not None]
        scenes_by_object = {}
        for row in rows:
            scenes_by_object.setdefault((row["session_id"], row["object_id"]), set()).add(
                self._scene_for(row)
            )
        checked, contributors = set(), set()
        for row in rows:
            sid, oid = row["session_id"], row["object_id"]
            if (sid, oid) not in checked:
                checked.add((sid, oid))
                scenes = scenes_by_object[(sid, oid)]
                no_visual = (
                    len(scenes) == 1
                    and None not in scenes
                    and all(self._cached_no_visual_members(sid, scene) for scene in scenes)
                )
                if self._has_subtree_light(sid, oid, visual_possible=not no_visual):
                    contributors.add(sid)
        if contributors:
            for sid, scene in {(r["session_id"], self._scene_for(r)) for r in rows}:
                if sid in contributors and scene is not None:
                    self._advance_field("light_sources", sid, scene)

    def _cached_no_visual_members(self, sid, scene):
        """Use a valid scene source field only when it proves zero visual members."""
        cached = self.get(("instance", sid, "scene", scene))
        if cached is None:
            return False
        for entry in cached[0].lighting.magic_anchors:
            if entry.parameter == ((), ()):
                return (
                    entry.stamps == tuple(self.version(d) for d in entry.dependencies)
                    and not entry.value[1].has_members
                )
        return False

    def _has_subtree_light(self, sid, oid, *, visual_possible=True):
        # Negative empty-container checks use indexed point buckets; do not start
        # a subtree walk or inspect any Scene members to rediscover no emitter.
        """Check object/subtree capability indices for a light source."""
        if self.select(
            "SELECT object_id FROM object_lights WHERE session_id=? AND object_id=?", (sid, oid)
        ).fetchone():
            return True
        if visual_possible and self._has_visual_emitter(sid, "object", oid):
            return True
        tables = ("object_lights",)
        if visual_possible:
            tables = (*tables, "target_visual_effects")
        if "magic_light_anchors" in self.columns:
            tables = (*tables, "magic_light_anchors")
            if self.select(
                "SELECT object_id FROM magic_light_anchors WHERE session_id=? AND object_id=?",
                (sid, oid),
            ).fetchone():
                return True
        if not self.select(
            "SELECT object_id FROM objects WHERE session_id=? AND container_id=?", (sid, oid)
        ).fetchone():
            return False
        return any(self._subtree_capabilities(sid, oid, tables=tables).values())

    def _light_door_scenes(self, sid, oid):
        """Read door scenes from the shared passage reverse index, including a valid empty
        result.
        """
        from .instance_data import passage_index

        return passage_index(self.store, sid).door_scenes.get(oid, ())

    def _passage_changes(self, table, old, new):
        """Compare Session passage configuration and advance its association version on
        relevant changes.
        """
        if table != "instance_configs":
            return
        # Only controlled layout writes inspect OLD/NEW persisted configuration.
        # Ordinary object writes do no parsing, hashing or passage enumeration.
        layouts = tuple(
            (r["session_id"], r["instance_id"], self.json(r["config_json"]).get("passages"))
            if r is not None and r["domain"] == "session"
            else None
            for r in (old, new)
        )
        if layouts[0] != layouts[1]:
            for sid in {layout[0] for layout in layouts if layout is not None}:
                self._advance_field("passage_index", sid, sid)

    def _light_candidate_changes(self, table, old, new):
        """Mutation-maintained source and geometry stamps, in the existing UoW.

        Sources follow moved subtrees/carriers and shading ancestors. Geometry
        follows ground blockers, opt-in Actor positions and both shared-door endpoints. No read
        validates the collected source/config leaves again.
        """
        if table in ("mechanical_scenes", "scene_instances"):
            if (
                table == "mechanical_scenes"
                and old is not None
                and new is not None
                and old["spatial_enabled"] == new["spatial_enabled"]
                and (
                    self.json(old["state_json"]).get("grid")
                    == self.json(new["state_json"]).get("grid")
                )
            ):
                return
            for row in (old, new):
                if row is not None:
                    self._advance_field("light_candidates", row["session_id"], row["scene_id"])
                    if table == "scene_instances":
                        self._advance_field("light_sources", row["session_id"], row["scene_id"])
            return
        if table == "object_lights":
            for row in (old, new):
                if row is not None:
                    sid = row["session_id"]
                    scene = self._scene_for(self._object(sid, row["object_id"]))
                    if scene is not None:
                        self._advance_field("light_sources", sid, scene)
            return
        if table == "target_visual_effects":
            for row in (old, new):
                if row is None or row["dim_radius_ft"] == 0:
                    continue
                sid, target_id = row["session_id"], row["target_id"]
                if row["target_kind"] == "creature":
                    actor = self.select(
                        "SELECT current_scene_id FROM actors WHERE session_id=? AND actor_id=?",
                        (sid, target_id),
                    ).fetchone()
                    scene = actor[0] if actor else None
                else:
                    scene = self._scene_for(self._object(sid, target_id))
                if scene is not None:
                    self._advance_field("light_sources", sid, scene)
            return
        if table == "spatial_light_effects":
            self._spatial_light_changes(row for row in (old, new) if row is not None)
            return
        if table == "magic_light_anchors":
            for row in (old, new):
                if row is not None and row["scene_id"] is not None:
                    self._advance_field("light_sources", row["session_id"], row["scene_id"])
            return
        if table == "visual_light_anchors":
            for row in (old, new):
                if row is not None and row["scene_id"] is not None:
                    self._advance_field("light_sources", row["session_id"], row["scene_id"])
            return
        if table == "actors":
            columns = ("session_id", "actor_id", "current_scene_id", "cell")
            if old is not None and new is not None and all(old[c] == new[c] for c in columns):
                return
            row = new if new is not None else old
            sid = row["session_id"]
            scenes = {r["current_scene_id"] for r in (old, new) if r is not None}
            self._light_actor_moved(sid, row["actor_id"], old, new)
            if not any(
                (f"light_sources:{s!r}", sid) in self.store._scope.memory_versions for s in scenes
            ):
                return
            for carried in self.select(
                "SELECT object_id FROM objects WHERE session_id=? AND carrier_id=?",
                (sid, row["actor_id"]),
            ):
                if self._has_subtree_light(sid, carried[0]):
                    for scene in scenes:
                        self._advance_field("light_sources", sid, scene)
            return
        configs = (None, None)
        hp = (..., ...)
        if table == "objects":
            columns = (
                "session_id",
                "object_id",
                "scene_id",
                "carrier_id",
                "container_id",
                "cell",
                "orientation",
                "state",
            )
            if old is not None and new is not None and all(old[c] == new[c] for c in columns):
                return
            rows = (old, new)
        elif table == "object_durability":
            if (
                old is not None
                and new is not None
                and (old["current_hp"] == 0) == (new["current_hp"] == 0)
            ):
                return
            rows = tuple(
                self._object(r["session_id"], r["object_id"]) if r else None for r in (old, new)
            )
            hp = tuple(r["current_hp"] if r else None for r in (old, new))
        elif table == "instance_configs":
            for r in (old, new):
                if r is not None and r["domain"] in ("session", "scene"):
                    sid = r["session_id"]
                    if r["domain"] == "scene":
                        self._advance_field("light_candidates", sid, r["instance_id"])
                        self._advance_field("light_sources", sid, r["instance_id"])
                    else:
                        # Controlled layout replacement; ordinary object updates
                        # never enumerate Session field metadata or Scene objects.
                        for dep in self.store._scope.memory_versions:
                            if dep[1] == sid and dep[0].startswith(
                                ("light_candidates:", "light_sources:")
                            ):
                                self.store._scope.memory_versions[dep] += 1
            row = new if new is not None else old
            if row["domain"] == "actor":
                self._light_actor_config_changed(row["session_id"], row["instance_id"], old, new)
                return
            if row["domain"] != "object":
                return
            obj = self._object(row["session_id"], row["instance_id"])
            rows = (obj, obj)
            configs = tuple(self.json(r["config_json"]) if r else {} for r in (old, new))
        else:
            return
        if table != "instance_configs" or self._light_source_config(
            configs[0]
        ) != self._light_source_config(configs[1]):
            self._light_source_changes(rows)
        if (
            table == "objects"
            and old is not None
            and new is not None
            and all(
                old[c] == new[c]
                for c in ("session_id", "object_id", "scene_id", "cell", "orientation", "state")
            )
        ):
            return  # Nonground ownership changes cannot change ground/door geometry.
        profiles = tuple(
            self._light_profile(r, c, h) for r, c, h in zip(rows, configs, hp, strict=True)
        )
        if profiles[0][0] != profiles[1][0]:
            for row in rows:
                if row is not None and row["scene_id"] is not None:
                    self._advance_field("light_candidates", row["session_id"], row["scene_id"])
        if profiles[0][1] != profiles[1][1]:
            for sid, oid in {
                (row["session_id"], row["object_id"]) for row in rows if row is not None
            }:
                for scene in self._light_door_scenes(sid, oid):
                    self._advance_field("light_candidates", sid, scene)

    def _light_actor_moved(self, sid, actor_id, old, new):
        """Dirty occupied scenes when an explicitly opaque actor moves or disappears."""
        scenes = {
            row["current_scene_id"]
            for row in (old, new)
            if row is not None and row["cell"] is not None
        }
        if self._has_visual_emitter(sid, "creature", actor_id):
            for scene in scenes:
                self._advance_field("light_sources", sid, scene)
        versions = self.store._scope.memory_versions
        observed = {scene for scene in scenes if (f"light_candidates:{scene!r}", sid) in versions}
        if not observed:
            return
        from .instance_data import actor_light_opaque

        if actor_light_opaque(self.store, sid, actor_id):
            for scene in observed:
                self._advance_field("light_candidates", sid, scene)

    def _has_visual_emitter(self, sid, kind, target_id):
        """Read emitter membership through the exact visual target's effect range."""
        return any(
            radius > 0
            for (radius,) in self.select(
                "SELECT dim_radius_ft FROM target_visual_effects WHERE session_id=? "
                "AND target_kind=? AND target_id=?",
                (sid, kind, target_id),
            )
        )

    def _light_actor_config_changed(self, sid, actor_id, old, new):
        """Dirty the actual occupied scene when its Actor opacity is configured or removed."""
        before, after = (
            row is not None and self.json(row["config_json"]).get("light_opaque") is True
            for row in (old, new)
        )
        if before == after:
            return
        position = self.select(
            "SELECT current_scene_id,cell FROM actors WHERE session_id=? AND actor_id=?",
            (sid, actor_id),
        ).fetchone()
        if position is not None and position["cell"] is not None:
            self._advance_field("light_candidates", sid, position["current_scene_id"])

    def _spatial_light_changes(self, rows):
        """Advance the light version specifically where an application changes or expires."""
        for row in rows:
            sid, oid = row["session_id"], row["object_id"]
            scene = row["fixed_scene_id"] or self._scene_for(self._object(sid, oid))
            if scene is not None:
                self._advance_field("light_sources", sid, scene)

    def _object(self, sid, oid):
        """Reuse an object row within one captured change."""
        memo = getattr(self, "_change_objects", None)
        if memo is not None and (sid, oid) in memo:
            return memo[sid, oid]
        row = self.select(
            "SELECT * FROM objects WHERE session_id=? AND object_id=?", (sid, oid)
        ).fetchone()
        if memo is not None:
            memo[sid, oid] = row
        return row

    def _weight_changes(self, table, old, new):
        """Invalidate object and old/new ancestor weights after weight, quantity or
        ownership changes.
        """
        roots = []
        if table == "objects":
            relevant = ("object_id", "session_id", "container_id", "item_slug")
            if old is not None and new is not None and all(old[c] == new[c] for c in relevant):
                return
            roots = [r for r in (old, new) if r is not None]
        elif table == "instance_configs":
            roots = [
                self._object(r["session_id"], r["instance_id"])
                for r in (old, new)
                if r is not None and r["domain"] == "object"
            ]
        seen = set()
        for row in roots:
            while row is not None:
                sid, oid = row["session_id"], row["object_id"]
                if (sid, oid) in seen:
                    # The two roots can share ancestors but have different parents.
                    break
                seen.add((sid, oid))
                self._advance_field("weight", sid, oid)
                row = self._object(sid, row["container_id"]) if row["container_id"] else None
        # A relocation's old/new root has the same ID, but both ancestor chains
        # must be invalidated. Start the new parent independently.
        if table == "objects" and new is not None and new["container_id"] is not None:
            row = self._object(new["session_id"], new["container_id"])
            while row is not None and (row["session_id"], row["object_id"]) not in seen:
                sid, oid = row["session_id"], row["object_id"]
                seen.add((sid, oid))
                self._advance_field("weight", sid, oid)
                row = self._object(sid, row["container_id"]) if row["container_id"] else None

    def _container_members_changes(self, table, old, new):
        """Invalidate direct member tuples only when a parent relationship changes."""
        if table != "objects":
            return
        if (
            old is not None
            and new is not None
            and all(
                old[c] == new[c] for c in ("session_id", "object_id", "container_id", "item_slug")
            )
        ):
            return
        for row in (old, new):
            if row is not None and row["container_id"] is not None:
                self._advance_field("container_members", row["session_id"], row["container_id"])

    def _subtree_capabilities(self, sid, oid, *, tables=("object_lights", "object_mechanisms")):
        """Only the moving subtree, through parent/member buckets; no Scene walk.

        These are derived contributions, not a second writable location record.
        BEFORE object deletion captures them before cascaded capability deletion.
        """
        found = {table: set() for table in tables}
        seen, pending = set(), [oid]
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            self.stats["capability_nodes"] += 1
            for table, members in found.items():
                present = (
                    self._has_visual_emitter(sid, "object", current)
                    if table == "target_visual_effects"
                    else self.select(
                        f"SELECT object_id FROM {table} WHERE session_id=? AND object_id=?",
                        (sid, current),
                    ).fetchone()
                )
                if present:
                    members.add(current)
            pending.extend(
                r[0]
                for r in self.select(
                    "SELECT object_id FROM objects WHERE session_id=? AND container_id=?",
                    (sid, current),
                )
            )
        return found

    def _patch_scene_members(self, table, sid, scene, added=(), removed=()):
        """Patch a loaded association and its stamp in the same sparse candidate.

        A missing/evicted field stays cold. Never turn an invalid old field into a
        valid one. Other fields of the owner and all old references stay intact.
        """
        if scene is None:
            return
        dependency = (f"{table}~scene:{scene!r}", sid)
        versions = self.store._scope.memory_versions
        before = self.version(dependency)
        if dependency in versions:
            versions[dependency] += 1
        key = ("instance", sid, "scene", scene)
        cached = self.get(key)
        if cached:
            owner = cached[0]
            entries = []
            for entry in owner.objects.capabilities:
                if entry.parameter == ((table,), ()) and entry.stamps == (before,):
                    value = tuple(sorted((set(entry.value) - set(removed)) | set(added)))
                    entry = replace(entry, value=value, stamps=(self.version(dependency),))
                    self.stats["capability_patches"] += 1
                entries.append(entry)
            owner = replace(owner, objects=replace(owner.objects, capabilities=tuple(entries)))
            self.put(key, (owner, *cached[1:]))
        if table == "object_mechanisms":
            self._advance_field("mechanism_index", sid, scene)

    def _scene_for(self, row):
        """Resolve only a changed row's position chain; no JSON or entity scan."""
        if row is None:
            return None
        memo = getattr(self, "_change_scenes", None)
        key = tuple(
            row[column]
            for column in ("session_id", "object_id", "scene_id", "carrier_id", "container_id")
        )
        if memo is not None and key in memo:
            return memo[key]
        sid, seen = row["session_id"], set()
        while row is not None and row["object_id"] not in seen:
            seen.add(row["object_id"])
            if row["scene_id"] is not None:
                scene = row["scene_id"]
                break
            if row["carrier_id"] is not None:
                actor = self.select(
                    "SELECT current_scene_id FROM actors WHERE session_id=? AND actor_id=?",
                    (sid, row["carrier_id"]),
                ).fetchone()
                scene = actor[0] if actor else None
                break
            row = self._object(sid, row["container_id"]) if row["container_id"] else None
        else:
            scene = None
        if memo is not None:
            memo[key] = scene
        return scene

    def _association_changes(self, table, old, new):
        """Maintain scene membership after object, carrier or capability changes."""
        if table == "objects":
            columns = ("scene_id", "container_id", "carrier_id", "object_id")
            if old is not None and new is not None and all(old[c] == new[c] for c in columns):
                return
            sid = (new if new is not None else old)["session_id"]
            before, after = self._scene_for(old), self._scene_for(new)
            if before == after:
                return  # Pose/shading consumers track actual selected facts.
            row = new if new is not None else old
            for capability, members in self._subtree_capabilities(sid, row["object_id"]).items():
                if members:
                    self._patch_scene_members(capability, sid, before, removed=members)
                    self._patch_scene_members(capability, sid, after, added=members)
        elif table == "actors":
            if (
                old is not None
                and new is not None
                and old["current_scene_id"] == new["current_scene_id"]
            ):
                return
            row = new if new is not None else old
            sid = row["session_id"]
            for carried in self.select(
                "SELECT object_id FROM objects WHERE session_id=? AND carrier_id=?",
                (sid, row["actor_id"]),
            ):
                for capability, members in self._subtree_capabilities(sid, carried[0]).items():
                    if members:
                        self._patch_scene_members(
                            capability,
                            sid,
                            old["current_scene_id"] if old else None,
                            removed=members,
                        )
                        self._patch_scene_members(
                            capability, sid, new["current_scene_id"] if new else None, added=members
                        )
        elif table in ("object_lights", "object_mechanisms"):
            if old is not None and new is not None and old["object_id"] == new["object_id"]:
                return
            for row in (old, new):
                if row is not None:
                    obj = self._object(row["session_id"], row["object_id"])
                    scene = self._scene_for(obj)
                    if scene is not None:
                        self._patch_scene_members(
                            table,
                            row["session_id"],
                            scene,
                            added=(row["object_id"],) if row is new else (),
                            removed=(row["object_id"],) if row is old else (),
                        )
        elif table == "instance_configs":
            for row in (old, new):
                if row is not None and row["domain"] == "object":
                    sid, oid = row["session_id"], row["instance_id"]
                    if self.select(
                        "SELECT object_id FROM object_mechanisms "
                        "WHERE session_id=? AND object_id=?",
                        (sid, oid),
                    ).fetchone():
                        scene = self._scene_for(self._object(sid, oid))
                        if scene is not None:
                            self._advance_field("mechanism_index", sid, scene)

    def version(self, dependency):
        """Read the current generation and relevant composite dependency version."""
        scope = self.store._scope
        versions = scope.memory_versions if scope is not None else self.versions
        table, sid = dependency
        if table.startswith("light_result:"):
            identity = table.partition(":")[2]
            return (
                self.generation,
                versions.get(("light_sources:" + identity, sid), 0),
                versions.get(("light_candidates:" + identity, sid), 0),
            )
        if table.startswith("inventory:"):
            return (
                self.generation,
                versions.get(dependency, 0),
                versions.get(("inventory_components", sid), 0),
                versions.get(("mechanical_actors:membership", sid), 0),
                versions.get(("inventory_layout", sid), 0),
            )
        return (self.generation, versions.get((table, sid), 0))

    def get(self, key):
        """Read candidate pending values first, then the bounded published cache."""
        scope = self.store._scope
        if key in scope.memory_pending:
            return scope.memory_pending[key]
        if key in self.values:
            self.values.move_to_end(key)
            return self.values[key]
        return None

    def in_current_read(self, sid):
        """Whether this scope can expose current, rather than fixed, item details."""
        scope = self.store._scope
        coordinator = self.store._coordinator
        return (
            scope is not None
            and not scope.write
            and scope.commit_generation == coordinator.commit_generation
            and scope.recovery_generation == coordinator.recovery_generation
            and scope.recovery_generations.get(sid, 0)
            == coordinator.recovery_generations.get(sid, 0)
        )

    def active_item(self, row):
        """Reuse one bounded current item identity across runtime associations."""
        scope = self.store._scope
        if scope is None or scope.write or row["item_slug"] is None:
            raise StateMachineError("invalid_transaction", "Expected current portable item read")
        key = (row["session_id"], row["object_id"])
        item = self.item_refs.get(key)
        if item is None:
            item = ActiveItem(self, row)
            self.item_refs[key] = item
        return item

    def put(self, key, value):
        """Place a value in the current candidate's pending publication set."""
        self.store._scope.memory_pending[key] = value

    def json(self, encoded):
        """Content-keyed parsed fact input; callers receive an isolated value."""
        if self.store._scope is None:
            with self.store.transaction():
                return self.json(encoded)
        key = ("json", encoded)
        cached = self.get(key)
        if cached is None:
            value = json.loads(encoded)
            self.stats["json_parses"] += 1
            dependencies = tuple(
                ("__scope__", sid) for sid in sorted(self.store._scope.memory_sessions)
            )
            cached = (value, None, dependencies, ())
            self.put(key, cached)
        return deepcopy(cached[0])

    def model_json(self, schema, encoded):
        """Reuse pure schema decoding; domain/OCC/binding checks still run.

        The encoded content and schema identity fully determine this value. The
        returned model is detached, including nested fields; callers can prepare
        new candidates without changing any prior input.
        """
        if self.store._scope is None:
            with self.store.transaction():
                return self.model_json(schema, encoded)
        key = ("model-json", schema, encoded)
        cached = self.get(key)
        if cached is None:
            validate = getattr(schema, "model_validate_json", None) or schema.validate_json
            value = validate(encoded)
            self.stats["model_parses"] += 1
            dependencies = tuple(
                ("__scope__", sid) for sid in sorted(self.store._scope.memory_sessions)
            )
            cached = (value, None, dependencies, ())
            self.put(key, cached)
        return deepcopy(cached[0])

    def remember(self, key, value):
        # Bound both entry count and scalar payload; no world/history preload.
        """Retain a cache entry subject to payload and entry-count eviction budgets."""
        if key[0] == "instance":
            from .runtime_instances import retained_size

            size = retained_size(value[0])
        else:
            size = value.size if isinstance(value, Range) else len(repr(value).encode("utf-8"))
        size += len(repr(key).encode("utf-8"))
        if key in self.values:
            self.forget(key)
        if size <= self.byte_limit:
            self.values[key], self.sizes[key] = value, size
            if isinstance(value, Range):
                self.range_keys.setdefault(value.table, set()).add(key)
                shape = tuple(name for name, _ in key[2])
                shapes = self.range_shapes.setdefault(value.table, {})
                shapes[shape] = shapes.get(shape, 0) + 1
            self.bytes += size
        while len(self.values) > self.capacity or self.bytes > self.byte_limit:
            self.forget(next(iter(self.values)))

    def forget(self, key):
        """Remove an entry and update budget and relationship-shape accounting."""
        self.values.pop(key)
        self.bytes -= self.sizes.pop(key)
        if key[0] == "range":
            self.range_keys[key[1]].discard(key)
            shape = tuple(name for name, _ in key[2])
            count = self.range_shapes[key[1]][shape] - 1
            if count:
                self.range_shapes[key[1]][shape] = count
            else:
                del self.range_shapes[key[1]][shape]

    def trim_versions(self):
        """Trim version records without live dependencies when the threshold is reached."""
        if len(self.versions) <= self.capacity * 32:
            return
        alive = set()
        for key, value in self.values.items():
            if isinstance(value, Range):
                tag = f"{value.table}#{value.predicates!r}"
                alive.add((tag, dict(value.predicates).get("session_id")))
            else:
                alive.update(value[1] if key[0] == "parsed" else value[2])
        # Inventory's scalar stamp incorporates these existing shared versions.
        # Keep them while any retained owner (or enclosing reader) uses the stamp.
        inventory_sessions = {sid for name, sid in alive if name.startswith("inventory:")}
        light_fields = [
            (name.partition(":")[2], sid) for name, sid in alive if name.startswith("light_result:")
        ]
        alive.update(
            (source + ":" + identity, sid)
            for identity, sid in light_fields
            for source in ("light_sources", "light_candidates")
        )
        alive.update(
            (name, sid)
            for sid in inventory_sessions
            for name in (
                "inventory_components",
                "mechanical_actors:membership",
                "inventory_layout",
            )
        )
        self.versions = VersionMap((d, self.versions.get(d, 0)) for d in alive)
        # Hysteresis: leave at least half a budget of new metadata before the
        # next full prune. Otherwise release rebuildable caches, never prune N
        # entries again on every following operation close to the high watermark.
        if len(self.versions) > self.capacity * 16:
            self.clear()

    def invalidate_table(self, table):
        """Controlled REPLACE compatibility: SQLite may omit delete callbacks."""
        scope = self.store._scope
        for key in tuple(self.range_keys.get(table, ())):
            self.forget(key)
        scope.memory_pending = {
            key: value
            for key, value in scope.memory_pending.items()
            if not (key[0] == "range" and key[1] == table)
        }
        for dependency in scope.memory_versions:
            name = dependency[0]
            if (
                name == table
                or name.startswith((table + "#", table + ":", table + "@"))
                or table in ("objects", "actors")
                and name.startswith(("object_lights~scene:", "object_mechanisms~scene:"))
                or table in ("objects", "instance_configs")
                and name.startswith("weight:")
                or table == "instance_configs"
                and name.startswith("passage_index:")
                or table in ("objects", "actors", "instance_configs", "object_mechanisms")
                and name.startswith("mechanism_index:")
                or table in ("object_lights", "object_mechanisms")
                and name.startswith(table + "~scene:")
                or table in ("objects", "instance_configs", "object_durability")
                and name.startswith("light_candidates:")
                or table
                in (
                    "objects",
                    "actors",
                    "object_lights",
                    "object_durability",
                    "instance_configs",
                    "mechanical_scenes",
                    "scene_instances",
                )
                and name.startswith(("light_sources:", "light_candidates:", "light_result:"))
                or table
                in (
                    "objects",
                    "actors",
                    "characters",
                    "mechanical_actors",
                    "instance_configs",
                    "object_durability",
                    "object_openables",
                    "door_locks",
                )
                and name.startswith("inventory:")
            ):
                scope.memory_versions[dependency] += 1

    def changed(self, table, kind, *values):
        """Capture OLD/NEW rows and maintain candidate versions, weights, inventory, lights
        and associations.
        """
        scope = self.store._scope
        if scope is None:
            # Raw private connection maintenance cannot leave apparently valid RAM.
            self.clear()
            return 0
        count = len(self.columns[table])
        old = None if kind == "INSERT" else Record(self.columns[table], values[:count])
        new = None if kind == "DELETE" else Record(self.columns[table], values[count:])
        if kind == "UPDATE" and values[:count] == values[count:]:
            return 0
        collectors, self.collectors = self.collectors, []
        previous_objects = getattr(self, "_change_objects", None)
        previous_scenes = getattr(self, "_change_scenes", None)
        # The synchronous callback does no domain writes. Share immutable point
        # reads between its source/ancestor maintenance passes, never across a
        # statement or candidate stage. Nested trigger callbacks get their own memo.
        self._change_objects = {}
        self._change_scenes = {}
        try:
            self._passage_changes(table, old, new)
            self._weight_changes(table, old, new)
            self._container_members_changes(table, old, new)
            self._association_changes(table, old, new)
            self._light_candidate_changes(table, old, new)
            self._inventory_changes(table, old, new)
            if table == "ongoing_effects":
                self._linked_condition_changes(old, new)
                self._effect_roll_bonus_changes(old, new)
        finally:
            self.collectors = collectors
            self._change_objects = previous_objects
            self._change_scenes = previous_scenes
        sessions = {
            row["session_id"] if "session_id" in self.columns[table] else None
            for row in (old, new)
            if row is not None
        }
        for sid in sessions:
            if sid is not None:
                scope.memory_sessions.add(sid)
            dep = (table, sid)
            scope.memory_versions[dep] = scope.memory_versions.get(dep, 0) + 1
        if None not in sessions:
            dep = (table, None)
            scope.memory_versions[dep] = scope.memory_versions.get(dep, 0) + 1
        primary = self.primary[table]
        if old is None or new is None or any(old[k] != new[k] for k in primary):
            for sid in sessions | {None}:
                dep = (table + ":membership", sid)
                scope.memory_versions[dep] = scope.memory_versions.get(dep, 0) + 1
        scope.memory_changes.append((table, old, new))
        affected = set()
        for shape in self.dependency_shapes.get(table, ()):
            for row in (old, new):
                if row is not None:
                    predicates = tuple((name, row[name]) for name in shape)
                    tag = f"{table}#{predicates!r}"
                    affected.add((tag, dict(predicates).get("session_id")))
        for dependency in affected:
            if dependency in scope.memory_versions:
                scope.memory_versions[dependency] += 1
        for shape, columns in self.projection_shapes.get(table, ()):
            if (
                old is not None
                and new is not None
                and all(old[c] == new[c] for c in (*shape, *columns))
            ):
                continue
            affected = {
                tuple((name, row[name]) for name in shape) for row in (old, new) if row is not None
            }
            for predicates in affected:
                dependency = (
                    f"{table}@{(predicates, columns)!r}",
                    dict(predicates).get("session_id"),
                )
                if dependency in scope.memory_versions:
                    scope.memory_versions[dependency] += 1
        return 0

    def select(self, sql, parameters):
        """Serve a recognized query from the scope's fixed RAM facts when possible.

        Register the actual table/range dependencies, apply isolated pending changes and
        cold-load a missing range consistently with the pinned SQLite read. Unsupported
        query shapes retain their SQL path. This does not bypass the public caller's
        authorization or turn a loaded historical range into current published state.
        """
        self.guard(_session_parameter(sql, parameters))
        simple = _simple(
            sql, parameters, {t: c for t, c in self.columns.items() if self.primary[t]}
        )
        if simple:
            table, predicates, selected, ordering = simple
            sid = dict(predicates).get("session_id")
            self.projection_dependency(table, predicates, (*selected, *ordering))
            key = ("range", table, predicates)
            relation = self.get(key)
            if relation is None and len(predicates) <= 8:
                # Reuse a loaded wider range through identity/relationship buckets.
                # Looking up query shapes does not enumerate unrelated entities.
                for size in range(len(predicates) - 1, 0, -1):
                    for subset in combinations(predicates, size):
                        wider = self.get(("range", table, subset))
                        extra = dict(set(predicates) - set(subset))
                        if wider is not None and any(c in wider.indices for c in extra):
                            relation = wider
                            break
                    if relation is not None:
                        break
            if relation is None:
                where = " AND ".join(f'"{name}" IS ?' for name, _ in predicates)
                cursor = self.store._conn.execute(
                    f'SELECT * FROM "{table}" WHERE {where}', tuple(v for _, v in predicates)
                )
                rows = tuple(cursor.fetchall())
                relation = Range(
                    table,
                    predicates,
                    rows,
                    self.primary[table],
                    len(self.store._scope.memory_changes),
                )
                self.put(key, relation)
                self.stats["cold_queries"] += 1
                self.stats["cold_rows"] += len(rows)
            else:
                self.stats["hits"] += 1
            rows = relation.read(predicates, self.store._scope.memory_changes, self.stats)
            if ordering:
                rows = sorted(
                    rows, key=lambda row: tuple((row[c] is not None, row[c]) for c in ordering)
                )
            return Rows(
                tuple(Record(selected, tuple(row[c] for c in selected)) for row in rows),
                description=tuple((c, None, None, None, None, None, None) for c in selected),
            )
        key = ("query", sql, tuple(parameters))
        cached = self.get(key)
        if cached is not None:
            rows, description, dependencies, stamps = cached
            if stamps == tuple(self.version(d) for d in dependencies):
                for table, sid in dependencies:
                    self.dependency(table, sid)
                self.stats["hits"] += 1
                return Rows(rows, description=description)
        tables = set()

        def authorize(action, table, column, database, trigger):
            """Restrict readable tables and capture actual query dependencies through
            SQLite authorization.
            """
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                return sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_READ and table in self.columns:
                tables.add(table)
            return sqlite3.SQLITE_OK

        # Statement caching must not suppress dependency collection on a miss.
        self.store._conn.set_authorizer(authorize)
        try:
            cursor = self.store._conn.execute(sql, parameters)
            description = cursor.description
            names = tuple(c[0] for c in description)
            rows = tuple(Record(names, row) for row in cursor.fetchall())
        finally:
            self.store._conn.set_authorizer(None)
        sid = _session_parameter(sql, parameters)
        dependencies = tuple(sorted((table, sid) for table in tables))
        point = _query_range(sql, parameters, self.columns)
        if point is not None and tables == {point[0]}:
            dependencies = (self.range_dependency(point[0], point[1]),)
        if not dependencies:
            dependencies = tuple(
                ("__scope__", s) for s in sorted(self.store._scope.memory_sessions)
            )
        for table, session in dependencies:
            self.dependency(table, session)
        for row in rows:
            if "session_id" in row.keys():  # noqa: SIM118
                self.guard(row["session_id"])
        self.stats["cold_queries"] += 1
        self.stats["cold_rows"] += len(rows)
        self.put(
            key, (rows, description, dependencies, tuple(self.version(d) for d in dependencies))
        )
        return Rows(rows, description=description)

    def publish(self, scope):
        """No SQL, domain work or callbacks during current-fact publication."""
        for table, old, new in scope.memory_changes:
            if table != "objects":
                continue
            row = new if new is not None else old
            if row is None:
                continue
            key = (row["session_id"], row["object_id"])
            item = self.item_refs.get(key)
            if item is not None:
                if new is None or new["item_slug"] is None:
                    item._invalidate()
                    del self.item_refs[key]
                else:
                    item._publish(new)
        # Resolve changed query shapes by their indexed predicate values. The
        # number of entities in a loaded range never affects publication work.
        shapes = {table: set(signatures) for table, signatures in self.range_shapes.items()}
        for key in scope.memory_pending:
            if key[0] == "range":
                shapes.setdefault(key[1], set()).add(tuple(name for name, _ in key[2]))
        changed = {}
        for number, (table, old, new) in enumerate(scope.memory_changes):
            for shape in shapes.get(table, ()):
                for row in (old, new):
                    if row is not None:
                        key = ("range", table, tuple((name, row[name]) for name in shape))
                        relation = self.get(key)
                        if relation is not None and number >= relation.stage:
                            changed.setdefault(key, {})[number] = (old, new)
        for key, edits in changed.items():
            relation = self.get(key)
            for old, new in edits.values():
                relation.apply(old, new)
                self.stats["published_rows"] += 1
            relation.stage = 0
            scope.memory_pending[key] = relation
        for key, value in scope.memory_pending.items():
            if isinstance(value, Range):
                value.stage = 0
            self.remember(key, value)
        self.versions = scope.memory_versions.fork()
        self.trim_versions()
        self.stats["publications"] += int(bool(scope.memory_changes))

    def accept_read(self, scope):
        """Accept cache values and version roots from a valid fixed read scope."""
        for key, value in scope.memory_pending.items():
            if isinstance(value, Range):
                value.stage = 0
            self.remember(key, value)
        self.versions = scope.memory_versions.fork()
        self.trim_versions()


def _session_parameter(sql, parameters):
    """Locate the Session identity in query parameters."""
    match = re.search(r"\bsession_id\s*=\s*\?", sql, re.I)
    if match is None or not isinstance(parameters, (tuple, list)):
        return None
    index = sql[: match.end()].count("?") - 1
    return parameters[index] if index < len(parameters) else None


def _references(value, sid):
    """Recursively test whether a parsed value references the Session."""
    if isinstance(value, (tuple, frozenset)):
        return any(_references(v, sid) for v in value)
    return value == sid


def _query_range(sql, parameters, columns):
    """Track a scalar/expression projection by its exact single-table range."""
    match = re.fullmatch(
        r"SELECT\s+.+?\s+FROM\s+(\w+)(?:\s+(?:AS\s+)?(\w+))?\s+WHERE\s+(.+)",
        sql.strip(),
        re.I | re.S,
    )
    if match is None or match[1] not in columns:
        return None
    table, alias, where = match.groups()
    if alias:
        where = re.sub(rf"\b{re.escape(alias)}\.", "", where)
    start = sql.upper().rfind("WHERE")
    offset = sql[:start].count("?")
    simple = _simple(f"SELECT * FROM {table} WHERE {where}", parameters[offset:], columns)
    return simple[:2] if simple is not None else None


class RuntimeConnection:
    """Internal record access, including all legacy domain callers and writes."""

    def __init__(self, store):
        """Bind the controlled connection to its sole Store."""
        self.store = store

    def __getattr__(self, name):
        """Delegate supported attributes to the underlying connection."""
        return getattr(self.store._conn, name)

    def execute(self, sql, parameters=()):
        """Execute SQL through the Store's controlled scope and mutation tracking.

        Recognized reads may use consistent RAM ranges. Writes enter incremental
        persistence and invalidate stage-local memoization. Savepoint rollback restores
        matching sparse facts, owner fields and version roots; a statement failure marks
        the scope unusable until the enclosing rollback restores it. Direct transaction
        control remains with the Store, including unknown-COMMIT and postcommit-
        publication handling.
        """
        store = self.store
        store.ensure_open()
        operation = sql.lstrip().split(None, 1)[0].upper()
        # Existing participants RELEASE savepoints in finally blocks. Releasing
        # is cleanup, not recovery: keep the failed flag and refuse outer COMMIT.
        # Blocking cleanup would mask the original SQLite/storage_error exception.
        if store._scope is not None and operation not in {"ROLLBACK", "RELEASE"}:
            store._scope.check_usable()
        if operation in {"BEGIN", "COMMIT", "END"} or (
            operation == "ROLLBACK" and not re.match(r"ROLLBACK\s+TO\b", sql, re.I)
        ):
            raise StateMachineError("invalid_transaction", "Transaction control belongs to Store")
        if operation in {"SELECT", "WITH"} and store._scope is None:
            with store.transaction():
                return store.memory.select(sql, parameters)
        if operation in {"SELECT", "WITH"}:
            store.memory.guard()
            return store.memory.select(sql, parameters)
        if (
            operation in {"INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER"}
            and store._scope is None
        ):
            try:
                with store.transaction(write=True):
                    return self.execute(sql, parameters)
            except StateMachineError as exc:
                # Preserve the internal raw-record interface's SQLite constraint
                # errors. Public domain APIs already own explicit Store scopes.
                if exc.code == "storage_error" and isinstance(exc.__cause__, sqlite3.Error):
                    raise exc.__cause__ from None
                raise
        if operation in {"INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER"}:
            store.require_write()
            store.begin_persistence()
            replacement = re.match(
                r"(?:INSERT\s+OR\s+REPLACE\s+INTO|REPLACE\s+INTO)\s+(\w+)", sql, re.I
            )
            if replacement:
                store.memory.invalidate_table(replacement[1])
        scope = store._scope
        if operation == "SAVEPOINT":
            scope.memory_savepoints.append(
                (
                    sql.split()[-1],
                    dict(scope.memory_pending),
                    scope.memory_versions.fork(),
                    len(scope.memory_changes),
                    scope.statement_failed,
                )
            )
        try:
            cursor = store._conn.execute(sql, parameters)
        except BaseException:
            # SQLite ABORT, FAIL and ROLLBACK differ in what remains in SQL.
            # Captured candidates cannot be trusted until a matching rollback.
            if scope is not None and scope.write:
                scope.statement_failed = True
                scope.read_memo.clear()
            raise
        if operation == "ROLLBACK" and " TO " in f" {sql.upper()} ":
            name = sql.split()[-1]
            i = next(
                i
                for i in range(len(scope.memory_savepoints) - 1, -1, -1)
                if scope.memory_savepoints[i][0] == name
            )
            _, pending, versions, changes, failed = scope.memory_savepoints[i]
            scope.memory_pending, scope.memory_versions = dict(pending), versions.fork()
            scope.statement_failed = failed
            del scope.memory_changes[changes:]
            del scope.memory_savepoints[i + 1 :]
            scope.read_memo.clear()
            scope.derived_pending.clear()
        elif operation == "RELEASE":
            name = sql.split()[-1]
            i = next(
                i
                for i in range(len(scope.memory_savepoints) - 1, -1, -1)
                if scope.memory_savepoints[i][0] == name
            )
            del scope.memory_savepoints[i:]
        elif operation in {"CREATE", "DROP", "ALTER"}:
            store.memory.clear()
            if re.match(r"(?:CREATE|DROP|ALTER)\s+(?:TEMP\s+)?TABLE\b", sql, re.I):
                store.memory.install()
        return cursor

    def commit(self):
        """Reject independent commit; the outer Store owns transaction completion."""
        raise StateMachineError("invalid_transaction", "Commit belongs to the outer scope")

    def rollback(self):
        """Reject independent rollback; the outer Store owns transaction completion."""
        raise StateMachineError("invalid_transaction", "Rollback belongs to the outer scope")

    def executemany(self, sql, parameters):
        """Execute each statement in the shared write scope, retaining failures and
        clearing memoized reads.
        """
        count = 0
        if self.store._scope is None:
            with self.store.transaction(write=True):
                return self.executemany(sql, parameters)
        try:
            for values in parameters:
                count += self.execute(sql, values).rowcount
        except BaseException:
            self.store._scope.statement_failed = True
            self.store._scope.read_memo.clear()
            raise
        return Rows(rowcount=count)

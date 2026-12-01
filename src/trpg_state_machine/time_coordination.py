"""Runtime coordination. Ports own deadlines and rules; WorldFacts owns time."""

from dataclasses import dataclass
from fractions import Fraction
from typing import Protocol

from .errors import StateMachineError
from .game_time import AdvanceGameTime
from .time_binding import TimeBinding, integer
from .time_waits import DomainTimeWait, TimeWaitReference, TimeWaits


@dataclass(frozen=True, slots=True)
class AdvanceSessionTime:
    """Request bounded advancement through unified time coordination."""

    target_tick: int
    source: str = "manual"
    generation: int | None = None
    driver_token: str | None = None
    budget: int = 8


@dataclass(frozen=True, slots=True)
class SetTimeRunning:
    """Request explicit time mode/rate control."""

    action: str
    rate_numerator: int | None = None
    rate_denominator: int | None = None


def validate_time_operation(op):
    """Validate supported time operations and integer parameters."""
    if type(op) is AdvanceSessionTime:
        integer(op.target_tick, "target_tick", code="invalid_operation")
        integer(op.budget, "budget", minimum=1, maximum=16, code="invalid_operation")
        if op.source not in ("manual", "activity", "realtime"):
            raise StateMachineError("invalid_operation", "Unknown time source")
        if op.source == "realtime":
            integer(op.generation, "generation", code="invalid_operation")
            if type(op.driver_token) is not str or not op.driver_token:
                raise StateMachineError("invalid_operation", "Realtime requires driver ownership")
        elif op.generation is not None or op.driver_token is not None:
            raise StateMachineError("invalid_operation", "Only realtime carries driver identity")
    else:
        if op.action not in ("start", "pause", "rate", "cancel"):
            raise StateMachineError("invalid_operation", "Unknown time control")
        if (op.rate_numerator is None) != (op.rate_denominator is None):
            raise StateMachineError("invalid_operation", "Provide both rate fields")
        if op.rate_numerator is not None:
            for name in ("rate_numerator", "rate_denominator"):
                integer(getattr(op, name), name, minimum=1, code="invalid_operation")
        if op.action == "rate" and op.rate_numerator is None:
            raise StateMachineError("invalid_operation", "Rate must be explicit")
        if op.action in ("pause", "cancel") and op.rate_numerator is not None:
            raise StateMachineError("invalid_operation", "This control has no rate")


@dataclass(frozen=True, slots=True)
class DueResult:
    """Return one consumer's settled boundary events and progress outcome."""

    events: tuple = ()
    status: str = "continue"  # waiting / interrupted end this short transaction
    reason: str | None = None
    wait: DomainTimeWait | None = None


class TimeBoundaryConsumer(Protocol):
    """Internal domain port. Reads current authoritative state on every call.

    settle_one handles one bounded item at/before committed time, including late
    additions, or returns waiting/interrupted. It must not perform external I/O.
    Persist external work in this transaction; resume with another time command.
    """

    def next_boundary(self, session_id, package) -> int | None:
        """Return the consumer's next time boundary."""
        ...

    def settle_one(self, row, package, command_id) -> DueResult:
        """Settle one bounded consumer time boundary."""
        ...


@dataclass(frozen=True, slots=True)
class TimeSync:
    """Expose current time mode, progress and pending synchronization work."""

    committed_tick: int
    estimated_target_tick: int
    display_base_tick: int
    display_fraction_numerator: int
    display_fraction_denominator: int
    rate_numerator: int | None
    rate_denominator: int | None
    state: str
    generation: int
    world_version: int
    pending_target_tick: int | None
    progress_status: str | None
    progress_reason: str | None
    schema_version: str = "session-time-sync/1"
    time_wait: TimeWaitReference | None = None


class SessionTime:
    """Coordinate the sole world clock, bounded consumers, waits and attached drivers."""

    def __init__(self, runtime, world, effects):
        """Bind unified time coordination, consumers, waits and driver registry."""
        self.runtime, self.world, self.effects = runtime, world, effects
        self.store = runtime.store
        from .effect_time import EffectTimeConsumer
        from .item_recharge import ItemRechargeTimeConsumer
        from .light_fuel import LightFuelTimeConsumer

        self.consumers = {
            "mechanisms": world.objects.mechanisms,
            "effects": EffectTimeConsumer(runtime, world),
            "light_fuel": LightFuelTimeConsumer(world),
            "item_recharge": ItemRechargeTimeConsumer(world),
            "spell_casts": world.spell_casts,
        }
        self.drivers = {}
        self.waits = TimeWaits(self)
        # Hosts may choose an order for due groups that require explicit dependency handling.
        self.resolve_simultaneous = None

    @property
    def db(self):
        """Return the unified time connection."""
        return self.store.connection

    def run(self, sid):
        """Read persisted time mode, defaulting to paused when absent."""
        row = self.db.execute(
            "SELECT * FROM session_time_runs WHERE session_id=?", (sid,)
        ).fetchone()
        return (
            dict(row)
            if row
            else dict(
                mode="paused",
                rate_numerator=None,
                rate_denominator=None,
                generation=0,
                remainder="0",
            )
        )

    def progress(self, sid):
        """Read persisted time advancement progress."""
        return self.db.execute(
            "SELECT * FROM session_time_progress WHERE session_id=?", (sid,)
        ).fetchone()

    def initialize(self, sid):
        """Initialize time runtime and progress records."""
        self.store.require_write()
        self.db.execute(
            "INSERT INTO session_time_runs(session_id,mode) VALUES (?,'paused') "
            "ON CONFLICT DO NOTHING",
            (sid,),
        )

    def invalidate(self, sid, *, remainder="0"):
        """Invalidate time runtime generation and progress."""
        self.initialize(sid)
        self.db.execute(
            "UPDATE session_time_runs SET generation=generation+1,remainder=? WHERE session_id=?",
            (str(remainder), sid),
        )

    def boundaries(self, sid, package):
        """Collect the next valid time boundary from each consumer."""
        result = [
            (name, tick)
            for name, port in self.consumers.items()
            if (tick := port.next_boundary(sid, package)) is not None
        ]
        for name, tick in result:
            integer(tick, name, code="invalid_time_consumer")
        return result

    def _passive_boundary_event(self, sid, name, tick):
        """Identify the next reviewed built-in deadline's event and Package routing scope."""
        from .effect_time import EffectTimeConsumer
        from .item_recharge import ItemRechargeTimeConsumer

        consumer = self.consumers[name]
        if name == "mechanisms" and consumer is self.world.objects.mechanisms:
            scene = consumer.next_reset_scene(sid, tick)
            return ("mechanism.reset", scene) if scene is not None else None
        if (
            name == "effects"
            and type(consumer) is EffectTimeConsumer
            and consumer.world is self.world
        ):
            scene = consumer.next_actor_expiry_scene(sid, tick)
            return ("effect.expired", scene) if scene is not None else None
        if (
            name == "item_recharge"
            and type(consumer) is ItemRechargeTimeConsumer
            and consumer.world is self.world
        ):
            return "item.charges_recovered", None  # The event has no scene routing field.
        return None

    def _independent_same_tick(self, sid, package, due, tick):
        """Admit same-tick resets, actor expiries and refills without Package consequences."""
        # The reviewed built-in events do not trigger automatic World actions.
        # Package triggers may introduce dependencies through their consequences.
        by_trigger, _ = self.effects.capture.event_index(package)
        for name, deadline in due.items():
            if (
                deadline != tick
                or (key := self._passive_boundary_event(sid, name, tick)) is None
                or key in by_trigger
            ):
                return False
        return True

    def _attached_expiry_before_cast_wait(self, sid, package, due, tick):
        """Settle an exact item's spatial expiry before its Identify result is fixed.

        Identify reads the touched item's ongoing spells at completion. The
        casting boundary only opens a durable wait, so a due expiry on that item
        must be removed first. Unrelated expiries and Package-triggered effects
        retain the existing unresolved choice.
        """
        if set(due) != {"effects", "spell_casts"} or any(t != tick for t in due.values()):
            return False
        from .effect_time import EffectTimeConsumer

        effect_port = self.consumers["effects"]
        cast_port = self.consumers["spell_casts"]
        if (
            type(effect_port) is not EffectTimeConsumer
            or effect_port.world is not self.world
            or cast_port is not self.world.spell_casts
            or (target := cast_port.due_object_target(sid, tick)) is None
            or (event_key := effect_port.due_attached_to(sid, tick, target)) is None
        ):
            return False
        by_trigger, _ = self.effects.capture.event_index(package)
        # Public Package admission excludes these event types. Retain the guard
        # for host-supplied typed Packages, including the activity's no-scene route.
        return not any(
            by_trigger.get(key)
            for key in (
                event_key,
                ("activity.spell_cast_ready", None),
                ("activity.spell_cast_interrupted", None),
            )
        )

    def _advance(self, row, package, target, command_id, source, budget):
        """Advance the sole world tick within bounded write work, settling consumers and
        waits.
        """
        self.store.require_write()
        sid = row["session_id"]
        if self.waits.active(sid) is not None:
            raise StateMachineError(
                "time_wait_unresolved", "Domain reply must release the current wait"
            )
        current = self.world.facts.time_state(sid)[1]
        integer(target, "target_tick", minimum=current, code="invalid_operation")
        pending = self.progress(sid)
        if pending and pending["reason"] == "wait_interrupt":
            # The domain keeps its interrupted outcome. A closed combat Round
            # can continue its elapsed time only through its saved origin key.
            saved_round = None
            if source == pending["source"] == "combat" and pending["target_tick"] == target:
                saved_round = self.db.execute(
                    "SELECT 1 FROM combat_turn_progress WHERE session_id=? "
                    "AND command_id=? AND phase='round_time' "
                    "AND execution_version=? AND time_target=?",
                    (sid, command_id, row["world_version"], target),
                ).fetchone()
            if saved_round is None:
                raise StateMachineError(
                    "time_advance_interrupted", "Abandon the interrupted target first"
                )
        if (
            pending
            and pending["status"] != "completed"
            and (pending["target_tick"] != target or pending["source"] != source)
        ):
            raise StateMachineError("time_advance_pending", "Continue or cancel the saved target")
        events, status, reason = [], "completed", None
        for _ in range(budget):
            boundaries = self.boundaries(sid, package)
            nearest = min((t for _, t in boundaries), default=None)
            next_tick = target if nearest is None else min(target, max(current, nearest))
            staged_row = dict(row)
            staged_row["event_seq"] += len(events)
            clock_events = self.world.time.advance(row, AdvanceGameTime(current, next_tick))
            expanded_clock = self.effects._expand_events(
                staged_row,
                package,
                [
                    self.world._capture_event(
                        sid, package, kind, payload, phase="clock.after_advance"
                    )
                    for kind, payload in clock_events
                ],
                command_id,
            )
            events.extend(expanded_clock)
            current = next_tick
            due = {name: tick for name, tick in boundaries if tick <= current}
            # Clock consequences may already have switched off the selected lamp.
            if clock_events and "light_fuel" in due:
                latest = self.consumers["light_fuel"].next_boundary(sid, package)
                if latest is None or latest > current:
                    del due["light_fuel"]
                else:
                    due["light_fuel"] = latest
            if not due:
                if current < target:
                    continue  # A cancelled boundary was an intermediate step.
                break
            if len(due) == 1:
                chosen = next(iter(due))
            else:
                if self.resolve_simultaneous is not None:
                    chosen = self.resolve_simultaneous(sid, tuple(due))
                elif "light_fuel" in due and min(due.values()) == current:
                    # Mechanical fuel exhaustion settles at the shared exact tick.
                    # Choices between any remaining domains keep their prior policy.
                    chosen = "light_fuel"
                elif (
                    source != "combat"
                    and len(expanded_clock) == len(clock_events)
                    and self._independent_same_tick(sid, package, due, current)
                ):
                    chosen = next(iter(due))
                elif (
                    source != "combat"
                    and len(expanded_clock) == len(clock_events)
                    and self._attached_expiry_before_cast_wait(sid, package, due, current)
                ):
                    chosen = "effects"
                else:
                    chosen = None
                if chosen not in due:
                    status, reason = "waiting", "simultaneous_time_choice"
                    break
            staged_row = dict(row)
            staged_row["event_seq"] += len(events)
            result = self.consumers[chosen].settle_one(staged_row, package, command_id)
            if result.status not in ("continue", "waiting", "interrupted"):
                raise StateMachineError("invalid_time_consumer", "Invalid boundary outcome")
            if result.wait is not None:
                if result.status != "waiting":
                    raise StateMachineError(
                        "invalid_time_wait", "Only waiting outcomes declare a wait"
                    )
                self.waits.open(row, package, chosen, result.wait, command_id)
            events.extend(
                self.effects._expand_events(staged_row, package, list(result.events), command_id)
            )
            if result.status != "continue":
                status, reason = result.status, result.reason
                break
        else:
            status, reason = "pending", "budget_exhausted"
        # Even an equal target must drain due work; late additions are clamped to
        # current, consume the same budget and never rewind or run without a bound.
        self.db.execute(
            "INSERT INTO session_time_progress VALUES (?,?,?,?,?) ON CONFLICT(session_id) "
            "DO UPDATE SET target_tick=excluded.target_tick,source=excluded.source,"
            "status=excluded.status,reason=excluded.reason",
            (sid, target, source, status, reason),
        )
        if status in ("waiting", "interrupted") or (
            pending and pending["status"] in ("waiting", "interrupted")
        ):
            self.invalidate(sid)  # business continuation never adds time spent waiting
        return events

    def advance(self, row, op, package, command_id):
        """Check combat/mode prerequisites and advance time, returning resulting events."""
        sid = row["session_id"]
        if self.world._active_combat(sid):
            raise StateMachineError("unsupported_combat_world_operation", "Combat owns time")
        if type(op) is AdvanceGameTime:
            if self.world.facts.time_state(sid)[1] != op.expected_tick:
                raise StateMachineError("game_time_conflict", "Game time precondition differs")
            target, source, budget = op.next_tick, "manual", 8
        else:
            target, source, budget = op.target_tick, op.source, op.budget
            if source == "realtime":
                driver = self.drivers.get(sid)
                run = self.run(sid)
                if (
                    driver is None
                    or driver.closed
                    or driver.token != op.driver_token
                    or run["generation"] != op.generation
                    or run["mode"] != "running"
                ):
                    raise StateMachineError(
                        "stale_time_driver", "Driver no longer owns this request"
                    )
                saved = self.progress(sid)
                continuation = (
                    saved
                    and saved["status"] != "completed"
                    and saved["source"] == source
                    and saved["target_tick"] == target
                )
                if not continuation and target > int(driver.target(run)):
                    raise StateMachineError("invalid_operation", "Target exceeds elapsed realtime")
        events = self._advance(row, package, target, command_id, source, budget)
        if source != "realtime":
            self.invalidate(sid)  # discard wall time spent performing a jump
        return events

    def control(self, row, op, package, command_id):
        """Change realtime/manual/paused mode through controlled persistence and driver
        coordination.
        """
        sid, events = row["session_id"], []
        remainder = Fraction(self.run(sid)["remainder"])
        if type(self.world.facts.time_state(sid)[0]) is not TimeBinding:
            raise StateMachineError("unsupported_time_protocol", "Realtime requires world-time/1")
        run, driver = self.run(sid), self.drivers.get(sid)
        if self.world._active_combat(sid):
            raise StateMachineError("time_mode_conflict", "Combat owns time")
        if op.action == "cancel":
            saved = self.progress(sid)
            if saved is None or saved["status"] == "completed":
                return []  # Receipt only: elapsed realtime and its epoch are untouched.
            if self.waits.active(sid) is not None:
                raise StateMachineError(
                    "time_wait_unresolved", "Only the waiting domain may release its wait"
                )
            if saved["source"] == "combat":
                raise StateMachineError(
                    "time_advance_pending", "A closed Round's elapsed time must finish"
                )
            if saved["source"] == "realtime" and saved["status"] == "pending":
                raise StateMachineError(
                    "time_advance_pending", "Elapsed realtime must finish its bounded settlement"
                )
            current = self.world.facts.time_state(sid)[1]
            if any(tick <= current for _, tick in self.boundaries(sid, package)):
                raise StateMachineError(
                    "time_advance_pending",
                    "Settle or cancel domain work before dropping its target",
                )
            self.db.execute("DELETE FROM session_time_progress WHERE session_id=?", (sid,))
            remainder = Fraction(0)
        else:
            self.initialize(sid)
            saved = self.progress(sid)
            suspended = saved and saved["status"] != "completed"
            if suspended and saved["source"] != "realtime" and op.action != "pause":
                raise StateMachineError(
                    "time_advance_pending", "Continue or cancel saved work first"
                )
            if (
                run["mode"] == "running"
                and driver
                and not (suspended and saved["source"] != "realtime")
            ):
                admission = self.db.execute(
                    "SELECT target_tick,target_fraction FROM time_command_admissions "
                    "WHERE session_id=? AND command_id=?",
                    (sid, command_id),
                ).fetchone()
                sampled = (
                    Fraction(admission["target_tick"]) + Fraction(admission["target_fraction"])
                    if admission
                    else driver.target(run)
                )
                saved = self.progress(sid)
                target = (
                    saved["target_tick"]
                    if saved and saved["status"] != "completed"
                    else int(sampled)
                )
                events = self._advance(row, package, target, command_id, "realtime", 8)
                remainder = sampled - int(sampled)
                if self.progress(sid)["status"] != "completed":
                    return events  # caller continues saved work before changing configuration
            if op.rate_numerator is not None:
                rate = Fraction(op.rate_numerator, op.rate_denominator)
                self.db.execute(
                    "UPDATE session_time_runs SET rate_numerator=?,rate_denominator=? "
                    "WHERE session_id=?",
                    (rate.numerator, rate.denominator, sid),
                )
            if op.action == "start" and self.run(sid)["rate_numerator"] is None:
                raise StateMachineError("time_rate_unconfigured", "No default realtime rate")
            if op.action in ("start", "pause"):
                self.db.execute(
                    "UPDATE session_time_runs SET mode=? WHERE session_id=?",
                    ("running" if op.action == "start" else "paused", sid),
                )
        self.invalidate(sid, remainder=remainder)
        events.append(
            self.world._capture_event(
                sid,
                package,
                "session.time_configuration_changed",
                {"action": op.action, **self.run(sid)},
                phase="session.after_time_control",
            )
        )
        return events

    def sync(self, sid, package, *, context):
        """Read only. Display base is sampled at response, never a host epoch."""
        with self.store.transaction():
            row = self.runtime.access._session(sid, package, context)
            run, pending = self.run(sid), self.progress(sid)
            tick = self.world.facts.time_state(sid)[1]
            driver = self.drivers.get(sid)
            state = (
                "combat"
                if self.world._active_combat(sid)
                else "suspended"
                if pending and pending["status"] != "completed"
                else "running"
                if run["mode"] == "running" and driver
                else "detached"
                if run["mode"] == "running"
                else "paused"
            )
            target = (
                driver.target(run)
                if state == "running"
                else Fraction(tick) + Fraction(run["remainder"])
                if state in ("paused", "detached")
                else Fraction(tick)
            )
            fraction = target - int(target)
            return TimeSync(
                tick,
                int(target),
                int(target),
                fraction.numerator,
                fraction.denominator,
                run["rate_numerator"],
                run["rate_denominator"],
                state,
                run["generation"],
                row["world_version"],
                pending["target_tick"] if pending else None,
                pending["status"] if pending else None,
                pending["reason"] if pending else None,
                time_wait=self.waits.reference(sid),
            )

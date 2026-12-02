"""Real command/store paths, controllable nanosecond clock and wake scheduler.

DeadlinePort is a persistent contract fixture, NOT a production Effects system.
Production mechanism and RE Combat integration are tested separately below.
"""

from dataclasses import asdict, replace
from fractions import Fraction

import pytest

from trpg_state_machine import (
    AdvanceGameTime,
    AdvanceSessionTime,
    SetObjectState,
    SetTimeRunning,
    StateMachine,
    StateMachineError,
    TimeBinding,
    TypedCommand,
    world_command_from_data,
)
from trpg_state_machine.time_coordination import DueResult


class Clock:
    ns = 0

    def __call__(self):
        return self.ns

    def advance(self, seconds):
        self.ns += int(Fraction(seconds) * 1_000_000_000)


class Handle:
    def __init__(self, at, callback):
        self.at, self.callback, self.cancelled = at, callback, False

    def cancel(self):
        self.cancelled = True


class Scheduler:
    def __init__(self, clock):
        self.clock, self.handles = clock, []

    def call_later(self, delay, callback):
        handle = Handle(self.clock.ns + round(delay * 1_000_000_000), callback)
        self.handles.append(handle)
        return handle

    def fire(self):
        due = [h for h in self.handles if not h.cancelled and h.at <= self.clock.ns]
        for h in due:
            h.cancelled = True
            h.callback()

    def active(self):
        return [h for h in self.handles if not h.cancelled]


class DeadlinePort:
    def __init__(self, sm):
        self.sm = sm
        with sm._transaction(write=True):
            sm._conn.execute(
                "CREATE TABLE test_deadlines(sid TEXT,identity TEXT,tick INTEGER,status TEXT,"
                "PRIMARY KEY(sid,identity))"
            )

    def put(self, sid, identity, tick, status="ready"):
        with self.sm._transaction(write=True):
            self.sm._conn.execute(
                "INSERT OR REPLACE INTO test_deadlines VALUES (?,?,?,?)",
                (sid, identity, tick, status),
            )
        self.sm._session_runtime.refresh_time_drivers()

    def cancel(self, sid, identity):
        with self.sm._transaction(write=True):
            self.sm._conn.execute(
                "DELETE FROM test_deadlines WHERE sid=? AND identity=?", (sid, identity)
            )
        self.sm._session_runtime.refresh_time_drivers()

    def next_boundary(self, sid, package):
        return self.sm._conn.execute(
            "SELECT min(tick) FROM test_deadlines WHERE sid=?", (sid,)
        ).fetchone()[0]

    def settle_one(self, row, package, command_id):
        self.sm._store.require_write()
        sid = row["session_id"]
        item = self.sm._conn.execute(
            "SELECT * FROM test_deadlines WHERE sid=? ORDER BY tick,identity LIMIT 1", (sid,)
        ).fetchone()
        if item["status"] == "waiting":
            return DueResult(status="waiting", reason="test_external_choice")
        self.sm._conn.execute(
            "DELETE FROM test_deadlines WHERE sid=? AND identity=?", (sid, item["identity"])
        )
        event = self.sm._capture_event(
            sid,
            package,
            "test.deadline_settled",
            {
                "identity": item["identity"],
                "boundary_tick": item["tick"],
                "game_tick": self.sm._world_facts.time_state(sid)[1],
            },
            phase="test.after_deadline",
        )
        return DueResult((event,), "interrupted" if item["status"] == "interrupt" else "continue")


@pytest.fixture
def session(tmp_path, package, context, request_for):
    ctx = replace(context, can_advance_time=True)
    sm = StateMachine(tmp_path / "time.db")
    sid = sm.create_session(
        replace(request_for(), time_binding=TimeBinding()), package, context=ctx
    ).session_id
    clock = Clock()
    scheduler = Scheduler(clock)
    with sm:
        yield sm, sid, package, ctx, clock, scheduler


def command(sm, sid, p, ctx, op, key):
    state = sm.read_session(sid, p, context=ctx)
    kind = (
        "session.set_time_running"
        if type(op) is SetTimeRunning
        else "world.advance_time"
        if type(op) is AdvanceGameTime
        else "session.advance_time"
    )
    return TypedCommand(sid, key, state.pc_actor_id, kind, op, state.world_version)


def submit(s, op, key):
    sm, sid, p, ctx, *_ = s
    return sm.submit_command(command(sm, sid, p, ctx, op, key), p, context=ctx)


def start(s, numerator=1, denominator=1):
    sm, sid, p, ctx, clock, scheduler = s
    assert submit(s, SetTimeRunning("start", numerator, denominator), "start").status == "committed"
    return sm.attach_time_driver(sid, p, context=ctx, clock_ns=clock, scheduler=scheduler)


def sync(s):
    return s[0].read_time_sync(s[1], s[2], context=s[3])


def port(s):
    value = DeadlinePort(s[0])
    s[0]._session_runtime.time.consumers["fixture"] = value
    return value


def settled(s):
    return [
        e.payload
        for e in s[0].read_events(s[1], s[2], context=s[3])
        if e.event_type == "test.deadline_settled"
    ]


@pytest.mark.parametrize("rate", [(1, 1), (3, 2), (6, 1), (1, 3)])
def test_explicit_rates_fraction_and_readonly_display(session, rate):
    driver = start(session, *rate)
    sm, _, _, _, clock, scheduler = session
    writes = sm._conn.total_changes
    for _ in range(100):
        clock.advance(Fraction(1, 10))
        dto = sync(session)
        assert dto.committed_tick == 0
    assert driver.target(sm._session_runtime.time.run(session[1])) == Fraction(
        10 * rate[0], rate[1]
    )
    assert dto.estimated_target_tick == int(Fraction(10 * rate[0], rate[1]))
    assert sm._conn.total_changes == writes
    assert scheduler.active() == []


def test_no_default_rate_manual_still_works_and_wire_adapter(session):
    assert (
        submit(session, SetTimeRunning("start"), "no-rate").error_code == "time_rate_unconfigured"
    )
    assert submit(session, AdvanceSessionTime(10), "manual").status == "committed"
    data = asdict(command(*session[:4], AdvanceSessionTime(20), "wire"))
    data.pop("check_world_effects")
    assert world_command_from_data(data).payload == AdvanceSessionTime(20)
    assert sync(session).state == "paused"


def test_18_second_expiry_delayed_wake_and_successive_boundaries(session):
    deadlines = port(session)
    deadlines.put(session[1], "effect-18", 18)
    deadlines.put(session[1], "effect-24", 24)
    start(session)
    assert session[5].active()[0].at == 18_000_000_000
    session[4].advance(30)
    session[5].fire()
    assert [(p["identity"], p["game_tick"]) for p in settled(session)] == [
        ("effect-18", 18),
        ("effect-24", 24),
    ]
    assert sync(session).committed_tick == 30
    assert session[5].active() == []


def test_re_longstrider_deadline_settles_at_exact_world_tick(
    tmp_path, package_data, context, monkeypatch
):
    """A real RE passive proposal expires on the shared Session clock."""
    from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader
    from dnd_support import create
    from modern_support import modern_data, modern_loader

    from trpg_state_machine.package import _validate

    base = modern_loader()
    assets = MemoryAssetLoader(
        items=list(base._items.values()),
        monsters=list(base._monsters.values()),
        spells=[BundledAssetLoader().get_spell("longstrider")],
    )
    data = modern_data(package_data, assets)
    data["time_binding"] = asdict(TimeBinding())
    package = _validate(data)
    context = replace(context, can_advance_time=True)
    with StateMachine(tmp_path / "longstrider.db", dnd_loader=assets) as sm:
        sid = create(sm, package, context)
        actor = sm.read_session(sid, package, context=context).pc_actor_id
        effects = sm._session_runtime.time.consumers["effects"]
        with sm._transaction(write=True):
            with pytest.raises(RuntimeError, match="rolled back"), sm._store.savepoint():
                effects.apply_longstrider(sid, package, "rolled-back", actor, actor)
                raise RuntimeError("rolled back")
            assert effects.next_boundary(sid, package) is None
            proposed = effects.apply_longstrider(sid, package, "longstrider", actor, actor)
        assert proposed.duration_seconds == 3600
        assert effects.next_boundary(sid, package) == 3600
        session = (sm, sid, package, context)
        assert submit(session, AdvanceSessionTime(3599), "before-longstrider").status == "committed"
        assert effects.next_boundary(sid, package) == 3600
        fixed = tuple(sm._characters.effects.for_targets(sid, {actor}))
        expire = effects.owner.expire_world_effect

        def fail_expiry(*args):
            raise StateMachineError("invalid_effect", "Injected expiry failure")

        monkeypatch.setattr(effects.owner, "expire_world_effect", fail_expiry)
        assert submit(session, AdvanceSessionTime(3600), "failed-longstrider").status == "rejected"
        assert sm.read_time_sync(sid, package, context=context).committed_tick == 3599
        assert effects.next_boundary(sid, package) == 3600
        monkeypatch.setattr(effects.owner, "expire_world_effect", expire)
        simultaneous = DeadlinePort(sm)
        simultaneous.put(sid, "same-tick", 3600)
        sm._session_runtime.time.consumers["fixture"] = simultaneous
        assert (
            submit(session, AdvanceSessionTime(3600), "simultaneous-longstrider").status
            == "committed"
        )
        assert (
            sm.read_time_sync(sid, package, context=context).progress_reason
            == "simultaneous_time_choice"
        )
        assert effects.next_boundary(sid, package) == 3600
        sm._session_runtime.time.resolve_simultaneous = lambda sid, names: "effects"
        assert submit(session, AdvanceSessionTime(3600), "end-longstrider").status == "committed"
        assert effects.next_boundary(sid, package) is None
        assert sm._characters.effects.for_targets(sid, {actor}) == []
        assert len(fixed) == 1
    with StateMachine(tmp_path / "longstrider.db", dnd_loader=assets) as reopened:
        assert reopened.read_time_sync(sid, package, context=context).committed_tick == 3600
        assert reopened._characters.effects.for_targets(sid, {actor}) == []


def test_re_longstrider_clock_survives_combat_round_and_close(tmp_path, package_data, context):
    """Combat Round and later exploration advance consume the same deadline."""
    import json

    from dnd5e_engine.evaluation_state import CombatSnapshot
    from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader
    from dnd_support import create, initialize
    from modern_support import modern_data, modern_loader
    from test_combat_closure import pc_attack

    from trpg_state_machine.package import _validate

    base = modern_loader()
    assets = MemoryAssetLoader(
        items=list(base._items.values()),
        monsters=list(base._monsters.values()),
        spells=[BundledAssetLoader().get_spell("longstrider")],
    )
    data = modern_data(package_data, assets, npc_hp=1)
    data["time_binding"] = asdict(TimeBinding())
    for actor in data["actors"]:
        actor.pop("npc_state", None)
    package = _validate(data)
    context = replace(context, can_advance_time=True)
    with StateMachine(tmp_path / "longstrider-combat.db", dnd_loader=assets) as sm:
        sid = create(sm, package, context)
        workshop = "npc.attendant"
        foundation = CombatSnapshot.model_validate_json(
            json.dumps(data["rule_bindings"]["combat_foundation"]["snapshot"])
        )
        template = foundation.character_states[1].model_copy(update={"entity_id": workshop})
        with sm._transaction(write=True):
            sm.scene_lifecycle.ensure_scene(sid, "scene.workshop", package)
            row = sm._sessions._session(sid, package, context)
            sm._characters.initialize_rule_actor(row, template)
        effects = sm._session_runtime.time.consumers["effects"]
        with sm._transaction(write=True):
            effects.apply_longstrider(sid, package, "longstrider-combat", workshop, workshop)
        session = (sm, sid, package, context)
        assert submit(session, AdvanceSessionTime(3594), "before-combat").status == "committed"
        assert initialize(sm, sid, package, context).status == "committed"
        assert sm.read_time_sync(sid, package, context=context).committed_tick == 3594
        assert effects.next_boundary(sid, package) == 3600
        attack = pc_attack(sm, sid, package, context)
        attack_receipt = sm.submit_command(attack, package, context=context)
        assert attack_receipt.status == "committed", attack_receipt
        assert sm.read_time_sync(sid, package, context=context).committed_tick == 3600
        assert effects.next_boundary(sid, package) is None
        events = [
            e
            for e in sm.read_events(sid, package, context=context)
            if e.event_seq in attack_receipt.event_seqs
        ]
        (expiry,) = [e for e in events if e.event_type == "effect.expired"]
        assert expiry.payload["boundary_tick"] == 3600
        assert expiry.payload["identity"][0] == workshop
        assert sm.submit_command(attack, package, context=context) == attack_receipt
        assert sm.read_time_sync(sid, package, context=context).committed_tick == 3600
        assert effects.next_boundary(sid, package) is None
        assert submit(session, AdvanceSessionTime(3601), "after-combat").status == "committed"


def test_earlier_change_cancel_rearms_and_old_callback_is_inert(session):
    deadlines = port(session)
    deadlines.put(session[1], "later", 100)
    start(session)
    old = session[5].active()[0]
    deadlines.put(session[1], "earlier", 18)
    assert old.cancelled
    assert session[5].active()[0].at == 18_000_000_000
    deadlines.put(session[1], "earlier", 9)
    assert session[5].active()[0].at == 9_000_000_000
    deadlines.cancel(session[1], "earlier")
    assert session[5].active()[0].at == 100_000_000_000
    session[4].advance(200)
    old.callback()
    assert sync(session).committed_tick == 0


def test_pause_resume_rate_change_fraction_and_jump_rebase(session):
    start(session)
    session[4].advance(Fraction(3, 2))
    assert submit(session, SetTimeRunning("pause"), "pause").status == "committed"
    assert sync(session).committed_tick == 1
    session[4].advance(100)
    submit(session, SetTimeRunning("start"), "resume")
    session[4].advance(Fraction(1, 2))
    submit(session, SetTimeRunning("rate", 2, 1), "rate")
    assert sync(session).committed_tick == 2
    session[4].advance(Fraction(1, 2))
    assert sync(session).estimated_target_tick == 3
    submit(session, AdvanceSessionTime(1000, "activity"), "jump")
    assert sync(session).estimated_target_tick == 1000
    session[4].advance(1)
    assert sync(session).estimated_target_tick == 1002


def test_budget_equal_target_late_additions_and_continue(session):
    deadlines = port(session)
    for n in range(5):
        deadlines.put(session[1], str(n), 0)
    receipt = submit(session, AdvanceSessionTime(0, budget=2), "budget")
    assert receipt.status == "committed"
    assert sync(session).progress_status == "pending"
    assert len(settled(session)) == 2
    submit(session, AdvanceSessionTime(0, budget=8), "continue")
    assert len(settled(session)) == 5
    assert sync(session).progress_status == "completed"
    deadlines.put(session[1], "late", 0)
    submit(session, AdvanceSessionTime(0), "late")
    assert len(settled(session)) == 6


@pytest.mark.parametrize("status", ["waiting", "interrupt"])
def test_activity_stops_before_completion_and_continues_outside_transaction(session, status):
    deadlines = port(session)
    deadlines.put(session[1], "hazard", 18, status)
    deadlines.put(session[1], "completion", 60)
    start(session)
    submit(session, AdvanceSessionTime(60, "activity"), "activity")
    assert sync(session).committed_tick == 18
    assert sync(session).progress_status in ("waiting", "interrupted")
    assert not session[0]._conn.in_transaction
    assert all(p["identity"] != "completion" for p in settled(session))
    assert session[5].active() == []
    deadlines.cancel(session[1], "hazard")
    session[4].advance(100)
    submit(session, AdvanceSessionTime(60, "activity"), "continue")
    assert sync(session).committed_tick == sync(session).estimated_target_tick == 60
    assert settled(session)[-1]["identity"] == "completion"


def player_command(s, key="player"):
    sm, sid, p, ctx, *_ = s
    state = sm.read_session(sid, p, context=ctx)
    oid, value = next(iter(state.scenes[state.current_scene_id].objects.items()))
    from trpg_state_machine import ObjectState

    return TypedCommand(
        sid,
        key,
        state.pc_actor_id,
        "set_object_state",
        SetObjectState(state.current_scene_id, oid, ObjectState(value)),
        state.world_version,
    )


def test_player_presync_versions_replay_and_authorization(session):
    start(session)
    sm, _, p, ctx, clock, _ = session
    operation = player_command(session)
    clock.advance(18)
    receipt = sm.submit_command(operation, p, context=ctx)
    assert receipt.status == "committed"
    assert sync(session).committed_tick == 18
    assert receipt.world_version > operation.expected_world_version
    assert receipt.event_seqs
    clock.advance(100)
    assert sm.submit_command(operation, p, context=ctx) == receipt
    assert sync(session).committed_tick == 18
    stale = replace(operation, command_id="stale")
    assert sm.submit_command(stale, p, context=ctx).status == "conflict"
    assert sync(session).committed_tick == 18
    with pytest.raises(StateMachineError):
        sm.submit_command(
            replace(player_command(session), actor_id="npc.unauthorized"), p, context=ctx
        )
    assert sync(session).committed_tick == 18


def test_fixed_player_target_survives_failed_commit_and_does_not_mask_new_write(
    session, monkeypatch
):
    start(session)
    sm, sid, p, ctx, clock, _ = session
    operation = player_command(session)
    clock.advance(18)
    original = sm._event_persistence._append_events

    def fail(*args, **kwargs):
        raise StateMachineError("storage_error", "injected")

    monkeypatch.setattr(sm._event_persistence, "_append_events", fail)
    with pytest.raises(StateMachineError):
        sm.submit_command(operation, p, context=ctx)
    assert sync(session).committed_tick == 0
    monkeypatch.setattr(sm._event_persistence, "_append_events", original)
    clock.advance(100)
    assert sm.submit_command(operation, p, context=ctx).status == "committed"
    assert sync(session).committed_tick == 18
    admission = sm._conn.execute(
        "SELECT * FROM time_command_admissions WHERE session_id=?", (sid,)
    ).fetchone()
    assert admission["target_tick"] == 18


def test_stale_driver_ownership_session_isolation_and_release(session):
    driver = start(session)
    sm, sid, p, ctx, clock, scheduler = session
    with pytest.raises(StateMachineError) as error:
        sm.attach_time_driver(sid, p, context=ctx, clock_ns=clock, scheduler=scheduler)
    assert error.value.code == "time_driver_owned"
    with StateMachine(sm._conn.execute("PRAGMA database_list").fetchone()[2]) as other:
        with pytest.raises(StateMachineError) as error:
            other.attach_time_driver(sid, p, context=ctx, clock_ns=clock, scheduler=scheduler)
        assert error.value.code == "time_driver_owned"
    generation = sync(session).generation
    submit(session, SetTimeRunning("pause"), "pause")
    stale = AdvanceSessionTime(20, "realtime", generation, driver.token)
    assert submit(session, stale, "old").error_code == "stale_time_driver"
    driver.close()
    assert not scheduler.active()
    replacement = sm.attach_time_driver(sid, p, context=ctx, clock_ns=clock, scheduler=scheduler)
    replacement.close()


def test_restart_no_offline_time_and_saved_rate(session):
    start(session, 3, 2)
    sm, sid, p, ctx, clock, scheduler = session
    clock.advance(10)
    submit(session, SetTimeRunning("pause"), "pause")
    submit(session, SetTimeRunning("start"), "resume")
    path = sm._conn.execute("PRAGMA database_list").fetchone()[2]
    sm.close()
    clock.ns = 900_000_000_000_000  # unrelated process epoch
    with StateMachine(path) as restored:
        restored.resume_session(sid, p, context=ctx)
        dto = restored.read_time_sync(sid, p, context=ctx)
        assert dto.state == "detached" and dto.committed_tick == 15
        assert (dto.rate_numerator, dto.rate_denominator) == (3, 2)
        restored.attach_time_driver(sid, p, context=ctx, clock_ns=clock, scheduler=scheduler)
        assert restored.read_time_sync(sid, p, context=ctx).estimated_target_tick == 15


def test_real_mechanism_resets_once_at_18_before_endpoint(tmp_path, context):
    from lock_support import A
    from test_mechanism_service import extended_data
    from test_world_mechanisms import LEVER
    from world_support import setup
    from world_support import submit as world_submit

    from trpg_state_machine import ActivateMechanism

    data = extended_data(reset_policy="after_seconds", reset_delay_seconds=18)
    data["time_binding"] = asdict(TimeBinding())
    for actor in data["actors"]:
        actor.pop("npc_state", None)
    ctx = replace(context, can_advance_time=True)
    sm, sid, p, _ = setup(tmp_path, ctx, data)
    with sm:
        clock = Clock()
        scheduler = Scheduler(clock)
        s = (sm, sid, p, ctx, clock, scheduler)
        start(s)
        assert (
            world_submit(
                sm, sid, p, ctx, ActivateMechanism(A, LEVER, "0,0", "up"), "activate"
            ).status
            == "committed"
        )
        clock.advance(30)
        scheduler.fire()
        events = sm.read_events(sid, p, context=ctx)
        kinds = [e.event_type for e in events]
        resets = [e for e in events if e.event_type == "mechanism.reset"]
        assert len(resets) == 1 and resets[0].payload["boundary_tick"] == 18
        assert kinds[-3:] == ["game.time_advanced", "mechanism.reset", "game.time_advanced"]
        assert sm._world_facts.mechanism_state(sid, LEVER).reset_at_tick is None
        assert sync(s).committed_tick == 30
        assert (
            world_submit(sm, sid, p, ctx, AdvanceGameTime(30, 31), "manual").status == "committed"
        )
        assert (
            len(
                [
                    e
                    for e in sm.read_events(sid, p, context=ctx)
                    if e.event_type == "mechanism.reset"
                ]
            )
            == 1
        )


def test_real_combat_round_six_ticks_replay_and_exit_rebase(tmp_path, package_data, context):
    """A live rollover and terminal close each consume only their own Round."""
    from dnd_support import create, initialize
    from modern_support import modern_data, modern_loader
    from test_combat_closure import pc_attack
    from test_hold_effect_candidate import pass_command

    from trpg_state_machine.package import _validate

    assets = modern_loader()
    data = modern_data(package_data, assets, npc_hp=1)
    data["time_binding"] = asdict(TimeBinding())
    for actor in data["actors"]:
        actor.pop("npc_state", None)
    p = _validate(data)
    ctx = replace(context, can_advance_time=True)
    with StateMachine(tmp_path / "combat-time.db", dnd_loader=assets) as sm:
        sid = create(sm, p, ctx)
        clock = Clock()
        scheduler = Scheduler(clock)
        s = (sm, sid, p, ctx, clock, scheduler)
        start(s)
        clock.advance(10)
        assert initialize(sm, sid, p, ctx).status == "committed"
        assert sync(s).state == "combat" and sync(s).committed_tick == 10
        clock.advance(100)
        assert sync(s).estimated_target_tick == 10
        first = sm.read_combat_snapshot(sid, p, context=ctx)
        before = first.combat_state.round_number
        handoff = pass_command(sid, first, "same-round-handoff")
        assert sm.submit_command(handoff, p, context=ctx).status == "committed"
        second = sm.read_combat_snapshot(sid, p, context=ctx)
        assert second.combat_state.round_number == before
        assert sync(s).committed_tick == 10
        end_turn = pass_command(sid, second, "end-combat-round")
        turn_receipt = sm.submit_command(end_turn, p, context=ctx)
        assert turn_receipt.status == "committed", turn_receipt
        assert sm.read_combat_snapshot(sid, p, context=ctx).combat_state.round_number == before + 1
        assert sync(s).committed_tick == 16
        assert sm.submit_command(end_turn, p, context=ctx) == turn_receipt
        assert sync(s).committed_tick == 16
        attack = pc_attack(sm, sid, p, ctx)
        receipt = sm.submit_command(attack, p, context=ctx)
        assert receipt.status == "committed"
        assert sync(s).committed_tick == 22
        ended = sm.read_combat_snapshot(sid, p, context=ctx)
        assert ended.combat_state.ended
        assert ended.combat_state.round_number == before + 1
        assert sm.submit_command(attack, p, context=ctx) == receipt
        assert sm.read_combat_snapshot(sid, p, context=ctx) == ended
        assert sync(s).committed_tick == 22
        assert sync(s).state == "running" and sync(s).estimated_target_tick == 22
        assert [
            event.payload["engine_event"]
            for event in sm.read_events(sid, p, context=ctx)
            if event.payload.get("engine_event", {}).get("type") == "round_ended"
        ] == [
            {"type": "round_ended", "round_number": before},
            {"type": "round_ended", "round_number": before + 1},
        ]
        clock.advance(2)
        assert sync(s).estimated_target_tick == 24


@pytest.mark.parametrize(
    ("seed", "faces", "earlier_deadline"),
    [(9, [15, 20], False), (26, [7, 7, 14, 20], False), (9, [15, 20], True)],
    ids=["two-rounds", "four-rounds", "earlier-deadline"],
)
def test_real_pass_settles_every_closed_round_until_an_actor_recovers(
    tmp_path, package_data, context, seed, faces, earlier_deadline
):
    """One Pass visits real TurnStarts until the same PC's recovery admits action."""
    from random import Random

    from dnd5e_engine.evaluation_rng import RNGState
    from dnd5e_engine.evaluation_state import ConditionRecord
    from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader
    from dnd_support import NPC, create, initialize
    from modern_support import modern_data, modern_loader
    from test_hold_effect_candidate import pass_command

    from trpg_state_machine.package import _validate

    def condition(name):
        return ConditionRecord(
            condition=name,
            source_entity_id="implied:event",
            scope="combat",
            duration_rounds=None,
            save_dc=None,
            applied_round=0,
            exhaustion_level=1,
            source_effect_id=None,
        )

    base = modern_loader()
    srd = BundledAssetLoader()
    assets = MemoryAssetLoader(
        items=list(base._items.values()),
        monsters=list(base._monsters.values()),
        conditions=[srd.get_condition(name) for name in ("unconscious", "incapacitated", "prone")],
    )
    data = modern_data(package_data, assets, npc_hp=8)
    data["time_binding"] = asdict(TimeBinding())
    for key in ("combat_foundation", "noncombat_foundation"):
        foundation = data["rule_bindings"][key]
        foundation["rng_state"] = RNGState.capture(Random(seed)).model_dump(mode="json")
    data["rule_bindings"]["combat_foundation"]["snapshot"]["combat_state"].update(
        current_turn_index=1, turn_serial=2, monster_turn_start_done=[1, NPC]
    )
    p = _validate(data)
    with StateMachine(tmp_path / "combat-multiple-rounds.db", dnd_loader=assets) as sm:
        sid = create(sm, p, context)
        assert initialize(sm, sid, p, context).status == "committed"
        pc = sm.read_session(sid, p, context=context).pc_actor_id
        with sm._transaction(write=True):
            sm._characters.set_hp(sid, pc, 0)
            sm._characters.replace_conditions(sid, pc, [condition("unconscious")])
            sm._characters.update_rule_metadata(sid, pc, "movement_remaining", 0)
            sm._characters.replace_conditions(sid, NPC, [condition("incapacitated")])
        before = sm.read_combat_snapshot(sid, p, context=context)
        rng_before = sm.read_rng_context(sid, p, context=context)
        passing = pass_command(sid, before, "automatic-handoff")
        if earlier_deadline:
            fixture = DeadlinePort(sm)
            sm._session_runtime.time.consumers["fixture"] = fixture
            fixture.put(sid, "earlier", 3, "waiting")
            initial_events = sm.read_events(sid, p, context=context)
            with pytest.raises(StateMachineError) as denied:
                sm.submit_command(passing, p, context=context)
            assert denied.value.code == "time_advance_pending"
            clock = sm.read_time_sync(sid, p, context=context)
            assert (clock.committed_tick, clock.pending_target_tick, clock.progress_status) == (
                3,
                6,
                "waiting",
            )
            saved = sm.read_combat_snapshot(sid, p, context=context)
            assert saved.world_version == before.world_version + 2
            assert saved.character_states == before.character_states
            assert saved.combat_state.turn_serial == before.combat_state.turn_serial
            assert saved.combat_state.round_number == before.combat_state.round_number
            assert saved.combat_state.last_ended_turn == (before.combat_state.round_number, NPC)
            events = sm.read_events(sid, p, context=context)
            assert events[: len(initial_events)] == initial_events
            assert not any(
                e.payload.get("engine_event", {}).get("type") == "death_save_rolled"
                for e in events[len(initial_events) :]
            )
            assert sm.read_rng_context(sid, p, context=context) == rng_before
            assert sm.get_command_receipt(sid, passing.command_id, p, context=context) is None
            progress = sm._combat_records.turn_progress(sid)
            assert (progress["command_id"], progress["phase"], progress["time_target"]) == (
                passing.command_id,
                "round_time",
                6,
            )
            with pytest.raises(StateMachineError) as pending:
                sm.submit_command(passing, p, context=context)
            assert pending.value.code == "time_advance_pending"
            assert sm.read_combat_snapshot(sid, p, context=context) == saved
            assert sm.read_events(sid, p, context=context) == events
            fixture.put(sid, "earlier", 3)
        receipt = sm.submit_command(passing, p, context=context)
        assert receipt.status == "committed", receipt
        after = sm.read_combat_snapshot(sid, p, context=context)
        rounds = len(faces)
        assert after.combat_state.round_number == before.combat_state.round_number + rounds
        assert after.combat_state.turn_serial == before.combat_state.turn_serial + 2 * rounds - 1
        assert after.combat_state.initiative_ids[after.combat_state.current_turn_index] == pc
        assert (
            next(actor.hp_current for actor in after.character_states if actor.entity_id == pc) == 1
        )
        events = [
            event
            for event in sm.read_events(sid, p, context=context)
            if event.event_seq in receipt.event_seqs
        ]
        engine_events = [
            event.payload["engine_event"]
            for event in events
            if event.event_type == "combat.engine_event"
        ]
        assert [
            event["actor_id"] for event in engine_events if event["type"] == "turn_started"
        ] == [*(pc, NPC) * (rounds - 1), pc]
        assert [
            event["round_number"] for event in engine_events if event["type"] == "round_ended"
        ] == list(range(before.combat_state.round_number, after.combat_state.round_number))
        assert [
            event["roll_total"] for event in engine_events if event["type"] == "death_save_rolled"
        ] == faces
        rolls = sm.get_command_rolls(sid, passing.command_id, p, context=context)["rolls"]
        assert [
            roll["roll_total"] for roll in rolls if roll["type"] == "death_save_rolled"
        ] == faces
        if rounds == 4:
            assert len(engine_events) > 32
        assert [
            (event.payload["previous_tick"], event.payload["game_tick"])
            for event in events
            if event.event_type == "game.time_advanced"
        ] == (
            [(0, 3), (3, 6), (6, 12)]
            if earlier_deadline
            else [(6 * index, 6 * (index + 1)) for index in range(rounds)]
        )
        if earlier_deadline:
            (settlement,) = [e for e in events if e.event_type == "test.deadline_settled"]
            assert settlement.payload["identity"] == "earlier"
            assert settlement.payload["boundary_tick"] == 3
        rng_after = sm.read_rng_context(sid, p, context=context)
        assert rng_after != rng_before
        assert sm.submit_command(passing, p, context=context) == receipt
        assert sm.read_rng_context(sid, p, context=context) == rng_after
        assert sm.read_time_sync(sid, p, context=context).committed_tick == rounds * 6


def test_simultaneous_domain_choice_is_preserved_and_budget_bounds_past_recreation(session):
    deadlines = port(session)
    deadlines.put(session[1], "one", 18)
    # Two independent domain owners need a dependency/choice policy.
    session[0]._session_runtime.time.consumers["other"] = deadlines
    submit(session, AdvanceSessionTime(40), "simultaneous")
    assert sync(session).committed_tick == 18
    assert sync(session).progress_reason == "simultaneous_time_choice"
    assert settled(session) == []
    session[0]._session_runtime.time.resolve_simultaneous = lambda sid, names: names[0]
    submit(session, AdvanceSessionTime(40), "chosen")
    assert sync(session).committed_tick == 40
    assert len(settled(session)) == 1

    original = deadlines.settle_one

    def recreate(row, package, key):
        result = original(row, package, key)
        session[0]._conn.execute(
            "INSERT INTO test_deadlines VALUES (?,?,?,?)", (session[1], "past", 0, "ready")
        )
        return result

    deadlines.put(session[1], "past", 0)
    deadlines.settle_one = recreate
    submit(session, AdvanceSessionTime(40, budget=3), "bounded-past")
    assert sync(session).progress_status == "pending"
    assert len(settled(session)) == 4


def test_two_sessions_and_rollback_preserve_rng_events_work_and_receipts(
    session, request_for, monkeypatch
):
    from test_migrations import stored_rows

    sm, sid, p, ctx, *_ = session
    other = sm.create_session(
        replace(request_for(), command_id="other", time_binding=TimeBinding()), p, context=ctx
    ).session_id
    deadlines = port(session)
    deadlines.put(sid, "first", 18)
    deadlines.put(other, "other", 9)
    path = sm._conn.execute("PRAGMA database_list").fetchone()[2]
    original = sm._event_persistence._append_events
    before = stored_rows(path)

    def fail(*args, **kwargs):
        raise StateMachineError("storage_error", "injected publication fault")

    monkeypatch.setattr(sm._event_persistence, "_append_events", fail)
    cmd = command(sm, sid, p, ctx, AdvanceSessionTime(30), "retry")
    with pytest.raises(StateMachineError):
        sm.submit_command(cmd, p, context=ctx)
    assert stored_rows(path) == before
    monkeypatch.setattr(sm._event_persistence, "_append_events", original)
    receipt = sm.submit_command(cmd, p, context=ctx)
    assert receipt.status == "committed"
    committed = stored_rows(path)
    assert sm.submit_command(cmd, p, context=ctx) == receipt
    assert stored_rows(path) == committed
    assert sm.read_time_sync(other, p, context=ctx).committed_tick == 0
    assert deadlines.next_boundary(other, p) == 9


def test_control_retry_keeps_effective_target_and_fraction(session, monkeypatch):
    start(session)
    sm, sid, p, ctx, clock, _ = session
    clock.advance(Fraction(37, 2))
    pause = command(sm, sid, p, ctx, SetTimeRunning("pause"), "fixed-pause")
    original = sm._event_persistence._append_events

    def fail(*args, **kwargs):
        raise StateMachineError("storage_error", "injected")

    monkeypatch.setattr(sm._event_persistence, "_append_events", fail)
    with pytest.raises(StateMachineError):
        sm.submit_command(pause, p, context=ctx)
    monkeypatch.setattr(sm._event_persistence, "_append_events", original)
    clock.advance(100)
    receipt = sm.submit_command(pause, p, context=ctx)
    assert receipt.status == "committed"
    assert sync(session).committed_tick == 18 and sync(session).state == "paused"
    assert sm._session_runtime.time.run(sid)["remainder"] == "1/2"
    assert sm.submit_command(pause, p, context=ctx) == receipt


def test_player_sync_budget_retries_original_target_and_guards_timer(session):
    deadlines = port(session)
    for n in range(10):
        deadlines.put(session[1], str(n), 18)
    start(session)
    sm, _, p, ctx, clock, scheduler = session
    operation = player_command(session)
    clock.advance(30)
    with pytest.raises(StateMachineError) as error:
        sm.submit_command(operation, p, context=ctx)
    assert error.value.code == "time_advance_pending"
    assert sync(session).committed_tick == 18 and len(settled(session)) == 8
    assert scheduler.active() == []
    clock.advance(100)
    receipt = sm.submit_command(operation, p, context=ctx)
    assert receipt.status == "committed"
    assert sync(session).committed_tick == 30 and len(settled(session)) == 10
    assert len(receipt.event_seqs) >= 12


def test_later_unrelated_version_is_not_hidden_and_receipt_excludes_its_events(session):
    from trpg_state_machine import SetSceneFlag

    start(session)
    sm, sid, p, ctx, clock, _ = session
    operation = player_command(session)
    clock.advance(18)
    runtime = sm._session_runtime
    with sm._transaction():
        row = sm._session(sid, p, ctx)
        fingerprint = runtime.fingerprint(operation, row, ctx)
    runtime.prepare_timed_command(operation, p, ctx, fingerprint)
    state = sm.read_session(sid, p, context=ctx)
    scene = state.scenes[state.current_scene_id]
    flag, value = next(iter(scene.local_flags.items()))
    other = TypedCommand(
        sid,
        "other-write",
        state.pc_actor_id,
        "set_scene_flag",
        SetSceneFlag(state.current_scene_id, flag, not value),
        state.world_version,
    )
    assert sm.submit_command(other, p, context=ctx).status == "committed"
    receipt = sm.submit_command(operation, p, context=ctx)
    assert receipt.status == "conflict"
    events = sm.read_events(sid, p, context=ctx)
    assert receipt.event_seqs
    assert all(
        e.source_command_id == operation.command_id
        for e in events
        if e.event_seq in receipt.event_seqs
    )
    assert sync(session).committed_tick == 18


def test_foreign_writer_cannot_add_unnotified_earlier_boundary(session):
    start(session)
    sm, _, p, ctx, *_ = session
    cmd = player_command(session)
    with StateMachine(sm._conn.execute("PRAGMA database_list").fetchone()[2]) as other:
        assert other.read_session(session[1], p, context=ctx)
        with pytest.raises(StateMachineError) as error:
            other.submit_command(cmd, p, context=ctx)
        assert error.value.code == "time_driver_owned"


def test_realtime_external_wait_does_not_add_wait_processing_time(session):
    deadlines = port(session)
    deadlines.put(session[1], "choice", 18, "waiting")
    driver = start(session)
    session[4].advance(30)
    session[5].fire()
    assert sync(session).committed_tick == 18 and sync(session).progress_status == "waiting"
    session[4].advance(1000)
    deadlines.cancel(session[1], "choice")
    operation = AdvanceSessionTime(30, "realtime", sync(session).generation, driver.token)
    assert submit(session, operation, "continue-wait").status == "committed"
    assert sync(session).committed_tick == sync(session).estimated_target_tick == 30


def test_boundary_cascades_reference_actual_source_event_sequence(
    tmp_path, package_data, context, request_for
):
    from test_events import event_data

    from trpg_state_machine import SetSceneFlag
    from trpg_state_machine.package import _validate

    data = package_data
    scene = data["scenes"][0]
    scene["initial_state"]["local_flags"].update({"flag.expiry_a": False, "flag.expiry_b": False})
    data["events"] = [event_data("event.expiry_a"), event_data("event.expiry_b")]
    for event, flag in zip(data["events"], ("flag.expiry_a", "flag.expiry_b"), strict=True):
        event["condition"]["flag_id"] = flag
    scene["event_definition_ids"] = [event["event_definition_id"] for event in data["events"]]
    p = _validate(data)
    ctx = replace(context, can_advance_time=True)
    with StateMachine(tmp_path / "cascade.db") as sm:
        sid = sm.create_session(
            replace(request_for(), package_digest=p.package_digest, time_binding=TimeBinding()),
            p,
            context=ctx,
        ).session_id
        fixture = DeadlinePort(sm)
        sm._session_runtime.time.consumers["fixture"] = fixture
        fixture.put(sid, "a", 10)
        fixture.put(sid, "b", 20)
        original = fixture.settle_one

        def settle(row, package, key):
            result = original(row, package, key)
            identity = result.events[0].payload["identity"]
            events = sm._world.scenes.set_flag(
                row,
                package,
                SetSceneFlag(scene["scene_id"], "flag.expiry_" + identity, True),
                actor_id=row["pc_actor_id"],
            )
            return DueResult(tuple(events))

        fixture.settle_one = settle
        s = (sm, sid, p, ctx, Clock(), Scheduler(Clock()))
        assert submit(s, AdvanceSessionTime(30), "cascade").status == "committed"
        events = sm.read_events(sid, p, context=ctx)
        for suffix in ("a", "b"):
            source = next(
                e
                for e in events
                if e.event_type == "scene.flag_changed"
                and e.payload["flag_id"] == "flag.expiry_" + suffix
            )
            actual = sm._conn.execute(
                "SELECT source_event_seq FROM trigger_history WHERE session_id=? "
                "AND event_definition_id=?",
                (sid, "event.expiry_" + suffix),
            ).fetchone()[0]
            assert actual == source.event_seq


@pytest.mark.parametrize(
    "op",
    [
        SetTimeRunning("start", 0, 1),
        SetTimeRunning("rate", True, 1),
        SetTimeRunning("rate", 2, None),
        AdvanceSessionTime(True),
        AdvanceSessionTime(1, budget=0),
    ],
)
def test_invalid_time_request_has_no_writes(session, op):
    before = session[0]._conn.total_changes
    with pytest.raises(StateMachineError):
        submit(session, op, "invalid")
    assert session[0]._conn.total_changes == before


def test_time_grant_required_before_any_state_or_admission_write(session):
    sm, sid, p, ctx, *_ = session
    start(session)
    cmd = command(sm, sid, p, ctx, AdvanceSessionTime(30), "unauthorized-time")
    before = sm._conn.total_changes
    with pytest.raises(StateMachineError) as error:
        sm.submit_command(cmd, p, context=replace(ctx, can_advance_time=False))
    assert error.value.code == "unauthorized"
    assert sm._conn.total_changes == before


@pytest.mark.parametrize("terminal", [False, True], ids=["rollover", "terminal-close"])
def test_combat_pending_budget_must_finish_before_the_next_command(
    tmp_path, package_data, context, terminal
):
    from dnd_support import create, initialize
    from modern_support import modern_data, modern_loader
    from test_combat_closure import close_command, pc_attack
    from test_hold_effect_candidate import pass_command

    from trpg_state_machine.package import _validate

    assets = modern_loader()
    data = modern_data(package_data, assets, npc_hp=1)
    data["time_binding"] = asdict(TimeBinding())
    for actor in data["actors"]:
        actor.pop("npc_state", None)
    p = _validate(data)
    ctx = replace(context, can_advance_time=True)
    with StateMachine(tmp_path / "combat-budget.db", dnd_loader=assets) as sm:
        sid = create(sm, p, ctx)
        fixture = DeadlinePort(sm)
        sm._session_runtime.time.consumers["fixture"] = fixture
        for n in range(10):
            fixture.put(sid, str(n), 1)
        assert initialize(sm, sid, p, ctx).status == "committed"
        if terminal:
            closes_round = pc_attack(sm, sid, p, ctx)
        else:
            snapshot = sm.read_combat_snapshot(sid, p, context=ctx)
            handoff = pass_command(sid, snapshot, "same-round-handoff")
            assert sm.submit_command(handoff, p, context=ctx).status == "committed"
            snapshot = sm.read_combat_snapshot(sid, p, context=ctx)
            closes_round = pass_command(sid, snapshot, "end-combat-round")
        before = sm.read_combat_snapshot(sid, p, context=ctx)
        with pytest.raises(StateMachineError) as pending:
            sm.submit_command(closes_round, p, context=ctx)
        assert pending.value.code == "time_advance_pending"
        s = (sm, sid, p, ctx, Clock(), Scheduler(Clock()))
        assert sync(s).committed_tick == 1 and sync(s).pending_target_tick == 6
        assert sync(s).progress_status == "pending"
        progress = sm._combat_records.turn_progress(sid)
        saved = sm.read_combat_snapshot(sid, p, context=ctx)
        assert (progress["command_id"], progress["phase"], progress["time_target"]) == (
            closes_round.command_id,
            "round_time",
            6,
        )
        assert saved.world_version == progress["execution_version"]
        assert saved.world_version == before.world_version + 2 + int(terminal)
        assert saved.combat_state.round_number == before.combat_state.round_number
        assert not saved.combat_state.ended
        if terminal:
            assert saved.combat_state.dead_ids == {closes_round.payload.target_id}
        else:
            assert saved.character_states == before.character_states
        assert len(settled(s)) == 8
        assert sm.get_command_receipt(sid, closes_round.command_id, p, context=ctx) is None
        rng = sm.read_rng_context(sid, p, context=ctx)
        events = sm.read_events(sid, p, context=ctx)
        with pytest.raises(StateMachineError) as cancelled:
            submit(s, SetTimeRunning("cancel"), "cancel")
        assert cancelled.value.code == "combat_phase_pending"
        followup = close_command(sm, sid, p, ctx, key="after-pending")
        with pytest.raises(StateMachineError) as refused:
            sm.submit_command(followup, p, context=ctx)
        assert refused.value.code == "combat_phase_pending"
        assert sync(s).pending_target_tick == 6 and sync(s).progress_status == "pending"
        assert sm.read_combat_snapshot(sid, p, context=ctx) == saved
        assert sm.read_events(sid, p, context=ctx) == events
        receipt = sm.submit_command(closes_round, p, context=ctx)
        assert receipt.status == "committed", receipt
        assert sync(s).committed_tick == 6 and sync(s).progress_status == "completed"
        assert len(settled(s)) == 10
        after = sm.read_combat_snapshot(sid, p, context=ctx)
        assert after.combat_state.ended is terminal
        assert after.combat_state.round_number == before.combat_state.round_number + int(
            not terminal
        )
        assert sm.read_rng_context(sid, p, context=ctx) == rng
        assert sm._combat_records.turn_progress(sid) is None
        final_events = sm.read_events(sid, p, context=ctx)
        assert final_events[: len(events)] == events
        assert sm.submit_command(closes_round, p, context=ctx) == receipt
        assert sm.read_events(sid, p, context=ctx) == final_events
        assert sync(s).committed_tick == 6


def test_cancelling_target_cannot_discard_unsettled_work_at_committed_time(session):
    fixture = port(session)
    fixture.put(session[1], "hazard", 18, "waiting")
    submit(session, AdvanceSessionTime(60, "activity"), "activity")
    assert sync(session).committed_tick == 18 and sync(session).progress_status == "waiting"
    assert (
        submit(session, SetTimeRunning("cancel"), "cancel-denied").error_code
        == "time_advance_pending"
    )
    assert sync(session).pending_target_tick == 60
    fixture.cancel(session[1], "hazard")  # the domain, not Runtime, cancels the actual work
    assert submit(session, SetTimeRunning("cancel"), "cancel").status == "committed"
    assert sync(session).pending_target_tick is None and sync(session).committed_tick == 18

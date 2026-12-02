"""Validate and transfer the original database's committed combat boundary."""

from string import hexdigits

from .combat import DND_RULESET, process_id
from .commands import receipt_from_json
from .errors import StateMachineError
from .shield_window import retire_recovered_window


def validate_combat_save(machine, row, package, encounter):
    """Validate typed Encounter facts, its pending phase and the fixed clock target."""
    if encounter is None or encounter["ended"] == 1:
        if machine._combat_records.turn_progress(row["session_id"]) is not None:
            raise StateMachineError("invalid_mechanical_state", "Saved combat has no encounter")
        return
    if package.legacy_audit_only or row["ruleset_id"] != DND_RULESET or encounter["ended"] != 0:
        raise StateMachineError("combat_unrestorable", "Unsupported active combat save")
    sid = row["session_id"]
    try:
        snapshot = machine._rules._combat_snapshot(row)
    except (KeyError, TypeError, ValueError) as exc:
        raise StateMachineError(
            "invalid_mechanical_state", "Invalid persisted combat facts"
        ) from exc
    state = snapshot.combat_state
    if (
        state.combat_id != encounter["combat_id"]
        or snapshot.scene_state.scene_id != encounter["scene_id"]
        or state.ended
        or (
            encounter["end_condition_id"] is not None
            and not callable(machine._combat.end_conditions.get(encounter["end_condition_id"]))
        )
    ):
        raise StateMachineError("invalid_mechanical_state", "Saved encounter identity differs")
    phase = machine._combat_records.validate_turn_progress(row, state)
    time = machine._session_runtime.time.progress(sid)
    tick = machine._world_facts.time_state(sid)[1]
    target = phase["time_target"] if phase is not None and phase["phase"] == "round_time" else None
    active_time = time is not None and time["status"] != "completed"
    if (
        type(tick) is not int
        or tick < 0
        or target is not None
        and (type(target) is not int or target < tick)
        or time is not None
        and (
            type(time["target_tick"]) is not int
            or time["status"] not in ("pending", "completed", "waiting", "interrupted")
        )
        or active_time
        and time["target_tick"] < tick
        or active_time
        and time["source"] == "combat"
        and target is not None
        and time["target_tick"] != target
    ):
        raise StateMachineError("invalid_mechanical_state", "Saved combat clock target differs")


def _validate_ledger(connection, session):
    """Check that the saved receipt and event projections have their recorded sources."""
    sid = session["session_id"]
    last = session["event_seq"]
    version = session["world_version"]
    count, minimum, maximum, missing = connection.execute(
        "SELECT count(*),min(e.event_seq),max(e.event_seq),"
        "coalesce(sum(r.event_seq IS NULL OR v.event_seq IS NULL OR e.world_version > ?),0) "
        "FROM events AS e LEFT JOIN event_records AS r USING(session_id,event_seq) "
        "LEFT JOIN event_evidence AS v USING(session_id,event_seq) WHERE e.session_id=?",
        (version, sid),
    ).fetchone()
    if count != last or count and (minimum != 1 or maximum != last or missing):
        raise StateMachineError("invalid_event", "Saved event ledger differs from its Session")
    for identity, principal, raw in connection.execute(
        "SELECT command_id,principal_id,receipt_json FROM command_receipts WHERE session_id=?",
        (sid,),
    ):
        try:
            receipt = receipt_from_json(raw)
            valid = (
                receipt.session_id == sid
                and receipt.command_id == identity
                and principal == session["principal_id"]
                and type(receipt.world_version) is int
                and 0 <= receipt.world_version <= version
                and all(type(seq) is int and 0 < seq <= last for seq in receipt.event_seqs)
                and tuple(sorted(set(receipt.event_seqs))) == receipt.event_seqs
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise StateMachineError("invalid_receipt", "Invalid saved command receipt") from exc
        if not valid:
            raise StateMachineError("invalid_receipt", "Saved receipt differs from its ledger")


def adopt_combat_writer(machine, row, encounter):
    """Adopt validated facts and retire private windows in one Store transaction."""
    sid = row["session_id"]
    writer = machine._store.combat_writer
    previous = encounter["process_id"]
    if type(previous) is not str:
        raise StateMachineError("invalid_mechanical_state", "Invalid saved combat writer identity")
    pid, _, nonce = previous.partition(":")
    if (
        not pid.isascii()
        or not pid.isdecimal()
        or len(nonce) != 32
        or any(digit not in hexdigits for digit in nonce)
    ):
        raise StateMachineError("invalid_mechanical_state", "Invalid saved combat writer identity")
    already_adopted = writer.adopted(sid)
    writer.claim(sid)
    if already_adopted:
        if previous != process_id():
            raise StateMachineError("combat_writer_owned", "Saved combat owner changed")
        return
    machine._session_runtime.guard_time_owner(sid)
    _validate_ledger(machine._conn, row)
    retire_recovered_window(machine._store, machine._session_runtime, row, previous)
    changed = machine._conn.execute(
        "UPDATE combats SET process_id=? WHERE session_id=? AND combat_id=? AND process_id=?",
        (process_id(), sid, encounter["combat_id"], previous),
    )
    if changed.rowcount != 1:
        raise StateMachineError("version_conflict", "Saved combat owner changed")

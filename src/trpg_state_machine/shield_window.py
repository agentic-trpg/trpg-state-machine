"""Transactionally bind one same-process NPC attack to its PC defender's answer."""

from dataclasses import asdict, replace

from dnd5e_engine.evaluation_contracts import CombatIntentPayload

from .choice_models import PendingChoice
from .combat import process_id
from .commands import TypedCommand, receipt_from_json
from .errors import StateMachineError
from .package import canonical_json


def current_window(connection, session_id):
    """Read the keyed Shield checkpoint for this Session, if present."""
    return connection.execute(
        "SELECT * FROM pending_shield_windows WHERE session_id=?", (session_id,)
    ).fetchone()


def guard_shield_window(connection, session):
    """Preserve the decision boundary while the process still owns its input version."""
    # Only the admitted /20 combat input can produce a Shield window.
    if session["mechanical_schema_version"] != "engine-snapshot/20":
        return
    pending = current_window(connection, session["session_id"])
    if (
        pending is not None
        and pending["process_id"] == process_id()
        and pending["input_world_version"] == session["world_version"]
    ):
        raise StateMachineError("combat_choice_pending", "Resolve the current combat choice")


def retire_recovered_window(store, session, previous_owner):
    """Retire the old writer's unadopted attack and preserve its private prompt for audit."""
    store.require_write()
    connection = store.connection
    sid = session["session_id"]
    pending = current_window(connection, sid)
    if pending is None:
        return
    key = pending["source_command_id"]
    saved = connection.execute(
        "SELECT receipt_json FROM command_receipts WHERE session_id=? AND command_id=?",
        (sid, key),
    ).fetchone()
    receipt = receipt_from_json(saved[0]) if saved is not None else None
    prompt = receipt.pending_choice if receipt is not None else None
    if (
        pending["process_id"] != previous_owner
        or receipt is None
        or receipt.status != "pending_choice"
        or receipt.session_id != sid
        or receipt.command_id != key
        or receipt.actor_id != pending["attacker_id"]
        or receipt.world_version != pending["input_world_version"]
        or receipt.world_version > session["world_version"]
        or prompt is None
        or prompt.choice_kind != "combat.shield_reaction"
        or prompt.pending_operation_id != key
        or prompt.authorized_responder != pending["defender_id"]
    ):
        raise StateMachineError("storage_error", "Shield checkpoint differs from its receipt")
    historical = replace(
        receipt,
        status="rejected",
        error_code="choice_closed",
        pending_choice=None,
        historical_choice=prompt,
    )
    connection.execute(
        "UPDATE command_receipts SET receipt_json=? WHERE session_id=? AND command_id=?",
        (canonical_json(asdict(historical)), sid, key),
    )
    connection.execute("DELETE FROM pending_shield_windows WHERE session_id=?", (sid,))


class ShieldWindows:
    """Keep the attack identity and private hit token in the existing short transaction."""

    def __init__(self, store, runtime, sessions):
        """Bind the existing command ledger and actor authorization."""
        self.store = store
        self.runtime = runtime
        self.sessions = sessions

    def create(self, command, token):
        """Insert the one pause and prepare its defender-facing prompt."""
        self.store.require_write()
        sid = command.session_id
        connection = self.store.connection
        connection.execute("DELETE FROM pending_shield_windows WHERE session_id=?", (sid,))
        connection.execute(
            "INSERT INTO pending_shield_windows "
            "(session_id,source_command_id,attacker_id,defender_id,payload_json,"
            "input_world_version,checkpoint_token,process_id) VALUES (?,?,?,?,?,?,?,?)",
            (
                sid,
                command.command_id,
                command.actor_id,
                command.payload.target_id,
                command.payload.model_dump_json(),
                command.expected_world_version,
                token,
                process_id(),
            ),
        )
        return PendingChoice(
            command.command_id,
            command.payload.target_id,
            "combat.shield_reaction",
            ("accept", "decline"),
            None,
        )

    def for_response(self, response):
        """Route this response using its original prompt, even after that window closed."""
        receipt = self.store.connection.execute(
            "SELECT receipt_json FROM command_receipts WHERE session_id=? AND command_id=?",
            (response.session_id, response.payload.pending_operation_id),
        ).fetchone()
        if receipt is None:
            return None
        saved = receipt_from_json(receipt[0])
        prompt = saved.pending_choice or saved.historical_choice
        return prompt if prompt and prompt.choice_kind == "combat.shield_reaction" else None

    def check(self, response, fingerprint, session, context, prompt):
        """Authorize the exact defender, then check replay, process and fixed version."""
        self.sessions._authorize_command(session, response.actor_id, response.payload, context)
        self.sessions._npc_handoff_command_guard(response)
        if response.actor_id != prompt.authorized_responder:
            raise StateMachineError("unauthorized", "Choice belongs to another actor")
        if replay := self.runtime._command_replay(response, fingerprint):
            return replay, None, None
        pending = current_window(self.store.connection, response.session_id)
        if pending is None or pending["source_command_id"] != prompt.pending_operation_id:
            return None, None, "choice_closed"
        if pending["defender_id"] != prompt.authorized_responder:
            raise StateMachineError("storage_error", "Shield checkpoint differs from its prompt")
        if pending["process_id"] != process_id():
            return None, None, "combat_unrestorable"
        if self.runtime.version_conflict(session, response):
            return None, None, "version_conflict"
        if pending["input_world_version"] != session["world_version"]:
            return None, pending, "choice_stale"
        return None, pending, None

    def resume(self, pending, response):
        """Bind the privileged continuation to the original command and receipt identity."""
        original = TypedCommand(
            pending["session_id"],
            pending["source_command_id"],
            pending["attacker_id"],
            "combat.intent",
            CombatIntentPayload.model_validate_json(pending["payload_json"]),
            pending["input_world_version"],
        )
        if original.payload.target_id != pending["defender_id"]:
            raise StateMachineError("storage_error", "Shield checkpoint has a different target")
        return original, replace(original, command_id=response.command_id)

    def source_is_authorized(self, original):
        """Distinguish a revoked handoff grant from malformed provenance and faults."""
        try:
            self.sessions._npc_handoff_command_guard(original)
        except StateMachineError as error:
            if error.code != "unauthorized":
                raise
            return False
        return True

    def adopt_source(self, original, response, session, version):
        """Finalize the suspended attack with the answer's atomically adopted events."""
        self.store.require_write()
        receipt = self.runtime.receipt(original.session_id, original.command_id)
        prompt = receipt.pending_choice if receipt is not None else None
        if (
            receipt is None
            or receipt.status != "pending_choice"
            or receipt.actor_id != original.actor_id
            or prompt is None
            or prompt.choice_kind != "combat.shield_reaction"
            or prompt.pending_operation_id != original.command_id
            or prompt.authorized_responder != response.actor_id
        ):
            raise StateMachineError(
                "storage_error", "Shield source receipt differs from its answer"
            )
        connection = self.store.connection
        adopted = tuple(
            record[0]
            for record in connection.execute(
                "SELECT event_seq FROM event_records WHERE session_id=? "
                "AND event_seq>? AND source_command_id=? ORDER BY event_seq",
                (original.session_id, session["event_seq"], response.command_id),
            )
        )
        completed = replace(
            receipt,
            status="committed",
            world_version=version,
            event_seqs=receipt.event_seqs + adopted,
            error_code=None,
            pending_choice=None,
            historical_choice=prompt,
            resolution_command_id=response.command_id,
        )
        connection.execute(
            "UPDATE command_receipts SET receipt_json=? WHERE session_id=? AND command_id=?",
            (canonical_json(asdict(completed)), original.session_id, original.command_id),
        )

    def abandon_source(self, session):
        """Retire a locally invalidated checkpoint and its provisional source receipt."""
        retire_recovered_window(self.store, session, process_id())

    def close(self, response):
        """Consume the pending metadata together with the committed answer and attack."""
        self.store.require_write()
        changed = self.store.connection.execute(
            "DELETE FROM pending_shield_windows WHERE session_id=? AND source_command_id=?",
            (response.session_id, response.payload.pending_operation_id),
        )
        if changed.rowcount != 1:
            raise StateMachineError("version_conflict", "Shield window changed")

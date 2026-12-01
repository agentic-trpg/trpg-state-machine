"""Run one bounded enemy turn from an adopted NPC combat goal.

The goal is a narrow machine value, not interpreted prose. The Rule Engine
remains responsible for action legality, costs, dice, and turn handoff.
"""

import json
from dataclasses import dataclass
from hashlib import sha256

from dnd5e_engine.evaluation_contracts import CombatIntentPayload

from .choice_models import ChoiceRespondOperationPayload
from .commands import TypedCommand
from .errors import StateMachineError
from .models import TrustedContext


@dataclass(frozen=True, slots=True)
class EnemyTurnResult:
    """Report bounded policy progress and the public command receipts it obtained."""

    status: str
    receipts: tuple
    turn_serial: int | None
    npc_state_version: int | None


class NPCCombatPolicyRuntime:
    """Project one adopted goal and submit at most move, attack, and Pass."""

    def _policy_closed_combat(self, session_id, receipts):
        """Recognize a terminal combat event owned by a committed policy stage.

        Follow only that stage's durable event identities, so another command
        ending the same Turn cannot make this policy run appear completed.
        """
        with self._transaction():
            for receipt in receipts:
                if receipt.status != "committed":
                    continue
                source_id = receipt.resolution_command_id or receipt.command_id
                event_seqs = receipt.event_seqs
                if receipt.resolution_command_id is not None:
                    response = self._session_runtime.receipt(session_id, source_id)
                    if response is not None and response.status == "committed":
                        event_seqs = response.event_seqs
                for seq in event_seqs:
                    event = self._read_event(session_id, seq)
                    if event.source_command_id not in (receipt.command_id, source_id):
                        raise StateMachineError(
                            "invalid_event", "Policy receipt event has another command source"
                        )
                    if (
                        event.event_type == "combat.engine_event"
                        and event.payload.get("engine_event", {}).get("type") == "combat_ended"
                    ):
                        return True
        return False

    def _enemy_policy(self, session_id, npc_id, package, context):
        """Read only the controlled NPC's current policy goal and source version."""
        with self._transaction():
            self._session(session_id, package, context)
            if type(context) is not TrustedContext or npc_id not in context.controlled_npc_ids:
                raise StateMachineError("unauthorized", "Enemy policy requires NPC control")
            grant = self._conn.execute(
                "SELECT principal_id FROM npc_access WHERE session_id=? AND observer_id=?",
                (session_id, npc_id),
            ).fetchone()
            if grant is None:
                raise StateMachineError("unauthorized", "Enemy policy grant is absent")
            state = self._conn.execute(
                "SELECT npc_state_version FROM npc_states WHERE session_id=? AND npc_id=?",
                (session_id, npc_id),
            ).fetchone()
            goal = self._conn.execute(
                "SELECT payload_json FROM npc_private_records WHERE session_id=? AND npc_id=? "
                "AND record_kind='goal' AND record_id='goal.combat.policy' AND is_current=1",
                (session_id, npc_id),
            ).fetchone()
            if state is None or goal is None:
                return None
            payload = json.loads(goal[0])
            if payload.get("status") != "active" or payload.get("text") not in ("engage", "hold"):
                return None
            return payload["text"], state[0]

    def run_enemy_turn(
        self,
        session_id,
        npc_id,
        package,
        *,
        context,
        attack_id,
        expected_combat_id,
        expected_turn_serial,
    ):
        """Attempt one controlled enemy Turn from its committed goal.

        The caller fixes the combat and Turn identity before invoking or retrying.
        Durable stage receipts take priority over current state, so a lost reply
        after Pass or a terminal policy action returns the original result. A
        refused active action skips further tactics and tries Pass only on the
        same live Turn.
        """
        if type(attack_id) is not str or not attack_id:
            raise StateMachineError("invalid_request", "An attack source is required")
        if (
            type(expected_combat_id) is not str
            or not expected_combat_id
            or type(expected_turn_serial) is not int
            or expected_turn_serial < 1
        ):
            raise StateMachineError("invalid_request", "Fixed combat and Turn identity required")
        policy = self._enemy_policy(session_id, npc_id, package, context)
        stage_prefix = f"npc-policy:{expected_combat_id}:{expected_turn_serial}:"
        with self._transaction():
            progress = self._combat_records.turn_progress(session_id)
            keys = tuple(
                row[0]
                for row in self._conn.execute(
                    "SELECT command_id FROM command_receipts WHERE session_id=? "
                    "AND command_id>=? AND command_id<? ORDER BY command_id",
                    (session_id, stage_prefix, stage_prefix + "\U0010ffff"),
                )
            )
        if progress is not None and progress["command_id"].startswith(stage_prefix):
            if (
                progress["combat_id"] != expected_combat_id
                or progress["actor_id"] != npc_id
                or progress["payload_json"] is None
                or progress["command_id"].rsplit(":", 2)[-2]
                != sha256(attack_id.encode("utf-8")).hexdigest()[:16]
            ):
                raise StateMachineError("invalid_command", "NPC policy has different saved work")
            pending = TypedCommand(
                session_id,
                progress["command_id"],
                npc_id,
                "combat.intent",
                CombatIntentPayload.model_validate_json(progress["payload_json"]),
                progress["original_version"],
            )
            self.submit_command(pending, package, context=context)
            keys = (*keys, pending.command_id)
        prefixes = {key.rsplit(":", 1)[0] for key in keys}
        if len(prefixes) > 1:
            raise StateMachineError("policy_changed", "Multiple policies used one enemy Turn")
        if prefixes:
            prefix = prefixes.pop()
            try:
                meta_version = int(prefix.rsplit(":", 3)[-3])
                mode, attack_hash = prefix.rsplit(":", 2)[-2:]
            except ValueError as exc:
                raise StateMachineError("invalid_command", "Invalid policy receipt key") from exc
            if (
                mode not in ("engage", "hold")
                or attack_hash != sha256(attack_id.encode("utf-8")).hexdigest()[:16]
            ):
                raise StateMachineError("invalid_command", "Invalid policy receipt mode")
        elif policy is not None:
            mode, meta_version = policy
            attack_hash = sha256(attack_id.encode("utf-8")).hexdigest()[:16]
            prefix = f"{stage_prefix}{meta_version}:{mode}:{attack_hash}"
        else:
            return EnemyTurnResult("no_policy", (), expected_turn_serial, None)
        attempts = (
            int(key.rsplit(":attack-", 1)[-1])
            for key in keys
            if key.startswith(f"{prefix}:attack-")
        )
        attempt = max(attempts, default=0)
        attack_step = f"attack-{attempt}" if attempt else "attack"
        stage_keys = {step: f"{prefix}:{step}" for step in ("move", "pass")}
        stage_keys["attack"] = f"{prefix}:{attack_step}"
        prior = {
            step: self.get_command_receipt(session_id, key, package, context=context)
            for step, key in stage_keys.items()
        }
        abandoned = prior["attack"]
        if (
            abandoned is not None
            and abandoned.status == "rejected"
            and abandoned.error_code == "choice_closed"
            and abandoned.historical_choice is not None
            and abandoned.historical_choice.choice_kind == "combat.shield_reaction"
        ):
            prior["attack"] = None
            stage_keys["attack"] = f"{prefix}:attack-{attempt + 1}"
        receipts = [prior[step] for step in ("move", "attack", "pass") if prior[step] is not None]
        if any(receipt.actor_id != npc_id for receipt in receipts):
            raise StateMachineError("unauthorized", "Policy receipt belongs to another NPC")
        attack = prior["attack"]
        if (
            progress is not None
            and attack is not None
            and attack.resolution_command_id == progress["command_id"]
        ):
            # The defender's answer already committed the attack. Complete only
            # its saved shared phase, including any handoff past this NPC Turn.
            prompt = attack.historical_choice
            if (
                prompt is None
                or progress["combat_id"] != expected_combat_id
                or progress["actor_id"] != prompt.authorized_responder
                or progress["payload_json"] is None
            ):
                raise StateMachineError("invalid_command", "Saved Shield answer differs")
            payload = ChoiceRespondOperationPayload(**json.loads(progress["payload_json"]))
            if payload.pending_operation_id != attack.command_id:
                raise StateMachineError("invalid_command", "Saved Shield answer differs")
            self.submit_command(
                TypedCommand(
                    session_id,
                    progress["command_id"],
                    progress["actor_id"],
                    "choice.respond",
                    payload,
                    progress["original_version"],
                ),
                package,
                context=context,
            )
        if prior["pass"] is not None:
            return EnemyTurnResult(
                "completed"
                if prior["pass"].status == "committed"
                else "waiting"
                if prior["pass"].status == "pending_choice"
                else "blocked",
                tuple(receipts),
                expected_turn_serial,
                meta_version,
            )
        if self._policy_closed_combat(session_id, receipts):
            return EnemyTurnResult("completed", tuple(receipts), expected_turn_serial, meta_version)
        snapshot = self.read_combat_snapshot(session_id, package, context=context)
        combat = snapshot.combat_state
        serial = expected_turn_serial
        if (
            combat.ended
            or combat.combat_id != expected_combat_id
            or combat.turn_serial != serial
            or len(combat.party_ids) != 1
            or combat.encounter_ids != {npc_id}
            or combat.initiative_ids[combat.current_turn_index] != npc_id
        ):
            return EnemyTurnResult("not_enemy_turn", tuple(receipts), serial, meta_version)
        pc_id = next(iter(combat.party_ids))
        if len(prefix) > 230:
            raise StateMachineError("invalid_request", "Combat identity exceeds policy key bound")

        for step in ("move", "attack", "pass"):
            if prior[step] is not None:
                if prior[step].status != "committed":
                    if prior[step].status == "pending_choice":
                        return EnemyTurnResult("waiting", tuple(receipts), serial, meta_version)
                    if step == "pass":
                        return EnemyTurnResult("blocked", tuple(receipts), serial, meta_version)
                    mode = "hold"
                continue
            if self._policy_closed_combat(session_id, receipts):
                return EnemyTurnResult("completed", tuple(receipts), serial, meta_version)
            snapshot = self.read_combat_snapshot(session_id, package, context=context)
            combat = snapshot.combat_state
            if (
                combat.ended
                or combat.combat_id != expected_combat_id
                or combat.turn_serial != serial
                or combat.initiative_ids[combat.current_turn_index] != npc_id
            ):
                return EnemyTurnResult("turn_changed", tuple(receipts), serial, meta_version)
            key = stage_keys[step]
            if self._enemy_policy(session_id, npc_id, package, context) != (
                prefix.rsplit(":", 2)[-2],
                meta_version,
            ):
                return EnemyTurnResult("policy_changed", tuple(receipts), serial, meta_version)
            if step != "pass" and mode != "engage":
                continue
            if step != "pass":
                with self._transaction():
                    visible = self._sessions._npc_combat_target_visible(
                        session_id, npc_id, pc_id, snapshot, package
                    )
                if not visible:
                    continue
                here = combat.actor_zone[npc_id]
                target = combat.actor_zone[pc_id]
                x, y = (int(value) for value in here.split(","))
                tx, ty = (int(value) for value in target.split(","))
                distance = max(abs(tx - x), abs(ty - y))
            if step == "move":
                if mode != "engage" or distance <= 1:
                    continue
                # The evaluator validates this candidate against terrain, budget,
                # occupancy, encounter region, and reactions.
                x += (tx > x) - (tx < x)
                y += (ty > y) - (ty < y)
                payload = CombatIntentPayload(
                    intent_type="move", source_id=npc_id, target_zone_id=f"{x},{y}"
                )
            elif step == "attack":
                if mode != "engage" or distance > 1:
                    continue
                source = (
                    {"stat_block_action_id": attack_id}
                    if npc_id in combat.monster_slug_by_entity
                    else {"weapon_id": attack_id}
                )
                payload = CombatIntentPayload(
                    intent_type="attack", source_id=npc_id, target_id=pc_id, **source
                )
            else:
                payload = CombatIntentPayload(intent_type="pass", source_id=npc_id)
            receipt = self.submit_command(
                TypedCommand(
                    session_id, key, npc_id, "combat.intent", payload, snapshot.world_version
                ),
                package,
                context=context,
            )
            receipts.append(receipt)
            if receipt.status != "committed":
                if receipt.status == "pending_choice":
                    return EnemyTurnResult("waiting", tuple(receipts), serial, meta_version)
                if step == "pass":
                    return EnemyTurnResult("blocked", tuple(receipts), serial, meta_version)
                # A rejected candidate did not advance the Turn. Only the Pass
                # branch may follow, and only after a fresh snapshot check.
                mode = "hold"
            if step == "pass":
                return EnemyTurnResult("completed", tuple(receipts), serial, meta_version)
        return EnemyTurnResult("blocked", tuple(receipts), serial, meta_version)

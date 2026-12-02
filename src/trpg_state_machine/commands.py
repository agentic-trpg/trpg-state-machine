"""Versioned local command boundary; authentication belongs to the caller adapter."""

import json
import re
from copy import deepcopy
from dataclasses import asdict, dataclass, replace

from dnd5e_engine.evaluation_bardic_grant import ExplorationFeaturePayload
from dnd5e_engine.evaluation_contracts import (
    MAX_EXPLORATION_SPELL_TARGETS,
    CheckPayload,
    CombatClosePayload,
    CombatIntentPayload,
    ExplorationEnvironmentalSpellCastPayload,
    ExplorationItemUsePayload,
    ExplorationMultiSpellCastPayload,
    ExplorationSpellCastPayload,
    ItemUsePayload,
    SavePayload,
)
from pydantic import ValidationError

from ._operations import (
    DismissWorldSpell,
    DropItem,
    DropWorldConcentration,
    EnterScene,
    LockDoor,
    MoveActor,
    ObjectState,
    PickupItem,
    PlaceObject,
    SetObjectState,
    SetSceneFlag,
    StepActor,
    TraversePassage,
    UnlockDoor,
)
from .choice_models import (
    ChoiceFinalizeSpellOperationPayload,
    ChoiceRespondOperationPayload,
    PendingChoice,
)
from .combat import InitializeCombat, StartCombat, validate_start_combat
from .combat_opportunity import CombatOpportunity, validate_opportunity
from .combat_withdrawal import CombatWithdraw, validate_withdrawal
from .environment_commands import (
    ENVIRONMENT_COMMANDS,
    ENVIRONMENT_OPERATIONS,
    BatchEnvironment,
    EnvironmentMutation,
    environment_operation_from_data,
    validate_environment_operation,
)
from .errors import StateMachineError
from .game_time import AdvanceGameTime, sync_npc_schedules
from .mechanics import RuleOperation
from .navigation_models import (
    NAVIGATION_OPERATIONS,
    AdvanceNavigation,
    CancelNavigation,
    ResumeNavigation,
    StartNavigation,
)
from .rest_activity import HitDiceSpend, LongRest, ShortRest, validate_short_rest
from .spell_cast_activity import FinishSpellCast, StartSpellCast, validate_spell_cast_activity
from .time_coordination import AdvanceSessionTime, SetTimeRunning, validate_time_operation
from .time_waits import TimeWaitReference, validate_wait_reference
from .world_commands import (
    OPENABLE_CHECK_OPERATIONS,
    WORLD_CAPABILITY_COMMANDS,
    ActivateMechanism,
    AimLight,
    BarObject,
    CheckMechanism,
    ClearJam,
    EquipArmor,
    EquipShield,
    EquipWeapon,
    EquipWearable,
    ForceOpen,
    LockObject,
    PickLock,
    PutItem,
    RepositionObject,
    ServiceMechanism,
    SetLightEnabled,
    SpendItemCharge,
    SwitchLightMode,
    TakeItem,
    UnbarObject,
    UnequipArmor,
    UnequipShield,
    UnequipWeapon,
    UnequipWearable,
    UnlockObject,
)

OPERATIONS = {
    "world.unlock_door": UnlockDoor,
    "world.lock_door": LockDoor,
    "world.pickup_item": PickupItem,
    "world.drop_item": DropItem,
    "activity.start_navigation": StartNavigation,
    "activity.advance_navigation": AdvanceNavigation,
    "activity.resume_navigation": ResumeNavigation,
    "activity.cancel_navigation": CancelNavigation,
    "activity.long_rest": LongRest,
    "activity.short_rest": ShortRest,
    "activity.start_spell_cast": StartSpellCast,
    "activity.finish_spell_cast": FinishSpellCast,
    "world.step_actor": StepActor,
    "world.traverse_passage": TraversePassage,
    "world.place_object": PlaceObject,
    "world.advance_time": AdvanceGameTime,
    "session.advance_time": AdvanceSessionTime,
    "session.set_time_running": SetTimeRunning,
    "rules.check": CheckPayload,
    "rules.save": SavePayload,
    "combat.close": CombatClosePayload,
    "combat.intent": CombatIntentPayload,
    "combat.withdraw": CombatWithdraw,
    "combat.opportunity": CombatOpportunity,
    "combat.item": ItemUsePayload,
    "world.use_item": ExplorationItemUsePayload,
    "world.cast_spell": ExplorationSpellCastPayload,
    "world.use_feature": ExplorationFeaturePayload,
    "world.cast_spell_many": ExplorationMultiSpellCastPayload,
    "choice.respond": ChoiceRespondOperationPayload,
    "choice.finalize_spell": ChoiceFinalizeSpellOperationPayload,
    "world.drop_concentration": DropWorldConcentration,
    "world.dismiss_spell": DismissWorldSpell,
    "combat.initialize": InitializeCombat,
    "combat.start": StartCombat,
    "rule_operation": RuleOperation,
    "enter_scene": EnterScene,
    "set_scene_flag": SetSceneFlag,
    "set_object_state": SetObjectState,
    "move_actor": MoveActor,
}

OPERATIONS.update(WORLD_CAPABILITY_COMMANDS)
OPERATIONS.update(ENVIRONMENT_COMMANDS)


@dataclass(frozen=True, slots=True)
class CheckWorldEffects:
    """Local conditional-world-effects/1, fixed before any rule evaluation."""

    source_ref: str
    preconditions: tuple[SetSceneFlag | SetObjectState, ...] = ()
    on_success: tuple[SetSceneFlag | SetObjectState, ...] = ()
    on_failure: tuple[SetSceneFlag | SetObjectState, ...] = ()


@dataclass(frozen=True, slots=True)
class TypedCommand:
    """Carry Session ID, Command ID, expected world version, actor and operation payload."""

    session_id: str
    command_id: str
    actor_id: str
    command_type: str
    payload: (
        EnvironmentMutation
        | BatchEnvironment
        | PickLock
        | ForceOpen
        | ClearJam
        | ActivateMechanism
        | ServiceMechanism
        | CheckMechanism
        | SetLightEnabled
        | SwitchLightMode
        | AimLight
        | RepositionObject
        | PutItem
        | TakeItem
        | SpendItemCharge
        | EquipArmor
        | UnequipArmor
        | EquipShield
        | UnequipShield
        | EquipWeapon
        | UnequipWeapon
        | EquipWearable
        | UnequipWearable
        | LockObject
        | UnlockObject
        | BarObject
        | UnbarObject
        | EnterScene
        | SetSceneFlag
        | SetObjectState
        | MoveActor
        | StepActor
        | TraversePassage
        | PlaceObject
        | RuleOperation
        | InitializeCombat
        | StartCombat
        | CombatIntentPayload
        | CombatWithdraw
        | CombatOpportunity
        | ItemUsePayload
        | ExplorationItemUsePayload
        | ExplorationEnvironmentalSpellCastPayload
        | ExplorationSpellCastPayload
        | ExplorationFeaturePayload
        | ExplorationMultiSpellCastPayload
        | ChoiceRespondOperationPayload
        | ChoiceFinalizeSpellOperationPayload
        | LongRest
        | ShortRest
        | StartSpellCast
        | FinishSpellCast
        | CombatClosePayload
        | CheckPayload
        | SavePayload
        | AdvanceGameTime
        | AdvanceSessionTime
        | SetTimeRunning
        | StartNavigation
        | AdvanceNavigation
        | ResumeNavigation
        | CancelNavigation
        | PickupItem
        | DropItem
        | DropWorldConcentration
        | DismissWorldSpell
        | UnlockDoor
        | LockDoor
    )
    expected_world_version: int
    schema_version: str = "sm-command/1"
    check_world_effects: CheckWorldEffects | None = None
    time_wait: TimeWaitReference | None = None


@dataclass(frozen=True, slots=True)
class CommandReceipt:
    """Record the durable command outcome, including dated prompts and adopted answers.

    An attack resolved through a Shield Reaction can reference the defender's exact
    answer as the source of the adopted attack events. An invalidated prompt is audit evidence.
    """

    session_id: str
    command_id: str
    actor_id: str
    status: str
    world_version: int
    event_seqs: tuple[int, ...]
    error_code: str | None = None
    pending_choice: PendingChoice | None = None
    pending_choices: tuple[PendingChoice, ...] | None = None
    historical_choice: PendingChoice | None = None
    resolution_command_id: str | None = None


def receipt_from_json(raw: str) -> CommandReceipt:
    """Decode a durable JSON Command Receipt and restore event sequences as tuples."""
    data = json.loads(raw)
    data["event_seqs"] = tuple(data["event_seqs"])
    if data.get("pending_choices") is not None:
        data["pending_choices"] = tuple(
            _pending_choice_from_json_fields(fields) for fields in data["pending_choices"]
        )
    if data.get("pending_choice") is not None:
        data["pending_choice"] = _pending_choice_from_json_fields(data["pending_choice"])
    if data.get("historical_choice") is not None:
        data["historical_choice"] = _pending_choice_from_json_fields(data["historical_choice"])
    return CommandReceipt(**data)


def _pending_choice_from_json_fields(fields: dict) -> PendingChoice:
    """Restore the ordered option IDs of a persisted prompt."""
    return PendingChoice(**{**fields, "allowed_options": tuple(fields["allowed_options"])})


def validate_command(command: TypedCommand) -> None:
    """Validate the command envelope and its closed supported payload shape.

    Check identity strings, expected versions, command/payload tag agreement, schema
    markers and optional wait references, delegating domain payload validation as
    needed. Raise structured validation errors; shape validity alone grants no actor
    authority, world precondition or permission to commit.
    """
    if type(command) is not TypedCommand or command.schema_version != "sm-command/1":
        raise StateMachineError("invalid_command", "Expected sm-command/1")
    if any(
        type(v) is not str or not v.strip() or len(v) > 256
        for v in (command.session_id, command.command_id, command.actor_id, command.command_type)
    ):
        raise StateMachineError("invalid_command", "Command identities must be bounded strings")
    if type(command.expected_world_version) is not int or command.expected_world_version < 0:
        raise StateMachineError("invalid_operation", "Expected a nonnegative integer version")
    if command.time_wait is not None:
        validate_wait_reference(command.time_wait)
        if type(command.payload) in (
            AdvanceGameTime,
            AdvanceSessionTime,
            SetTimeRunning,
            RuleOperation,
            ExplorationItemUsePayload,
            ExplorationEnvironmentalSpellCastPayload,
            ExplorationSpellCastPayload,
            ExplorationFeaturePayload,
            ExplorationMultiSpellCastPayload,
            ChoiceRespondOperationPayload,
            ChoiceFinalizeSpellOperationPayload,
            LongRest,
            ShortRest,
            StartSpellCast,
            StartCombat,
        ):
            raise StateMachineError(
                "invalid_time_wait", "This operation cannot be a domain wait reply"
            )
    effects = command.check_world_effects
    if effects is not None:
        if (
            command.command_type != "rules.check"
            or type(effects) is not CheckWorldEffects
            or type(effects.source_ref) is not str
            or not re.fullmatch(r"gm\.[a-zA-Z0-9_.-]{1,120}", effects.source_ref)
        ):
            raise StateMachineError(
                "invalid_command", "Expected a fixed trusted GM effect proposal"
            )
        for operations in (effects.preconditions, effects.on_success, effects.on_failure):
            if type(operations) is not tuple or len(operations) > 16:
                raise StateMachineError("invalid_command", "At most sixteen typed world operations")
            for operation in operations:
                if type(operation) not in (SetSceneFlag, SetObjectState):
                    raise StateMachineError("invalid_command", "Conditional effects are world-only")
                if any(
                    type(v) is not str or not v or len(v) > 256
                    for k, v in asdict(operation).items()
                    if k not in ("value", "state")
                ):
                    raise StateMachineError("invalid_command", "Invalid world operation reference")
                try:
                    for value in asdict(operation).values():
                        if isinstance(value, str):
                            value.encode("utf-8", errors="strict")
                except UnicodeEncodeError as exc:
                    raise StateMachineError("invalid_command", "Invalid Unicode reference") from exc
                if (type(operation) is SetSceneFlag and type(operation.value) is not bool) or (
                    type(operation) is SetObjectState and type(operation.state) is not ObjectState
                ):
                    raise StateMachineError(
                        "invalid_command", "Invalid typed world operation value"
                    )
    operation_type = OPERATIONS.get(command.command_type)
    if (
        command.command_type == "world.cast_spell"
        and type(command.payload) is ExplorationEnvironmentalSpellCastPayload
    ):
        operation_type = ExplorationEnvironmentalSpellCastPayload
    if operation_type is None or type(command.payload) is not operation_type:
        raise StateMachineError("unsupported_operation", "Unknown command or payload type")
    if operation_type is ChoiceRespondOperationPayload:
        payload = command.payload
        if (
            type(payload.pending_operation_id) is not str
            or not payload.pending_operation_id.strip()
            or len(payload.pending_operation_id) > 256
            or type(payload.selected_option_id) is not str
            or payload.selected_option_id not in ("accept", "decline", "choose_target", "forgo")
            or (
                payload.selected_option_id == "choose_target"
                and (
                    type(payload.target_id) is not str
                    or not payload.target_id.strip()
                    or len(payload.target_id) > 256
                )
            )
            or (payload.selected_option_id != "choose_target" and payload.target_id is not None)
        ):
            raise StateMachineError("invalid_operation", "Expected a bounded choice ID and option")
        return
    if operation_type is ChoiceFinalizeSpellOperationPayload:
        payload = command.payload
        if (
            type(payload.pending_operation_id) is not str
            or not payload.pending_operation_id.strip()
            or len(payload.pending_operation_id) > 256
            or type(payload.target_ids) is not tuple
            or not 1 <= len(payload.target_ids) <= MAX_EXPLORATION_SPELL_TARGETS
            or any(
                type(value) is not str or not value.strip() or len(value) > 256
                for value in payload.target_ids
            )
            or len(set(payload.target_ids)) != len(payload.target_ids)
        ):
            raise StateMachineError(
                "invalid_operation", "Expected a choice ID and distinct targets"
            )
        return
    if operation_type is LongRest:
        return
    if operation_type is StartCombat:
        validate_start_combat(command.payload)
        return
    if operation_type is CombatWithdraw:
        validate_withdrawal(command.payload)
        return
    if operation_type is CombatOpportunity:
        validate_opportunity(command.payload)
        return
    if operation_type is DropWorldConcentration:
        return
    if operation_type is DismissWorldSpell:
        if any(
            type(value) is not str or not value.strip() or len(value) > 1024
            for value in asdict(command.payload).values()
        ):
            raise StateMachineError("invalid_operation", "Expected an exact spell application")
        return
    if operation_type in (StartSpellCast, FinishSpellCast):
        if operation_type is FinishSpellCast and command.time_wait is None:
            raise StateMachineError(
                "invalid_time_wait", "Casting completion needs its deadline wait"
            )
        validate_spell_cast_activity(command.payload)
        return
    if operation_type is ShortRest:
        validate_short_rest(command.payload)
        return
    if type(command.payload) in ENVIRONMENT_OPERATIONS:
        validate_environment_operation(command.payload)
        return
    if type(command.payload) in NAVIGATION_OPERATIONS:
        payload = command.payload
        if (
            payload.schema_version != "navigation-activity/1"
            or type(payload.activity_id) is not str
            or not re.fullmatch(r"activity\.[a-zA-Z0-9_.-]{1,119}", payload.activity_id)
        ):
            raise StateMachineError(
                "invalid_operation", "Expected a bounded navigation activity identity"
            )
        if type(payload) is StartNavigation:
            if any(
                type(v) is not str or not v or len(v) > 128
                for v in (payload.target_scene_id, payload.target_cell)
            ):
                raise StateMachineError("invalid_operation", "Expected explicit Scene and Cell")
        elif (
            type(payload.expected_activity_version) is not int
            or payload.expected_activity_version < 1
        ):
            raise StateMachineError("invalid_operation", "Expected a positive activity version")
        return
    if type(command.payload) is EquipWeapon and command.payload.grip not in (
        "auto",
        "one_handed",
        "two_handed",
    ):
        raise StateMachineError("invalid_operation", "Weapon grip must be one or two handed")
    local_version = {
        StepActor: "actor-step/1",
        TraversePassage: "passage-traversal/1",
        PlaceObject: "object-placement/1",
        PickupItem: "item-transfer/1",
        DropItem: "item-transfer/1",
        UnlockDoor: "door-lock/1",
        LockDoor: "door-lock/1",
    }.get(type(command.payload))
    if local_version and command.payload.schema_version != local_version:
        raise StateMachineError("invalid_operation", "Unsupported local spatial operation version")
    if type(command.payload) in (AdvanceSessionTime, SetTimeRunning):
        validate_time_operation(command.payload)
        return
    if type(command.payload) is AdvanceGameTime:
        if any(
            type(v) is not int or not 0 <= v <= 2147483647 for v in asdict(command.payload).values()
        ):
            raise StateMachineError("invalid_operation", "Expected bounded integer game ticks")
        if command.payload.next_tick < command.payload.expected_tick:
            raise StateMachineError("invalid_operation", "Game time cannot move backwards")
        return
    if type(command.payload) in (
        CombatIntentPayload,
        CombatClosePayload,
        CheckPayload,
        SavePayload,
        ItemUsePayload,
        ExplorationItemUsePayload,
        ExplorationEnvironmentalSpellCastPayload,
        ExplorationSpellCastPayload,
        ExplorationFeaturePayload,
        ExplorationMultiSpellCastPayload,
    ):
        try:
            type(command.payload).model_validate(deepcopy(command.payload))
        except ValidationError as exc:
            raise StateMachineError("invalid_command", "Invalid Engine intent schema") from exc
        if isinstance(command.payload, CombatIntentPayload) and command.payload.source_id not in (
            None,
            command.actor_id,
        ):
            raise StateMachineError("invalid_actor", "Intent source differs from trusted actor")
        if (
            type(command.payload) is ItemUsePayload
            and command.payload.target_id != command.actor_id
        ):
            raise StateMachineError("invalid_target", "Drinking a potion requires self target")
        if (
            isinstance(command.payload, CheckPayload)
            and command.payload.actor_id != command.actor_id
        ):
            raise StateMachineError("invalid_actor", "Check subject differs from trusted actor")
        if type(command.payload) is SavePayload and command.payload.target_id != command.actor_id:
            raise StateMachineError("invalid_actor", "Save subject differs from trusted actor")
        return
    if type(command.payload) is RuleOperation:
        operation = command.payload
        if operation.difficulty is not None and (
            type(operation.difficulty) is not int or not 1 <= operation.difficulty <= 7
        ):
            raise StateMachineError(
                "invalid_operation", "Synthetic difficulty must be 1..7 or None"
            )
        fields = asdict(operation)
        fields.pop("difficulty")
    else:
        fields = asdict(command.payload)
    for key, value in fields.items():
        if type(command.payload) is RepositionObject and key in (
            "expected_orientation",
            "to_orientation",
        ):
            if value is not None and value not in ("north", "east", "south", "west"):
                raise StateMachineError("invalid_operation", "Invalid object orientation")
        elif type(command.payload) is AimLight and key in ("expected_direction", "direction"):
            if value not in ("north", "east", "south", "west"):
                raise StateMachineError("invalid_operation", "Invalid light direction")
        elif key in ("value", "enabled"):
            if type(value) is not bool:
                raise StateMachineError("invalid_operation", "Flag must be boolean")
        elif (
            key == "tool_instance_id"
            and value is None
            and type(command.payload) in (ForceOpen, ClearJam, ServiceMechanism, CheckMechanism)
        ):
            continue
        elif not isinstance(value, str) or not value or len(value) > 256:
            raise StateMachineError("invalid_operation", "Invalid operation field")


def command_fingerprint(command, package, context):
    """Compute a Command Fingerprint using the supplied Package digest and rules binding.

    Live execution uses the admitted Session pin.
    """
    from .session_runtime import _fingerprint

    return _fingerprint(command, package.package_digest, package.ruleset_binding, context)


class _DiscardStepCandidate(Exception):
    """Exit the isolated movement scope by rollback after fixing its rule inputs."""


class CommandRuntime:
    """Coordinate authorized command dispatch, savepoints and durable outcomes."""

    def _authorize_command(self, row, actor_id, payload, context):
        """Delegate actor and payload authorization to SessionAccess."""
        return self._sessions._authorize_command(row, actor_id, payload, context)

    def _world_operation_capability(self, row, payload):
        """Check whether SessionAccess admits the requested world operation."""
        return self._sessions._world_operation_capability(row, payload)

    def _command_replay(self, command, fingerprint):
        """Look up Command Replay by Session, Command ID and Command Fingerprint."""
        return self._session_runtime._command_replay(command, fingerprint)

    def _prepare_step_candidate(self, command, package, context, fingerprint, saves, previous):
        """Replay a direct action's admitted prefix, then discard its candidate."""
        from .world_mechanisms import _StepSaveCandidate

        try:
            self._commit_world_command(
                command,
                package,
                context,
                fingerprint,
                mechanism_saves=saves,
                _step_probe=True,
                _choice_owner=previous,
            )
        except _StepSaveCandidate as candidate:
            return candidate
        except _DiscardStepCandidate:
            return None

    def _run_step_saves(self, command, package, context, fingerprint, saves, *, resume=None):
        """Adopt ordered saves, evaluating each newly discovered gate outside the writer."""
        from .action_pending import ActionChoiceReply, PendingActionChoice
        from .world_mechanisms import _StepSaveCandidate

        while True:
            try:
                return self._commit_world_command(
                    command,
                    package,
                    context,
                    fingerprint,
                    mechanism_saves=saves,
                    _action_resume=resume,
                )
            except _StepSaveCandidate as candidate:
                key, request, grant = candidate.key, candidate.request, candidate.grant
                fixed = (*key, request)
                prepared, waiting, _ = self._objects.mechanisms.evaluate_direct_saves(
                    (fixed,), stop_on_failure=grant is not None, action_choice=grant is not None
                )
                if waiting is None:
                    saves.update(prepared)
                    continue
                prompt_id = command.command_id
                replies = ()
                previous = None
                if resume is not None:
                    import hashlib

                    previous, response, response_fingerprint, _ = resume
                    replies = previous.step_replies
                    identity = (command.command_id, command.expected_world_version, key)
                    prompt_id = (
                        "ordered-save:" + hashlib.sha256(repr(identity).encode()).hexdigest()
                    )
                choice = PendingChoice(
                    prompt_id,
                    command.actor_id,
                    "rules.bardic_inspiration",
                    ("accept", "decline"),
                    grant.expires_tick,
                )
                receipt = CommandReceipt(
                    command.session_id,
                    command.command_id,
                    command.actor_id,
                    "pending_choice",
                    command.expected_world_version,
                    (),
                    pending_choice=choice,
                )
                if resume is not None:
                    replies += (
                        ActionChoiceReply(
                            response,
                            response_fingerprint,
                            replace(receipt, command_id=response.command_id),
                        ),
                    )
                pending = PendingActionChoice(
                    command,
                    fingerprint,
                    (fixed,),
                    {**saves, **prepared},
                    waiting,
                    grant,
                    receipt,
                    replies,
                )
                return self._register_pending_action_choice(
                    pending,
                    package,
                    context,
                    request.rng_context,
                    previous=previous,
                )

    def _respond_step_action_choice(self, response, package, context, fingerprint):
        """Replay authorized replies before continuing an ordered action outside Store locks."""
        from .action_pending import PendingActionChoice

        sid = response.session_id
        with self._transaction():
            row = self._session(sid, package, context)
            self._authorize_command(row, response.actor_id, response.payload, context)
            pending = self._pending_action_choices.get(sid)
            if replay := self._command_replay(response, fingerprint):
                if isinstance(pending, PendingActionChoice) and self._command_replay(
                    pending.command, pending.fingerprint
                ):
                    self._discard_pending_action_choice(sid, expected=pending)
                return replay
            if not isinstance(pending, PendingActionChoice) or (
                type(pending.command.payload) not in (StepActor, SetLightEnabled, SetObjectState)
                or pending.command.actor_id != response.actor_id
            ):
                raise StateMachineError("choice_stale", "Ordered save choice changed")
            for reply in pending.step_replies:
                if reply.command.command_id == response.command_id:
                    if reply.fingerprint != fingerprint:
                        raise StateMachineError(
                            "idempotency_conflict", "Reply key has different content"
                        )
                    return reply.receipt
            if response.payload.pending_operation_id != (
                pending.receipt.pending_choice.pending_operation_id
            ):
                raise StateMachineError("choice_stale", "Ordered save prompt changed")
            if response.expected_world_version != pending.command.expected_world_version:
                raise StateMachineError("version_conflict", "Ordered save reply version changed")
        return self._respond_action_choice(pending, response, package, context, fingerprint)

    def _respond_action_choice(self, pending, response, package, context, fingerprint):
        """Resolve a fixed save and co-commit the action and its replies."""
        from .action_pending import resolve_action_save_choice

        ordered = type(pending.command.payload) in (StepActor, SetLightEnabled, SetObjectState)
        with self._transaction():
            row = self._session(response.session_id, package, context)
            self._authorize_command(row, response.actor_id, response.payload, context)
            if replay := self._command_replay(response, fingerprint):
                self._discard_pending_action_choice(response.session_id, expected=pending)
                return replay
            if response.actor_id != pending.command.actor_id:
                raise StateMachineError("unauthorized", "Action choice belongs to another actor")
            self._guard_pending_action_owner(response.session_id, expected=pending)
            if self._session_runtime.version_conflict(row, response):
                self._discard_pending_action_choice(response.session_id, expected=pending)
                raise StateMachineError("version_conflict", "Choice reply version changed")
            if not ordered:
                tick = self._world_facts.time_state(response.session_id)[1]
                if tick >= pending.grant.expires_tick:
                    self._discard_pending_action_choice(response.session_id, expected=pending)
                    raise StateMachineError("choice_expired", "Bardic grant expired")
                grant = self._world.characters.effects.held_bardic_inspiration(
                    response.session_id, response.actor_id, tick
                )
                if grant != pending.grant:
                    self._discard_pending_action_choice(response.session_id, expected=pending)
                    raise StateMachineError("choice_stale", "Bardic grant changed")
                oid, operation_id = pending.waiting_key
                gate = (
                    self._objects.mechanisms.config(response.session_id, oid)
                    .operation(operation_id)
                    .save_gate
                )
                request, _, _ = pending.prepared[pending.waiting_key]
                current = self._objects.mechanisms._save_request(
                    row,
                    package,
                    response.actor_id,
                    gate,
                    pending.command.command_id,
                    oid,
                )
                if current != request:
                    self._discard_pending_action_choice(response.session_id, expected=pending)
                    raise StateMachineError("choice_stale", "Action save facts changed")
        prepared = dict(pending.prepared)
        if ordered:
            request, _, _ = prepared.pop(pending.waiting_key)
            candidate = self._prepare_step_candidate(
                pending.command, package, context, pending.fingerprint, prepared, pending
            )
            if (
                candidate is None
                or candidate.key != pending.waiting_key
                or candidate.request != request
                or candidate.grant != pending.grant
            ):
                self._discard_pending_action_choice(response.session_id, expected=pending)
                raise StateMachineError("choice_stale", "Action save facts changed")
        request, result, _ = pending.prepared[pending.waiting_key]
        resolved = resolve_action_save_choice(
            request, result, pending.grant, use=response.payload.selected_option_id == "accept"
        )
        prepared[pending.waiting_key] = resolved
        resume = (pending, response, fingerprint, prepared)
        if ordered:
            return self._run_step_saves(
                pending.command, package, context, pending.fingerprint, prepared, resume=resume
            )
        return self.submit_command(
            pending.command,
            package,
            context=context,
            _action_resume=resume,
        )

    def submit_command(
        self, command: TypedCommand, package, *, context, _action_resume=None
    ) -> CommandReceipt:
        """Authorize and submit a command, returning its Command Receipt.

        Resume admitted combat work through Command Continuation under its original Command ID
        or return the saved Command Receipt on Command Replay. Route rule operations to
        the async coordinator and synthetic checks to their isolated path. Other domain effects
        run under a savepoint. An ordinary refusal rolls back effects before the Command Receipt
        records a rejection, conflict or choice. Storage, binding and invalid rule-result failures
        propagate. Success follows Store commit and publication. A running event loop requires
        the async entrypoint for rule commands.
        """
        validate_command(command)
        with self._transaction():
            admitted = self._session(command.session_id, package, context)
            self._session_runtime.guard_time_owner(command.session_id)
            self._session_runtime.admit(admitted)
            fingerprint = self._session_runtime.fingerprint(command, admitted, context)
            if self._combat_records.turn_progress(command.session_id) is not None:
                from .rule_execution import RuleExecution

                flow = RuleExecution(self._combat).turn_flow
                _, progress, replay = flow.admit(command, package, context, fingerprint)
            else:
                flow = progress = replay = None
        if replay is not None:
            return replay
        if progress is not None:
            return flow.resume(command, package, context, fingerprint)
        original_command = command
        if _action_resume is None:
            pending = self._pending_action_choices.get(command.session_id)
            if pending is not None:
                if command.command_id == pending.command.command_id:
                    if fingerprint != pending.fingerprint:
                        raise StateMachineError(
                            "idempotency_conflict", "Pending action key has different content"
                        )
                    with self._transaction():
                        if replay := self._command_replay(command, fingerprint):
                            self._discard_pending_action_choice(
                                command.session_id, expected=pending
                            )
                            return replay
                    return pending.receipt
                if type(command.payload) is ChoiceRespondOperationPayload:
                    if (
                        command.payload.selected_option_id
                        not in pending.receipt.pending_choice.allowed_options
                    ):
                        raise StateMachineError("invalid_operation", "Choice option is not offered")
                    if type(pending.command.payload) in (
                        StepActor,
                        SetLightEnabled,
                        SetObjectState,
                    ):
                        return self._respond_step_action_choice(
                            command, package, context, fingerprint
                        )
                    if command.payload.pending_operation_id != pending.command.command_id:
                        raise StateMachineError(
                            "action_choice_pending", "Resolve the current action"
                        )
                    from .action_pending import (
                        PendingAttackChoice,
                        PendingPickSaveChoice,
                        PendingSpellSaveChoice,
                    )

                    if isinstance(
                        pending,
                        (PendingAttackChoice, PendingPickSaveChoice, PendingSpellSaveChoice),
                    ):
                        import asyncio

                        try:
                            asyncio.get_running_loop()
                        except RuntimeError:
                            return asyncio.run(
                                self._submit_dnd(command, package, context, fingerprint)
                            )
                        raise StateMachineError(
                            "async_context_required", "Use await submit_command_async"
                        )
                    return self._respond_action_choice(
                        pending, command, package, context, fingerprint
                    )
                raise StateMachineError("action_choice_pending", "Resolve the current action")
            self._guard_pending_action_owner(command.session_id)
            if type(command.payload) is ChoiceRespondOperationPayload:
                with self._transaction():
                    row = self._session(command.session_id, package, context)
                    self._authorize_command(row, command.actor_id, command.payload, context)
                    if replay := self._command_replay(command, fingerprint):
                        return replay
        if package.legacy_audit_only:
            raise StateMachineError(
                "legacy_rules_audit_only", "Old package permits audit reads only"
            )
        if type(command.payload) in (
            CombatIntentPayload,
            CombatWithdraw,
            ItemUsePayload,
            ExplorationItemUsePayload,
            ExplorationEnvironmentalSpellCastPayload,
            ExplorationSpellCastPayload,
            ExplorationFeaturePayload,
            ExplorationMultiSpellCastPayload,
            ChoiceRespondOperationPayload,
            ChoiceFinalizeSpellOperationPayload,
            LongRest,
            ShortRest,
            StartSpellCast,
            FinishSpellCast,
            CombatClosePayload,
            CheckPayload,
            SavePayload,
            *OPENABLE_CHECK_OPERATIONS,
            CheckMechanism,
        ):
            import asyncio

            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return asyncio.run(self._submit_dnd(command, package, context, fingerprint))
            raise StateMachineError("async_context_required", "Use await submit_command_async")
        if type(command.payload) is RuleOperation:
            return self._submit_mechanical(command, package, context, fingerprint)
        command = self._session_runtime.prepare_timed_command(
            command, package, context, fingerprint
        )
        prepared = None
        mechanism_saves = _action_resume[3] if _action_resume is not None else {}
        if type(command.payload) in (StepActor, SetLightEnabled, SetObjectState):
            return self._run_step_saves(command, package, context, fingerprint, {})
        if type(command.payload) is InitializeCombat:
            with self._transaction():
                row = self._session(command.session_id, package, context)
                self._authorize_command(row, command.actor_id, command.payload, context)
                if replay := self._command_replay(command, fingerprint):
                    return replay
                prepared = self._prepare_combat(dict(row), package)
        elif type(command.payload) is StartCombat:
            with self._transaction():
                row = self._session(command.session_id, package, context)
                self._authorize_command(row, command.actor_id, command.payload, context)
                self._session_runtime.authorize_time_wait_reply(row, package, command, context)
                self._npc_handoff_command_guard(command)
                if replay := self._command_replay(command, fingerprint):
                    return replay
                if not self._session_runtime.version_conflict(row, command):
                    try:
                        prepared = self._combat.prepare_start(row, package, command)
                    except StateMachineError as exc:
                        prepared = exc
            if prepared is not None and not isinstance(prepared, StateMachineError):
                try:
                    prepared = self._combat.evaluate_start(command, package, prepared)
                except StateMachineError as exc:
                    prepared = exc
        return self._commit_world_command(
            command,
            package,
            context,
            fingerprint,
            mechanism_saves=mechanism_saves,
            original_command=original_command,
            prepared=prepared,
            _action_resume=_action_resume,
        )

    def _commit_world_command(
        self,
        command,
        package,
        context,
        fingerprint,
        *,
        mechanism_saves,
        prepared=None,
        original_command=None,
        _action_resume=None,
        _step_probe=False,
        _choice_owner=None,
    ):
        """Apply one candidate or roll back at ordered save discovery.

        A probe can never commit or record a receipt. Fixed gate results are
        matched, then adopted in order before the next gate yields its input.
        """
        opening_flow = None
        with self._transaction(write=True):
            row = self._session(command.session_id, package, context)
            self._authorize_command(row, command.actor_id, command.payload, context)
            wait = self._session_runtime.authorize_time_wait_reply(row, package, command, context)
            self._npc_handoff_command_guard(command)
            replay = self._command_replay(command, fingerprint)
            if replay is not None:
                if _step_probe:
                    raise _DiscardStepCandidate
                if _action_resume is not None:
                    _, response, response_fingerprint, _ = _action_resume
                    answer_replay = self._command_replay(response, response_fingerprint)
                    if answer_replay is None:
                        raise StateMachineError(
                            "choice_closed", "Original action already completed"
                        )
                    self._discard_pending_action_choice(
                        command.session_id, expected=_action_resume[0]
                    )
                    return answer_replay
                return replay
            self._session_runtime.guard_combat_phase_key(
                command, self._combat_records.turn_progress(command.session_id), wait=wait
            )
            self._guard_pending_action_owner(
                command.session_id,
                expected=_action_resume[0] if _action_resume is not None else _choice_owner,
            )
            version = row["world_version"]
            error = None
            status = "committed"
            if self._session_runtime.version_conflict(row, command):
                status, error = "conflict", "version_conflict"
            else:
                self._conn.execute("SAVEPOINT command_effects")
                try:
                    if command.time_wait is not None:
                        self._session_runtime.time.waits.validate(row, package, command)
                    if type(command.payload) in NAVIGATION_OPERATIONS:
                        events = self._activities.operate(
                            row,
                            package,
                            command.payload,
                            actor_id=command.actor_id,
                            command_id=command.command_id,
                        )
                    elif type(command.payload) is InitializeCombat:
                        events = self._initialize_combat(row, package, prepared)
                    elif type(command.payload) is StartCombat:
                        if isinstance(prepared, StateMachineError):
                            raise prepared
                        if prepared is None:
                            raise StateMachineError("version_conflict", "Opening facts changed")
                        events = self._combat.start(row, package, command, prepared)
                    elif type(command.payload) is CombatOpportunity:
                        events = self._combat.declare_opportunity(row, package, command)
                    else:
                        events = self._operate(
                            row,
                            package,
                            command.payload,
                            actor_id=command.actor_id,
                            source_command_id=command.command_id,
                        )
                    events.extend(
                        self._session_runtime.finish_time_wait_reply(row, package, command, events)
                    )
                    if type(command.payload) not in (
                        AdvanceGameTime,
                        AdvanceSessionTime,
                        SetTimeRunning,
                    ):
                        step_saves = (
                            dict(mechanism_saves)
                            if type(command.payload) in (StepActor, SetLightEnabled, SetObjectState)
                            and mechanism_saves is not None
                            else None
                        )
                        token = self._objects.mechanisms._prepared_saves.set(
                            mechanism_saves if step_saves is None else step_saves
                        )
                        source_token = self._objects.mechanisms._source_command.set(command)
                        try:
                            if type(command.payload) is StartCombat:
                                events = self._package_effects._expand_events(
                                    row,
                                    package,
                                    events,
                                    command.command_id,
                                    pass_audit_count=len(events) - 1,
                                )
                            else:
                                events = self._expand_events(
                                    row, package, events, command.command_id
                                )
                            if step_saves:
                                raise StateMachineError(
                                    "version_conflict", "Prepared ordered save source changed"
                                )
                        finally:
                            self._objects.mechanisms._source_command.reset(source_token)
                            self._objects.mechanisms._prepared_saves.reset(token)
                    if _step_probe:
                        raise _DiscardStepCandidate
                    if type(command.payload) not in (InitializeCombat, StartCombat):
                        events.extend(
                            sync_npc_schedules(
                                self, command.session_id, command.command_id, package
                            )
                        )
                        if len(events) > 32:
                            raise StateMachineError(
                                "event_cascade_limit", "Bounded schedule cascade exceeded"
                            )
                    if events:
                        version = self._session_runtime.stage_outcome(command, row, package, events)
                    if type(command.payload) is StartCombat:
                        from .rule_execution import RuleExecution

                        flow = RuleExecution(self._combat).turn_flow
                        flow.begin(
                            original_command,
                            fingerprint,
                            row,
                            version,
                            self._combat_records.active_id(command.session_id),
                            "turn_start",
                            opening=True,
                        )
                        opening_flow = flow
                except StateMachineError as exc:
                    if exc.code in {
                        "storage_error",
                        "session_reconciliation_required",
                        "invalid_rule_result",
                        "rule_evaluation_failed",
                        "rule_schema_error",
                        "ruleset_binding_mismatch",
                        "invalid_time_wait_result",
                    }:
                        raise
                    self._conn.execute("ROLLBACK TO command_effects")
                    self._store._scope.read_memo.clear()
                    version = row["world_version"]
                    status = (
                        "pending_choice"
                        if exc.code == "mechanism_needs_choice"
                        else "conflict"
                        if exc.code == "version_conflict"
                        else "rejected"
                    )
                    error = exc.code
                finally:
                    self._conn.execute("RELEASE command_effects")
            if _step_probe:
                raise _DiscardStepCandidate
            if opening_flow is None:
                receipt = self._session_runtime.finish(
                    command, context, fingerprint, row, status, version, error
                )
                if _action_resume is not None:
                    pending, response, response_fingerprint, _ = _action_resume
                    for reply in pending.step_replies:
                        self._authorize_command(
                            row, reply.command.actor_id, reply.command.payload, context
                        )
                        self._session_runtime.finish(
                            reply.command, context, reply.fingerprint, row, status, version, error
                        )
                    self._authorize_command(row, response.actor_id, response.payload, context)
                    response_receipt = self._session_runtime.finish(
                        response,
                        context,
                        response_fingerprint,
                        row,
                        status,
                        version,
                        error,
                    )
        self._session_runtime.refresh_time_drivers()
        if opening_flow is not None:
            return opening_flow.resume(original_command, package, context, fingerprint)
        if _action_resume is not None:
            self._discard_pending_action_choice(command.session_id, expected=_action_resume[0])
            return response_receipt
        return receipt

    def get_command_receipt(self, session_id, command_id, package, *, context):
        """Authorize reading a Command Receipt or this runtime's provisional action prompt."""
        with self._transaction():
            row = self._session(session_id, package, context)
            pending = self._pending_action_choices.get(session_id)
            if pending is not None:
                from .action_pending import PendingAttackChoice

                receipt = pending.receipt if pending.command.command_id == command_id else None
                if (
                    type(pending.command.payload) in (StepActor, SetLightEnabled, SetObjectState)
                    or isinstance(pending, PendingAttackChoice)
                ) and receipt is None:
                    receipt = next(
                        (
                            reply.receipt
                            for reply in pending.step_replies
                            if reply.command.command_id == command_id
                        ),
                        None,
                    )
                if receipt is not None:
                    if receipt.pending_choice.authorized_responder != row["pc_actor_id"] and (
                        not isinstance(pending, PendingAttackChoice)
                        or receipt.pending_choice.authorized_responder
                        not in context.controlled_npc_ids
                    ):
                        raise StateMachineError("unauthorized", "Action choice holder changed")
                    return receipt
            receipt = self._session_runtime.receipt(session_id, command_id)
            if receipt is None:
                return None
            self._authorize_receipt_actor(row, receipt, context)
            return receipt

    @staticmethod
    def _authorize_receipt_actor(row, receipt, context):
        """Enforce the current PC or controlled-NPC grant on a persisted Command Receipt."""
        if receipt.actor_id != row["pc_actor_id"] and (
            receipt.actor_id not in context.controlled_npc_ids
        ):
            raise StateMachineError("unauthorized", "Actor control grant has been revoked")

    def get_command_rolls(self, session_id, command_id, package, *, context):
        """Project Roll Evidence from a committed command or an authorized live action choice.

        Return None for an unknown Command ID, otherwise a JSON-ready mapping with
        status and rolls, including Initiative, attacks and Death Saving Throws.
        Committed rolls follow the Command Receipt's event order. Initiative Ties
        have separate evidence records. Advantage and disadvantage sources are
        projected independently when present. A Repeated Saving Throw includes the
        triggering Effect Instance ID.
        A roll_detail of None means the stored event lacks detailed Roll Evidence.
        Rest hit-die values are adjusted per-die healing, while Cure Wounds dice are
        raw faces. An empty rolls list means no supported roll was found. This read
        uses neither rule evaluation nor RNG. The selected PC's neutral Bardic marker
        links to private original Roll Evidence.
        """
        from .pending_bardic_checks import BARDIC_CHECK_PENDING_EVENT, pending_bardic_roll

        with self._transaction():
            row = self._session(session_id, package, context)
            pending = self._pending_action_choices.get(session_id)
            if pending is not None and pending.command.command_id != command_id:
                pending = None
            if pending is not None:
                from .action_pending import (
                    PendingAttackChoice,
                    PendingPickSaveChoice,
                    PendingSpellSaveChoice,
                )

                if pending.receipt.pending_choice.authorized_responder != row["pc_actor_id"] and (
                    not isinstance(pending, PendingAttackChoice)
                    or pending.receipt.pending_choice.authorized_responder
                    not in context.controlled_npc_ids
                ):
                    raise StateMachineError("unauthorized", "Action choice holder changed")
                rolls = []
                events = (
                    tuple(step.save for step in pending.progress.saves)
                    if isinstance(pending, PendingAttackChoice)
                    else tuple(step.original for step in pending.progress.steps)
                    if isinstance(pending, PendingSpellSaveChoice)
                    else tuple(
                        event
                        for _, result, _ in pending.prepared.values()
                        for event in result.proposed_events
                    )
                )
                if isinstance(pending, PendingPickSaveChoice):
                    events = pending.check[1].proposed_events + events
                for event in events:
                    if event.type not in ("check_rolled", "save_rolled"):
                        continue
                    data = event.model_dump(mode="json")
                    rolls.append(
                        {
                            "event_seq": None,
                            "type": data["type"],
                            **{
                                key: data[key]
                                for key in (
                                    "target_id",
                                    "actor_id",
                                    "ability",
                                    "skill",
                                    "tool",
                                    "dc",
                                    "advantage",
                                    "natural",
                                    "modifier",
                                    "roll_total",
                                    "succeeded",
                                    "advantage_sources",
                                    "disadvantage_sources",
                                )
                                if key in data
                            },
                            "roll_detail": data.get("roll_detail"),
                        }
                    )
                return {
                    "session_id": session_id,
                    "command_id": command_id,
                    "status": "pending_choice",
                    "rolls": rolls,
                }
            receipt = self._session_runtime.receipt(session_id, command_id)
            if receipt is None:
                return None
            self._authorize_receipt_actor(row, receipt, context)
            rolls = []
            for seq in receipt.event_seqs:
                event = self._read_event(session_id, seq)
                if event.source_command_id not in (command_id, receipt.resolution_command_id):
                    raise StateMachineError(
                        "invalid_event", "Receipt event has another command source"
                    )
                if event.event_type == BARDIC_CHECK_PENDING_EVENT:
                    if receipt.actor_id != row["pc_actor_id"]:
                        raise StateMachineError("unauthorized", "Bardic choice holder changed")
                    engine = pending_bardic_roll(self._conn, receipt, event)
                else:
                    engine = event.payload.get("engine_event")
                if not isinstance(engine, dict) or engine.get("type") not in (
                    "check_rolled",
                    "save_rolled",
                    "attack_rolled",
                    "attack_missed_position",
                    "death_save_rolled",
                    "initiative_rolled",
                    "initiative_tie_resolved",
                    "rest_resolved",
                    "healing_applied",
                ):
                    continue
                if engine["type"] == "initiative_rolled":
                    rolls.append(
                        {
                            "event_seq": seq,
                            "type": engine["type"],
                            "actor_id": engine["actor_id"],
                            "modifier": engine["modifier"],
                            "modifier_source": engine["modifier_source"],
                            "exhaustion_penalty": engine["exhaustion_penalty"],
                            "natural": engine["faces"][engine["kept_index"]],
                            "roll_total": engine["total"],
                            "advantage": engine["mode"],
                            "advantage_sources": engine["advantage_sources"],
                            "disadvantage_sources": engine["disadvantage_sources"],
                            "roll_detail": {
                                "faces": engine["faces"],
                                "kept_index": engine["kept_index"],
                            },
                        }
                    )
                    continue
                if engine["type"] == "initiative_tie_resolved":
                    rolls.append(
                        {
                            "event_seq": seq,
                            "type": engine["type"],
                            "total": engine["total"],
                            "actor_ids": engine["actor_ids"],
                            "ordered_ids": engine["ordered_ids"],
                            "selection_indices": engine["selection_indices"],
                        }
                    )
                    continue
                if engine["type"] == "attack_missed_position" and engine.get("roll_detail") is None:
                    # Current empty-cell attacks complete without a die. Older
                    # rolled events retain their original query representation.
                    continue
                if engine["type"] == "rest_resolved":
                    if engine.get("hit_dice"):
                        rolls.append(
                            {
                                "event_seq": seq,
                                "type": "hit_dice_healing",
                                "actor_id": engine["actor_id"],
                                "hit_dice": engine["hit_dice"],
                                "hp_regained": engine["hp_regained"],
                            }
                        )
                    continue
                if engine["type"] == "healing_applied":
                    if engine.get("roll_detail") is not None:
                        rolls.append(
                            {
                                "event_seq": seq,
                                "type": "healing_applied",
                                "target_id": engine["target_id"],
                                "amount": engine["amount"],
                                "hp_gained": event.payload.get("hp_gained"),
                                "roll_detail": engine["roll_detail"],
                            }
                        )
                    continue
                rolls.append(
                    {
                        "event_seq": seq,
                        "type": engine["type"],
                        **{
                            field: engine[field]
                            for field in (
                                "actor_id",
                                "attacker_id",
                                "target_id",
                                "target_cell",
                                "ability",
                                "dc",
                                "advantage",
                                "natural",
                                "modifier",
                                "roll_total",
                                "dice_expression",
                                "outcome",
                                "running_successes",
                                "running_failures",
                                "succeeded",
                                "advantage_sources",
                                "disadvantage_sources",
                                "is_hit",
                                "is_crit",
                                "is_opportunity_attack",
                            )
                            if field in engine
                        },
                        **(
                            {"effect_instance_id": engine["effect_instance_id"]}
                            if event.event_type == "combat.engine_event"
                            and engine["type"] == "save_rolled"
                            and "effect_instance_id" in engine
                            else {}
                        ),
                        **(
                            {
                                field: event.payload[field]
                                for field in ("mechanism_object_id", "source_kind", "source_ref")
                            }
                            if event.event_type == "rules.save_rolled"
                            and event.payload.get("source_kind") == "world_object"
                            and {"mechanism_object_id", "source_ref"} <= event.payload.keys()
                            else {}
                        ),
                        "roll_detail": engine.get("roll_detail"),
                    }
                )
            return {
                "session_id": session_id,
                "command_id": command_id,
                "status": receipt.status,
                "rolls": rolls,
            }


def world_command_from_data(data):
    """Closed local data adapter. Context/capabilities never come from these fields."""
    if type(data) is not dict or set(data) - {"time_wait"} != {
        "session_id",
        "command_id",
        "actor_id",
        "command_type",
        "payload",
        "expected_world_version",
        "schema_version",
    }:
        raise StateMachineError("invalid_command", "Expected the complete local command envelope")
    kind = data["command_type"]
    if type(kind) is not str or kind not in (
        *WORLD_CAPABILITY_COMMANDS,
        *ENVIRONMENT_COMMANDS,
        "world.step_actor",
        "world.advance_time",
        "session.advance_time",
        "session.set_time_running",
        "world.traverse_passage",
        "world.place_object",
        "world.unlock_door",
        "world.lock_door",
        "world.pickup_item",
        "world.drop_item",
        "world.use_item",
        "world.equip_wearable",
        "world.unequip_wearable",
        "rules.save",
        "world.cast_spell",
        "world.use_feature",
        "world.cast_spell_many",
        "choice.respond",
        "choice.finalize_spell",
        "world.drop_concentration",
        "world.dismiss_spell",
        "enter_scene",
        "move_actor",
        "set_object_state",
        "activity.start_navigation",
        "activity.advance_navigation",
        "activity.resume_navigation",
        "activity.cancel_navigation",
        "activity.long_rest",
        "activity.short_rest",
        "activity.start_spell_cast",
        "activity.finish_spell_cast",
    ):
        raise StateMachineError("unsupported_operation", "Unregistered world operation")
    if type(data["payload"]) is not dict:
        raise StateMachineError("invalid_command", "Expected a typed payload mapping")
    try:
        payload = data["payload"]
        if kind == "set_object_state":
            payload = {**payload, "state": ObjectState(payload["state"])}
        if kind in ("choice.finalize_spell", "world.cast_spell_many") or (
            kind == "world.cast_spell" and "target_ids" in payload
        ):
            targets = payload.get("target_ids")
            if type(targets) not in (list, tuple):
                raise ValueError("Expected ordered spell targets")
            payload = {**payload, "target_ids": tuple(targets)}
        if kind == "world.use_item":
            area = payload.get("area_target")
            if type(area) is dict and type(area.get("target_ids")) is list:
                payload = {
                    **payload,
                    "area_target": {**area, "target_ids": tuple(area["target_ids"])},
                }
        if kind == "activity.short_rest" and "hit_dice" in payload:
            selections = payload["hit_dice"]
            if type(selections) not in (list, tuple):
                raise ValueError("Expected ordered Hit Dice selections")
            payload = {**payload, "hit_dice": tuple(HitDiceSpend(**spend) for spend in selections)}
        operation = (
            environment_operation_from_data(kind, payload)
            if kind in ENVIRONMENT_COMMANDS
            else ExplorationEnvironmentalSpellCastPayload(**payload)
            if kind == "world.cast_spell" and "target" in payload
            else SavePayload.model_validate_json(json.dumps(payload))
            if kind == "rules.save"
            else OPERATIONS[kind](**payload)
        )
        ref = data.get("time_wait")
        if ref is not None:
            if type(ref) is not dict or set(ref) != {"wait_id", "version"}:
                raise StateMachineError("invalid_time_wait", "Expected a closed wait reference")
            ref = TimeWaitReference(**ref)
        command = TypedCommand(**{**data, "payload": operation, "time_wait": ref})
    except (TypeError, ValueError, KeyError) as exc:
        raise StateMachineError("invalid_command", "Unknown or missing payload fields") from exc
    validate_command(command)
    return command

"""Admit the Engine's empty-delta standalone saving throw result."""

from dnd5e_engine.evaluation_bardic_check import BARDIC_INSPIRATION_SOURCE
from dnd5e_engine.evaluation_contracts import MechanismSaveNotApplicable, SaveNotApplicable
from dnd5e_engine.evaluation_roll_bonus import select_save_bonus_dice
from dnd5e_engine.events import RollDieModifier, SaveRolled

from .errors import StateMachineError


def save_changes(request, result):
    """Require a bound save or a verified unchanged-RNG applicability outcome.

    An automatic failure leaves RNG unchanged. Indexed dice must match the
    request's selected sources, order and signed contribution.
    """
    payload = request.payload
    if result.state_delta.operations or len(result.proposed_events) != 1:
        raise StateMachineError("invalid_rule_result", "Save requires empty Delta and one event")
    event = result.proposed_events[0]
    if isinstance(event, (MechanismSaveNotApplicable, SaveNotApplicable)):
        # validate_dnd_result already verified the exact source and unchanged RNG.
        return ()
    if type(event) is not SaveRolled or any(
        getattr(event, field) != getattr(payload, field) for field in ("target_id", "ability", "dc")
    ):
        raise StateMachineError(
            "invalid_rule_result", "Save event differs from adjudicated request"
        )
    detail = event.roll_detail
    invalid = (
        type(event.succeeded) is not bool
        or type(event.roll_total) is not int
        or type(event.modifier) is not int
        or detail is None
    )
    if not invalid and detail.status == "automatic_failure":
        invalid = bool(
            event.succeeded
            or event.roll_total != 0
            or event.modifier != 0
            or event.natural is not None
            or event.advantage_sources
            or event.disadvantage_sources
            or detail.d20 is not None
            or detail.modifiers
            or result.rng_transition.state_changed
        )
    elif not invalid:
        d20 = detail.d20
        invalid = bool(
            detail.status != "rolled"
            or d20 is None
            or type(event.natural) is not int
            or not 1 <= event.natural <= 20
            or d20.origin != "rng"
            or len(d20.faces) != (1 if event.advantage == "normal" else 2)
            or any(not 1 <= face <= 20 for face in d20.faces)
            or not 0 <= d20.kept_index < len(d20.faces)
            or d20.faces[d20.kept_index] != event.natural
            or not result.rng_transition.state_changed
        )
    if invalid:
        raise StateMachineError("invalid_rule_result", "Incomplete save outcome/RNG")
    if request.save_roll_bonus is not None and detail.status == "rolled":
        expected = select_save_bonus_dice(request.save_roll_bonus, payload.ability)
        actual = tuple(
            die
            for die in detail.modifiers
            if isinstance(die, RollDieModifier)
            and (die.effect_source is not None or die.source != BARDIC_INSPIRATION_SOURCE)
        )
        if len(actual) != len(expected) or any(
            (die.effect_source, die.source, die.sides)
            != (bonus.effect_source, bonus.source, bonus.sides)
            or not 1 <= die.face <= die.sides
            or die.value != bonus.sign * die.face
            for die, bonus in zip(actual, expected, strict=True)
        ):
            raise StateMachineError("invalid_rule_result", "Save dice differ from bound sources")
    return ()

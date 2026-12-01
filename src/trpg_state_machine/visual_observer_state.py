"""Current actor-local facts for shared creature and object sight."""

from dnd5e_engine.evaluation_ruleset import get_default_ruleset
from dnd5e_engine.rules.conditions import Condition
from dnd5e_engine.visual_sight import SEE_INVISIBLE_KEY
from dnd5e_srd_data.schema.condition import ConditionEffectKind

_KNOWN_CONDITIONS = frozenset(condition.value for condition in Condition)


def sight_conditions_unknown(world, sid, actor_id, *, observer):
    """Exclude unknown condition identities and unresolved unconscious awareness.

    Blinded and Invisible are supplied to the sight evaluator as role-specific
    facts. An unconscious creature can still be seen by another observer.
    Read only the active definition closure from the already bound loader.
    A custom visual clause or implication keeps the current sight unresolved.
    """
    characters = world.characters
    names = set(characters.condition_names(sid, actor_id))
    names.update(characters.effects.linked_condition_names(sid, actor_id))
    if observer and Condition.UNCONSCIOUS in names:
        return True
    if not names:
        return False
    visual_conditions = (
        {Condition.BLINDED, Condition.UNCONSCIOUS} if observer else {Condition.INVISIBLE}
    )
    visual_clause = (
        ConditionEffectKind.AUTO_FAIL_SIGHT_CHECKS if observer else ConditionEffectKind.UNSEEN
    )
    default = get_default_ruleset()
    if world.loader is None or world.loader is default:
        return not names <= _KNOWN_CONDITIONS
    pending = list(names)
    while pending:
        name = pending.pop()
        definition = world.loader.get_condition(name)
        if definition is None:
            if name not in _KNOWN_CONDITIONS:
                return True
            continue
        canonical = default.get_condition(name)
        canonical_implications = set(canonical.implies) if canonical is not None else set()
        if (
            _visual_clauses(definition, visual_clause) != _visual_clauses(canonical, visual_clause)
            or (set(definition.implies) ^ canonical_implications) & visual_conditions
        ):
            return True
        implied = set(definition.implies) - names
        pending.extend(implied)
        names.update(implied)
    return False


def _visual_clauses(definition, clause_kind):
    """Extract only the relevant machine-readable clauses for this sight role."""
    if definition is None:
        return []
    return [
        clause.model_copy(update={"qualifier": ""})
        for clause in definition.effects
        if clause.kind == clause_kind
    ]


def observer_blinded(characters, sid, actor_id):
    """Read canonical Blinded from this actor's independent and linked conditions."""
    return "blinded" in characters.condition_names(
        sid, actor_id
    ) or "blinded" in characters.effects.linked_condition_names(sid, actor_id)


def can_see_invisible(characters, sid, actor_id):
    """Recognize only the typed enabled RE grant in this actor's current effects."""
    return any(
        not effect["disabled"]
        and any(
            change["key"] == SEE_INVISIBLE_KEY
            and change["mode"] == "override"
            and change["value"] is True
            for change in effect["changes"]
        )
        for effect in characters.effects.for_targets(sid, (actor_id,))
    )

"""Scoped SM hydration of RE-declared attack facts on a fixed request."""

from dataclasses import dataclass, replace

from dnd5e_engine.evaluation_attack import AttackStageFactNeeds

from trpg_state_machine.rules_adapter import RulesAdapter


@dataclass(frozen=True)
class _Request:
    session_id: str = "session"
    creature_sight_facts: tuple = ()
    faerie_fire_visual_facts: tuple | None = None

    def model_copy(self, *, update):
        """Mirror the immutable RE request update used by the adapter."""
        return replace(self, **update)


def _adapter(sight_reader, visual_reader):
    adapter = RulesAdapter.__new__(RulesAdapter)
    adapter.loader = object()
    adapter.attack_sight_facts = sight_reader
    adapter.attack_visual_facts = visual_reader
    return adapter


def test_stage_hydration_reads_missing_directions_and_visual_target_once():
    reads = []
    adapter = _adapter(
        lambda sid, needs, package: (
            reads.append(("sight", sid, needs)) or tuple((need, False) for need in needs)
        ),
        lambda sid, target: reads.append(("visual", sid, target)) or (),
    )
    checks = []

    def needs(request, loader):
        checks.append(request)
        return AttackStageFactNeeds(
            sight=() if request.creature_sight_facts else ("actor->target", "target->actor"),
            visual_target_id="target" if request.faerie_fire_visual_facts is None else None,
        )

    result = adapter._with_attack_stage_facts(_Request(), object(), needs)

    assert result.creature_sight_facts == (
        ("actor->target", False),
        ("target->actor", False),
    )
    assert result.faerie_fire_visual_facts == ()
    assert reads == [
        ("sight", "session", ("actor->target", "target->actor")),
        ("visual", "session", "target"),
    ]
    assert len(checks) == 2


def test_stage_hydration_keeps_unresolved_absent_and_discovers_later_need():
    reads = []

    def read_sight(sid, needs, package):
        reads.append(needs)
        return (("first", True),) if needs == ("first",) else ()

    adapter = _adapter(
        read_sight,
        lambda sid, target: (_ for _ in ()).throw(AssertionError("visual read")),
    )

    def needs(request, loader):
        if not request.creature_sight_facts:
            return AttackStageFactNeeds(sight=("first",))
        return AttackStageFactNeeds(sight=("second",))

    result = adapter._with_attack_stage_facts(
        _Request(faerie_fire_visual_facts=()), object(), needs
    )

    assert result.creature_sight_facts == (("first", True),)
    assert reads == [("first",), ("second",)]


def test_stage_hydration_early_stop_reuses_supplied_facts():
    adapter = _adapter(
        lambda sid, needs, package: (_ for _ in ()).throw(AssertionError("sight read")),
        lambda sid, target: (_ for _ in ()).throw(AssertionError("visual read")),
    )
    request = _Request(
        creature_sight_facts=(("actor->target", False),), faerie_fire_visual_facts=()
    )

    assert (
        adapter._with_attack_stage_facts(
            request, object(), lambda request, loader: AttackStageFactNeeds()
        )
        is request
    )

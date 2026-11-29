"""RUO-123 confirmed single-instance ending at the component boundary."""

import json

import pytest
from dnd5e_engine.evaluation_ability_effects import ABILITY_KEYS, project_ability_scores
from dnd5e_engine.evaluation_aid import PairedHPTransition
from dnd5e_engine.evaluation_effects import EffectState
from dnd5e_engine.evaluation_field_movement import current_speeds
from dnd5e_engine.evaluation_state import LifecycleRecord
from dnd5e_engine.evaluation_temp_hp import TempHPGrantRequest, decide_temp_hp_grant
from dnd5e_srd_data.schema.common import PassiveEffectChange
from dnd_support import create, initialize, loader, make_package
from test_hold_effect_candidate import pass_command
from test_ongoing_effect_storage import _clock, _effect
from test_real_saves import setup_save
from test_session_time_coordination import submit
from test_timed_spell_cast import ABILITY_SPELL, cast_command, move_command
from test_tremor_world import surface_data
from world_support import setup as setup_world

from trpg_state_machine import AdvanceSessionTime, StateMachine, StateMachineError
from trpg_state_machine.effect_hp_adoption import apply_confirmed_effect_end
from trpg_state_machine.ongoing_effects import StoredCombatDuration

pytest_plugins = ("test_timed_spell_cast",)


def _end(sm, sid, package, effect, *, tick, clears=False, reason="confirmed"):
    """Supply one confirmed source and deadline inside the caller's write scope."""
    return apply_confirmed_effect_end(
        sm._world,
        sid,
        expected=effect,
        expected_expires_tick=tick,
        reason=reason,
        clears_temp_hp_on_end=clears,
        package=package,
        command_id="component.end",
    )


@pytest.mark.parametrize("remove_older_first", [False, True])
def test_confirmed_multifield_end_restores_ac_and_keeps_independent_deadline(
    timed_spell_world, remove_older_first
):
    """Deleting a selected exact instance reveals the older contribution once."""

    def two_fields(spell):
        (passive,) = spell.passive_effects
        (change,) = passive.changes
        return spell.model_copy(
            update={
                "passive_effects": [
                    passive.model_copy(
                        update={
                            "changes": [
                                change.model_copy(update={"key": "system.abilities.dex.value"}),
                                PassiveEffectChange(
                                    key="system.attributes.ac.bonus", mode=2, value="2"
                                ),
                            ]
                        }
                    )
                ]
            }
        )

    session = timed_spell_world(spell_id=ABILITY_SPELL, configure_spell=two_fields)
    sm, sid, package, context = session
    with sm:
        actor = sm.read_session(sid, package, context=context).pc_actor_id
        base_ac = sm.read_character_ac(sid, actor, package, context=context).effective
        for name in ("first", "second"):
            if name == "second":
                assert submit(session, AdvanceSessionTime(1), "end.tick.1").status == "committed"
            receipt = sm.submit_command(
                cast_command(session, spell_id=ABILITY_SPELL, command_id=f"end.{name}"),
                package,
                context=context,
            )
            assert receipt.status == "committed", receipt.error_code
        older, newer = sm.read_noncombat_snapshot(sid, package, context=context).effect_states
        assert older.effect_instance_id != newer.effect_instance_id
        assert sm.read_character_ac(sid, actor, package, context=context).effective == base_ac + 3
        removed, survivor = (older, newer) if remove_older_first else (newer, older)
        removed_tick = 60 if remove_older_first else 61
        survivor_tick = 61 if remove_older_first else 60
        with sm._store.transaction(write=True):
            _end(sm, sid, package, removed, tick=removed_tick)
        assert sm.read_noncombat_snapshot(sid, package, context=context).effect_states == (
            survivor,
        )
        assert sm.read_character_ac(sid, actor, package, context=context).effective == base_ac + 3
        assert (
            sm._session_runtime.time.consumers["effects"].next_boundary(sid, package)
            == survivor_tick
        )
        with (
            pytest.raises(StateMachineError, match="missing|changed"),
            sm._store.transaction(write=True),
        ):
            _end(sm, sid, package, removed, tick=removed_tick)
        with sm._store.transaction(write=True):
            _end(sm, sid, package, survivor, tick=survivor_tick)
        assert sm.read_noncombat_snapshot(sid, package, context=context).effect_states == ()
        assert sm.read_character_ac(sid, actor, package, context=context).effective == base_ac


@pytest.mark.parametrize(
    ("balance", "balance_source", "clears", "expected_balance", "expected_source"),
    [
        (4, "ending", True, 0, None),
        (4, "ending", False, 4, "ending"),
        (0, "none", True, 0, None),
        (4, "other", True, 4, "other"),
    ],
)
def test_confirmed_end_clears_only_matching_remaining_temp_hp(
    tmp_path,
    package_data,
    context,
    balance,
    balance_source,
    clears,
    expected_balance,
    expected_source,
):
    """A depleted, replaced or normally retained balance survives its source end."""
    assets = loader()
    package = make_package(package_data, assets)
    with StateMachine(tmp_path / "end-temp.db", dnd_loader=assets) as sm:
        sid = create(sm, package, context)
        assert initialize(sm, sid, package, context).status == "committed"
        actor = sm.read_session(sid, package, context=context).pc_actor_id
        with sm._store.transaction(write=True):
            ending = {**_effect(actor, "effect.ending", status=""), "effect_instance_id": "end.1"}
            ending["statuses"] = []
            other = {**_effect(actor, "effect.other", status=""), "effect_instance_id": "other.1"}
            other["statuses"] = []
            sm._characters.effects.add_effect(sid, ending)
            sm._characters.effects.add_effect(sid, other)
            source_id = {"ending": "end.1", "other": "other.1"}.get(balance_source)
            if source_id is not None:
                sm._characters.adopt_temp_hp_grant(
                    sid,
                    decide_temp_hp_grant(
                        TempHPGrantRequest(
                            target_id=actor,
                            effect_instance_id=source_id,
                            amount=9,
                            expected_balance=0,
                            expected_source=None,
                            choice=None,
                        )
                    ),
                )
                sm._characters.update_life_state(sid, actor, "temp_hp", balance)
        before_hp = sm._characters.effect_hp_facts(sid, actor)[:2]
        with sm._store.transaction(write=True):
            _end(
                sm,
                sid,
                package,
                EffectState.model_validate_json(json.dumps(ending)),
                tick=None,
                clears=clears,
            )
        life = sm._characters.life(sid, actor)
        assert (life["temp_hp"], life["temp_hp_source"]) == (
            expected_balance,
            {"ending": "end.1", "other": "other.1"}.get(expected_source),
        )
        assert sm._characters.effect_hp_facts(sid, actor)[:2] == before_hp
        assert len(sm._characters.effects.for_targets(sid, (actor,))) == 1


def test_expired_unselected_instance_cannot_return_on_selected_end(timed_spell_world):
    """A previously unselected source leaves at its own deadline before ending the winner."""
    session = timed_spell_world()
    sm, sid, package, context = session
    with sm:
        actor = sm.read_session(sid, package, context=context).pc_actor_id
        base = (
            sm.read_noncombat_snapshot(sid, package, context=context).character_states[0].base_speed
        )
        for name in ("first", "second"):
            if name == "second":
                assert (
                    submit(session, AdvanceSessionTime(1), "end.walk.tick1").status == "committed"
                )
            receipt = sm.submit_command(
                cast_command(session, command_id=f"end.walk.{name}"),
                package,
                context=context,
            )
            assert receipt.status == "committed", receipt.error_code
        older, newer = sm.read_noncombat_snapshot(sid, package, context=context).effect_states
        assert older.effect_instance_id != newer.effect_instance_id
        assert (
            submit(session, AdvanceSessionTime(3600), "end.walk.expire-old").status == "committed"
        )
        assert sm.read_noncombat_snapshot(sid, package, context=context).effect_states == (newer,)
        with sm._store.transaction(write=True):
            _end(sm, sid, package, newer, tick=3601)
        snapshot = sm.read_noncombat_snapshot(sid, package, context=context)
        assert snapshot.effect_states == ()
        target = next(a for a in snapshot.character_states if a.entity_id == actor)
        assert current_speeds(target.base_speed, target.movement_modes, (), actor).walk == base


def test_confirmed_walk_end_keeps_spent_distance_and_refreshes_budget(timed_spell_world):
    """Removing the live Longstrider source updates only the unspent walk budget."""
    session = timed_spell_world(walking=True)
    sm, sid, package, context = session
    with sm:
        cast = sm.submit_command(cast_command(session), package, context=context)
        assert cast.status == "committed", cast.error_code
        assert (
            submit(session, AdvanceSessionTime(3594), "end.walk.last-round").status == "committed"
        )
        assert initialize(sm, sid, package, context).status == "committed"
        start = sm.read_combat_snapshot(sid, package, context=context)
        assert (
            sm.submit_command(
                pass_command(sid, start, "end.walk.npc-pass"), package, context=context
            ).status
            == "committed"
        )
        actor_id = sm.read_session(sid, package, context=context).pc_actor_id
        moved = sm.submit_command(
            move_command(session, "2,0", "end.walk.spend-ten"), package, context=context
        )
        assert moved.status == "committed", moved.error_code
        before = sm.read_combat_snapshot(sid, package, context=context)
        (effect,) = before.effect_states
        assert (
            sm._characters.effects.combat_duration_clocks(sid, before.combat_state.combat_id) == ()
        )
        ledger = before.combat_state.movement_ledgers[actor_id]
        assert (ledger.spent_ft, ledger.distance_ft) == (10, 10)
        with sm._store.transaction(write=True):
            apply_confirmed_effect_end(
                sm._world,
                sid,
                expected=effect,
                expected_expires_tick=3600,
                reason="confirmed",
                clears_temp_hp_on_end=False,
                package=package,
                command_id="end.walk.confirmed",
            )
        after = sm.read_combat_snapshot(sid, package, context=context)
        actor = next(a for a in after.character_states if a.entity_id == actor_id)
        budget = after.combat_state.movement_ledgers[actor_id]
        assert after.effect_states == ()
        assert (budget.spent_ft, budget.distance_ft, actor.movement_remaining) == (10, 10, 20)


def test_confirmed_aid_end_selects_remaining_bonus_after_period_damage(timed_spell_world):
    """Ending strong Aid adopts only the change in effective bonus, then base."""
    session = timed_spell_world(
        spell_id="aid",
        caster_class="cleric",
        caster_subclass="life",
        configure=lambda data: data["rule_bindings"].pop("combat_foundation"),
    )
    sm, sid, package, context = session
    with sm:
        actor = sm.read_session(sid, package, context=context).pc_actor_id

        def hp_and_effects():
            snapshot = sm.read_noncombat_snapshot(sid, package, context=context)
            selected = next(a for a in snapshot.character_states if a.entity_id == actor)
            return (selected.hp_current, selected.hp_max), snapshot.effect_states

        base, _ = hp_and_effects()
        strong = sm.submit_command(
            cast_command(
                session,
                spell_id="aid",
                source_id="class:cleric",
                slot_level=3,
                command_id="end.aid.strong",
            ),
            package,
            context=context,
        )
        assert strong.status == "committed", strong.error_code
        assert hp_and_effects()[0] == (base[0] + 10, base[1] + 10)
        with sm._store.transaction(write=True):
            sm._characters.set_hp(sid, actor, base[0] + 7)
        weak = sm.submit_command(
            cast_command(
                session,
                spell_id="aid",
                source_id="class:cleric",
                slot_level=2,
                command_id="end.aid.weak",
            ),
            package,
            context=context,
        )
        assert weak.status == "committed", weak.error_code
        (_, (strong_effect, weak_effect)) = hp_and_effects()
        with sm._store.transaction(write=True):
            _end(sm, sid, package, strong_effect, tick=28800)
        assert hp_and_effects() == ((base[0] + 2, base[1] + 5), (weak_effect,))
        with sm._store.transaction(write=True):
            _end(sm, sid, package, weak_effect, tick=28800)
        assert hp_and_effects() == ((base[0] - 3, base[1]), ())


def test_fixed_max_only_end_consumes_approved_pair_without_adding_current_hp(
    tmp_path, package_data, context
):
    """The confirmed removal adopts a fixed max-only result through Character."""
    assets = loader()
    package = make_package(package_data, assets)
    with StateMachine(tmp_path / "end-max-only.db", dnd_loader=assets) as sm:
        sid = create(sm, package, context)
        assert initialize(sm, sid, package, context).status == "committed"
        actor = sm.read_session(sid, package, context=context).pc_actor_id
        base_current, base_max, _ = sm._characters.effect_hp_facts(sid, actor)
        effect = {**_effect(actor, "effect.max-only", status=""), "effect_instance_id": "max.1"}
        effect["statuses"] = []
        with sm._store.transaction(write=True):
            sm._characters.effects.add_effect(sid, effect)
            sm._characters.set_hp_pair(
                sid,
                actor,
                PairedHPTransition(
                    expected_current=base_current,
                    expected_maximum=base_max,
                    current=base_current,
                    maximum=base_max + 5,
                    old_bonus=0,
                    new_bonus=5,
                    zero_consequence="none",
                ),
            )
        fixed = PairedHPTransition(
            expected_current=base_current,
            expected_maximum=base_max + 5,
            current=base_current,
            maximum=base_max,
            old_bonus=5,
            new_bonus=0,
            zero_consequence="none",
        )
        with sm._store.transaction(write=True):
            with pytest.raises(StateMachineError, match="ending input differs"):
                apply_confirmed_effect_end(
                    sm._world,
                    sid,
                    expected=EffectState.model_validate_json(json.dumps(effect)),
                    expected_expires_tick=None,
                    reason="confirmed",
                    clears_temp_hp_on_end=False,
                    package=package,
                    command_id="end.max-only.invalid",
                    approved_hp_transition=fixed.model_copy(update={"current": base_current + 1}),
                )
            assert len(sm._characters.effects.for_targets(sid, (actor,))) == 1
            apply_confirmed_effect_end(
                sm._world,
                sid,
                expected=EffectState.model_validate_json(json.dumps(effect)),
                expected_expires_tick=None,
                reason="confirmed",
                clears_temp_hp_on_end=False,
                package=package,
                command_id="end.max-only",
                approved_hp_transition=fixed,
            )
        assert sm._characters.effect_hp_facts(sid, actor)[:2] == (base_current, base_max)
        assert sm._characters.effects.for_targets(sid, (actor,)) == []


@pytest.mark.parametrize(
    ("family", "field"),
    [
        *(("ability", code) for code in ABILITY_KEYS),
        *(("movement", mode) for mode in ("walk", "climb", "swim", "fly", "burrow")),
        *(("sense", sense) for sense in ("darkvision", "blindsight", "tremorsense", "truesight")),
    ],
)
def test_confirmed_end_withdraws_each_typed_field(tmp_path, package_data, context, family, field):
    """The same exact removal leaves RE and the actor sense owner with base facts."""
    sm, sid, package = setup_save(tmp_path, package_data, context)
    with sm:
        actor_id = sm.read_session(sid, package, context=context).pc_actor_id
        actor = next(
            state
            for state in sm.read_noncombat_snapshot(sid, package, context=context).character_states
            if state.entity_id == actor_id
        )
        key = (
            f"system.abilities.{field}.value"
            if family == "ability"
            else f"system.attributes.{family if family == 'movement' else 'senses'}.{field}"
        )
        effect = {
            **_effect(actor_id, f"effect.{family}.{field}", status=""),
            "effect_instance_id": "field.1",
            "statuses": [],
            "changes": [{"key": key, "mode": "add", "value": "10", "priority": 0}],
        }

        def current():
            states = sm.read_noncombat_snapshot(sid, package, context=context).effect_states
            if family == "ability":
                base = {name: getattr(actor, name) for name in ABILITY_KEYS.values()}
                return project_ability_scores(base, states, actor_id)[ABILITY_KEYS[field]]
            if family == "movement":
                return getattr(
                    current_speeds(actor.base_speed, actor.movement_modes, states, actor_id),
                    field,
                )
            return getattr(sm._characters.effective_senses(sid, actor_id), field)

        baseline = current()
        with sm._store.transaction(write=True):
            sm._characters.effects.add_effect(sid, effect)
        assert current() == (baseline or 0) + 10
        with sm._store.transaction(write=True):
            _end(sm, sid, package, EffectState.model_validate_json(json.dumps(effect)), tick=None)
        assert current() == baseline


def test_exact_prevalue_and_savepoint_failure_keep_effect_and_deadline(
    tmp_path, package_data, context, monkeypatch
):
    """A stale request or later failure cannot leave a partly removed instance."""
    sm, sid, package = setup_save(tmp_path, package_data, context)
    with sm:
        actor = sm.read_session(sid, package, context=context).pc_actor_id
        effect = {**_effect(actor, "effect.guarded", status=""), "effect_instance_id": "guard.1"}
        effect["statuses"] = []
        expected = EffectState.model_validate_json(json.dumps(effect))
        with sm._store.transaction(write=True):
            sm._characters.effects.add_effect(sid, effect, expires_tick=60)
        owner = sm._characters.effects
        with sm._store.transaction(write=True):
            with pytest.raises(StateMachineError, match="deadline"):
                _end(sm, sid, package, expected, tick=61)
            with pytest.raises(StateMachineError, match="pre-value"):
                _end(
                    sm,
                    sid,
                    package,
                    expected.model_copy(update={"name": "forged"}),
                    tick=60,
                )
            with pytest.raises(StateMachineError, match="instance ID"):
                _end(
                    sm,
                    sid,
                    package,
                    expected.model_copy(update={"effect_instance_id": None}),
                    tick=60,
                )

            def fail_after_delete(*_args, **_kwargs):
                raise RuntimeError("after-delete")

            with monkeypatch.context() as patch:
                patch.setattr(type(sm._characters), "end_effect_temp_hp", fail_after_delete)
                with pytest.raises(RuntimeError, match="after-delete"):
                    _end(sm, sid, package, expected, tick=60, clears=True)
            assert owner._find_effect(sid, (actor, expected.id, expected.origin, "guard.1"))
            assert owner.next_due_world_effect(sid, 60)["effect_instance_id"] == "guard.1"
            _end(sm, sid, package, expected, tick=60)
        assert owner._find_effect(sid, (actor, expected.id, expected.origin, "guard.1")) is None


def test_combat_clock_requires_its_exact_prevalue(tmp_path, package_data, context):
    """A null world deadline cannot hide an existing combat countdown."""
    sm, sid, package = setup_save(tmp_path, package_data, context)
    with sm:
        actor = sm.read_session(sid, package, context=context).pc_actor_id
        effect = {**_effect(actor, "effect.clock", status=""), "effect_instance_id": "clock.1"}
        effect["statuses"] = []
        expected = EffectState.model_validate_json(json.dumps(effect))
        clock = StoredCombatDuration(
            (actor, expected.id, expected.origin, "clock.1"), actor, "turn_end", 3, None
        )
        with sm._store.transaction(write=True):
            sm._characters.effects.add_effect(
                sid,
                effect,
                expires_tick=60,
                cast_by=actor,
                cast_spell_id="fixture",
                cast_command_id="fixture.clock",
                cast_slot_level=1,
            )
            sm._characters.effects.convert_combat_duration(
                sid, "combat.fixed", expected_expires_tick=60, clock=clock
            )
            with pytest.raises(StateMachineError, match="combat clock"):
                apply_confirmed_effect_end(
                    sm._world,
                    sid,
                    expected=expected,
                    expected_expires_tick=None,
                    reason="confirmed",
                    clears_temp_hp_on_end=False,
                    package=package,
                    command_id="end.clock.none",
                )
            with pytest.raises(StateMachineError, match="combat clock"):
                apply_confirmed_effect_end(
                    sm._world,
                    sid,
                    expected=expected,
                    expected_expires_tick=None,
                    expected_combat_clock=(
                        "combat.fixed",
                        StoredCombatDuration(
                            clock.identity,
                            actor,
                            "turn_end",
                            2,
                            None,
                        ),
                    ),
                    reason="confirmed",
                    clears_temp_hp_on_end=False,
                    package=package,
                    command_id="end.clock.stale",
                )
            apply_confirmed_effect_end(
                sm._world,
                sid,
                expected=expected,
                expected_expires_tick=None,
                expected_combat_clock=("combat.fixed", clock),
                reason="confirmed",
                clears_temp_hp_on_end=False,
                package=package,
                command_id="end.clock.valid",
            )
        assert sm._characters.effects.for_targets(sid, (actor,)) == []


def test_current_schema_unprojected_effect_can_end_by_its_stored_exact_id(
    tmp_path, package_data, context
):
    """A current-schema row without a wire ID still has one durable instance ID."""
    sm, sid, package = setup_save(tmp_path, package_data, context)
    with sm:
        actor = sm.read_session(sid, package, context=context).pc_actor_id
        effect = _effect(actor, "effect.unprojected", status="")
        effect["statuses"] = []
        with sm._store.transaction(write=True):
            key = sm._characters.effects.add_effect(sid, effect)
            expected = EffectState.model_validate_json(json.dumps(effect)).model_copy(
                update={"effect_instance_id": key[-1]}
            )
            _end(sm, sid, package, expected, tick=None)
        assert sm._characters.effects.for_targets(sid, (actor,)) == []


def test_stonecunning_exclusion_rejects_ambiguous_same_metadata(tmp_path, context):
    """The special contact rule cannot silently choose one of two source instances."""
    data, _ = surface_data()
    sm, sid, package, _ = setup_world(tmp_path, context, data)
    with sm:
        actor = sm.read_session(sid, package, context=context).pc_actor_id
        with sm._store.transaction(write=True):
            for number in (1, 2):
                effect = {
                    **_effect(actor, "SAbuNo2AO3XXtkdv", status=""),
                    "effect_instance_id": f"stone.{number}",
                    "origin": "feature:stonecunning",
                    "statuses": [],
                    "changes": [
                        {
                            "key": "system.attributes.senses.tremorsense",
                            "mode": "upgrade",
                            "value": "60",
                            "priority": 0,
                        }
                    ],
                }
                sm._characters.effects.add_effect(sid, effect)
        with pytest.raises(StateMachineError, match="Stonecunning source is ambiguous"):
            sm.get_spatial_view(sid, actor, package, context=context)


def test_confirmed_end_guards_links_and_keeps_concentration_sibling(
    tmp_path, package_data, context
):
    """Lineage pre-values are required and an unrelated member keeps its group."""
    sm, sid, package = setup_save(tmp_path, package_data, context)
    with sm:
        actors = sm.read_noncombat_snapshot(sid, package, context=context).character_states
        caster = sm.read_session(sid, package, context=context).pc_actor_id
        other = next(actor.entity_id for actor in actors if actor.entity_id != caster)
        first = {
            **_effect(caster, "effect.group", status="restrained"),
            "effect_instance_id": "group.1",
        }
        second = {
            **_effect(other, "effect.group", status="restrained"),
            "effect_instance_id": "group.2",
        }
        with sm._store.transaction(write=True):
            sm._characters.effects.create_concentration(
                sid,
                "concentration.1",
                caster,
                "effect.group",
                0,
                (
                    {"effect": first, "conditions": ["restrained"]},
                    {"effect": second, "conditions": ["restrained"]},
                ),
            )
            expected = EffectState.model_validate_json(json.dumps(first))
            with pytest.raises(StateMachineError, match="associations"):
                _end(sm, sid, package, expected, tick=None)
            apply_confirmed_effect_end(
                sm._world,
                sid,
                expected=expected,
                expected_expires_tick=None,
                reason="confirmed",
                clears_temp_hp_on_end=False,
                package=package,
                command_id="end.group.first",
                expected_conditions=("restrained",),
                expected_concentration_id="concentration.1",
                expected_chain_ordinal=0,
            )
            assert sm._characters.effects.concentration_group(sid, caster) is not None
            assert len(sm._characters.effects.for_targets(sid, (other,))) == 1
            apply_confirmed_effect_end(
                sm._world,
                sid,
                expected=EffectState.model_validate_json(json.dumps(second)),
                expected_expires_tick=None,
                reason="confirmed",
                clears_temp_hp_on_end=False,
                package=package,
                command_id="end.group.second",
                expected_conditions=("restrained",),
                expected_concentration_id="concentration.1",
                expected_chain_ordinal=1,
            )
        assert sm._characters.effects.concentration_group(sid, caster) is None


def test_confirmed_end_guards_current_lifecycle_record(tmp_path, package_data, context):
    """A lifecycle row cannot be deleted as though it had no active clock."""
    sm, sid, package = setup_save(tmp_path, package_data, context)
    with sm:
        actor = sm.read_session(sid, package, context=context).pc_actor_id
        effect = {
            **_effect(actor, "effect.lifecycle", status=""),
            "effect_instance_id": "lifecycle.1",
            "statuses": [],
        }
        clock_data = _clock(actor, "effect.lifecycle")
        clock = LifecycleRecord.model_validate_json(
            json.dumps(
                {
                    "identity": [actor, "effect.lifecycle", "test", "lifecycle.1"],
                    "state": clock_data,
                }
            )
        )
        with sm._store.transaction(write=True):
            sm._characters.effects.add_effect(sid, effect, lifecycle=clock_data)
            with pytest.raises(StateMachineError, match="associations"):
                _end(
                    sm,
                    sid,
                    package,
                    EffectState.model_validate_json(json.dumps(effect)),
                    tick=None,
                )
            apply_confirmed_effect_end(
                sm._world,
                sid,
                expected=EffectState.model_validate_json(json.dumps(effect)),
                expected_expires_tick=None,
                reason="confirmed",
                clears_temp_hp_on_end=False,
                package=package,
                command_id="end.lifecycle",
                expected_lifecycle=clock,
            )
        assert sm._characters.effects.for_targets(sid, (actor,)) == []


@pytest.mark.parametrize("unrelated", [0, 64])
def test_confirmed_end_reads_only_exact_instance_as_other_effects_grow(
    tmp_path, package_data, context, unrelated
):
    """Fixed target deletion keeps its SQL effect scope as other sources grow."""
    sm, sid, package = setup_save(tmp_path, package_data, context)
    with sm:
        snapshot = sm.read_noncombat_snapshot(sid, package, context=context)
        actor = sm.read_session(sid, package, context=context).pc_actor_id
        other = next(
            state.entity_id for state in snapshot.character_states if state.entity_id != actor
        )
        effect = {**_effect(actor, "effect.local", status=""), "effect_instance_id": "local.1"}
        effect["statuses"] = []
        with sm._store.transaction(write=True):
            sm._characters.effects.add_effect(sid, effect)
            for index in range(unrelated):
                remote = {
                    **_effect(other, f"effect.remote.{index}", status=""),
                    "effect_instance_id": f"remote.{index}",
                    "statuses": [],
                }
                sm._characters.effects.add_effect(sid, remote)
        sql = []
        sm._conn.set_trace_callback(sql.append)
        try:
            with sm._store.transaction(write=True):
                _end(
                    sm,
                    sid,
                    package,
                    EffectState.model_validate_json(json.dumps(effect)),
                    tick=None,
                )
        finally:
            sm._conn.set_trace_callback(None)
        effect_sql = [statement for statement in sql if "ongoing_effects" in statement]
        # SQLite traces the DELETE once for the statement and again while its
        # installed owner triggers run; all observed entries stay keyed.
        assert len(effect_sql) == 4
        assert all("effect_instance_id" in statement for statement in effect_sql)
        assert len(sm._characters.effects.for_targets(sid, (other,))) == unrelated

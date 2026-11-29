"""RUO-121 component boundary for a selected temporary HP grant."""

import pytest
from dnd5e_engine.evaluation_temp_hp import TempHPGrantRequest, decide_temp_hp_grant
from dnd_support import create, initialize, loader, make_package
from test_ongoing_effect_storage import _effect

from trpg_state_machine import StateMachine, StateMachineError


def test_source_bound_grant_damage_depletion_and_reopen(tmp_path, package_data, context):
    """The selected grant is a durable balance, not a replayed effect contribution."""
    assets = loader()
    package = make_package(package_data, assets)
    path = tmp_path / "temp-hp.sqlite"
    with StateMachine(path, dnd_loader=assets) as sm:
        sid = create(sm, package, context)
        assert initialize(sm, sid, package, context).status == "committed"
        target = sm.read_session(sid, package, context=context).pc_actor_id
        with sm._store.transaction(write=True):
            key = sm._characters.effects.add_effect(
                sid, {**_effect(target, "grant"), "statuses": []}
            )
            decision = decide_temp_hp_grant(
                TempHPGrantRequest(
                    target_id=target,
                    effect_instance_id=key[-1],
                    amount=9,
                    expected_balance=0,
                    expected_source=None,
                    choice=None,
                )
            )
            with pytest.raises(StateMachineError, match="Temporary HP grant differs"):
                sm._characters.adopt_temp_hp_grant(
                    sid, decision.model_copy(update={"source": "unrelated.effect"})
                )
            sm._characters.adopt_temp_hp_grant(sid, decision)
        assert (
            sm._characters.life(sid, target)["temp_hp"],
            sm._characters.life(sid, target)["temp_hp_source"],
        ) == (9, key[-1])
        with sm._store.transaction(write=True):
            sm._characters.update_life_state(sid, target, "temp_hp", 4)
        assert sm._characters.life(sid, target)["temp_hp_source"] == key[-1]
        with pytest.raises(RuntimeError, match="rollback"), sm._store.transaction(write=True):
            sm._characters.update_life_state(sid, target, "temp_hp", 0)
            raise RuntimeError("rollback")
        assert (
            sm._characters.life(sid, target)["temp_hp"],
            sm._characters.life(sid, target)["temp_hp_source"],
        ) == (4, key[-1])
    with StateMachine(path, dnd_loader=assets) as reopened:
        assert (
            reopened._characters.life(sid, target)["temp_hp"],
            reopened._characters.life(sid, target)["temp_hp_source"],
        ) == (4, key[-1])
        with reopened._store.transaction(write=True):
            reopened._characters.update_life_state(sid, target, "temp_hp", 0)
        assert (
            reopened._characters.life(sid, target)["temp_hp"],
            reopened._characters.life(sid, target)["temp_hp_source"],
        ) == (0, None)

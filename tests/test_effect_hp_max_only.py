"""RUO-121 fixed max-only HP candidate through the existing Character owner."""

import pytest
from dnd5e_engine.evaluation_aid import PairedHPTransition
from test_real_saves import setup_save

from trpg_state_machine import StateMachine, StateMachineError


def test_fixed_max_only_pair_read_rollback_and_cold_reopen(tmp_path, package_data, context):
    """A fixed max-only pair preserves current HP across owner publication."""
    sm, sid, package = setup_save(tmp_path, package_data, context)
    path = tmp_path / "saves.db"
    assets = sm._world.loader
    with sm:
        actor_id = sm.read_session(sid, package, context=context).pc_actor_id
        before = next(
            actor
            for actor in sm.read_noncombat_snapshot(sid, package, context=context).character_states
            if actor.entity_id == actor_id
        )
        fixed = PairedHPTransition(
            expected_current=before.hp_current,
            expected_maximum=before.hp_max,
            current=before.hp_current,
            maximum=before.hp_max + 5,
            old_bonus=0,
            new_bonus=5,
            zero_consequence="none",
        )
        with sm._store.transaction(write=True):
            sm._characters.set_hp_pair(sid, actor_id, fixed)
        effective = next(
            actor
            for actor in sm.read_noncombat_snapshot(sid, package, context=context).character_states
            if actor.entity_id == actor_id
        )
        assert (effective.hp_current, effective.hp_max) == (before.hp_current, before.hp_max + 5)
        with (
            pytest.raises(StateMachineError, match="Effect HP pair changed"),
            sm._store.transaction(write=True),
        ):
            sm._characters.set_hp_pair(sid, actor_id, fixed)
        with pytest.raises(RuntimeError, match="rollback"), sm._store.transaction(write=True):
            sm._characters.set_hp_pair(
                sid,
                actor_id,
                fixed.model_copy(
                    update={
                        "expected_maximum": effective.hp_max,
                        "maximum": effective.hp_max + 5,
                    }
                ),
            )
            raise RuntimeError("rollback")
        assert (
            next(
                actor
                for actor in sm.read_noncombat_snapshot(
                    sid, package, context=context
                ).character_states
                if actor.entity_id == actor_id
            )
            == effective
        )
        saved = sm.save_session(sid, package, context=context)
    with StateMachine(path, dnd_loader=assets) as reopened:
        assert reopened.resume_session(sid, package, context=context) == saved
        recovered = next(
            actor
            for actor in reopened.read_noncombat_snapshot(
                sid, package, context=context
            ).character_states
            if actor.entity_id == actor_id
        )
        assert (recovered.hp_current, recovered.hp_max) == (before.hp_current, before.hp_max + 5)

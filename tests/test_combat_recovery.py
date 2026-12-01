"""Exercise original-database recovery without sharing a Python process."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path

import pytest
import yaml
from conftest import FIXTURE
from dnd5e_engine.evaluation_contracts import CombatIntentPayload
from dnd_support import create, initialize
from item_support import NPC, item_data
from test_combat_withdrawal import command, start_encounter, walk, withdrawal_package
from test_dnd_runtime import setup
from test_npc_combat_policy import _adopt_goal, _ready_enemy
from test_timed_spell_cast import timed_spell_world as timed_spell_world

from trpg_state_machine import (
    ChoiceRespondOperationPayload,
    CombatOpportunity,
    StateMachine,
    StateMachineError,
    TrustedContext,
    TypedCommand,
)


def _shield_policy_world(root, context, filename):
    """Provide the same fixed Package and bound Ogre/Wizard corpus to each process."""

    def configure(data):
        """Use the currently supported time binding for configured NPC policies."""
        data.pop("time_binding")
        actor = data["actors"][0]
        actor["initial_cell"] = "2,0"
        actor["npc_state"] = item_data()["actors"][0]["npc_state"]
        for foundation in data["rule_bindings"].values():
            snapshot = foundation["snapshot"]
            pc = snapshot["character_states"][0]
            pc.update(hp_current=60, hp_max=60)
            if "combat_state" in snapshot:
                combat = snapshot["combat_state"]
                combat["actor_zone"][NPC] = "2,0"
                combat["opportunity_attack_weapons"].clear()
        data["pc_templates"][0]["character"]["hp"] = {"current": 60, "max": 60}

    return timed_spell_world.__wrapped__(root, context)(
        walking=True,
        attack_after_walk=True,
        additional_spells=("shield",),
        seed=3,
        database=filename,
        configure=configure,
    )


def _response(sid, snapshot, attack, key):
    """Build a normal defender response to the named Shield attack."""
    return TypedCommand(
        sid,
        key,
        snapshot.pc_actor_id,
        "choice.respond",
        ChoiceRespondOperationPayload(attack.command_id, "accept"),
        attack.world_version,
    )


def _policy_request(combat):
    """Fix the actual NPC Turn even if a policy stage subsequently advances it."""
    return {
        "attack_id": "greatclub",
        "expected_combat_id": combat.combat_id,
        "expected_turn_serial": combat.turn_serial,
    }


def _restart_shield(root, sid, request, attack_key, accepted):
    """Validate the old action and continue the same NPC Turn as an independent host."""
    caller = TrustedContext("authenticated:alice", "player.alice", (NPC, "npc.attendant"))
    scratch, _, package, context = _shield_policy_world(root, caller, "fixture.sqlite")
    with scratch:
        assets = scratch._rules.loader
    with StateMachine(root / "shield-policy.sqlite", dnd_loader=assets) as sm:
        before = sm.read_combat_snapshot(sid, package, context=context)
        rng = sm.read_rng_context(sid, package, context=context)
        session = sm.save_session(sid, package, context=context)
        assert sm.resume_session(sid, package, context=context) == session
        assert sm.read_combat_snapshot(sid, package, context=context) == before
        assert sm.read_rng_context(sid, package, context=context) == rng
        old = sm.get_command_receipt(sid, attack_key, package, context=context)
        if accepted:
            assert old.status == "committed" and old.event_seqs
            rolls = sm.get_command_rolls(sid, attack_key, package, context=context)
            assert rolls["rolls"]
        else:
            assert old.status == "rejected" and old.error_code == "choice_closed"
            assert old.pending_choice is None and old.historical_choice is not None
            with pytest.raises(StateMachineError, match="Actor control grant"):
                sm.get_command_receipt(
                    sid, attack_key, package, context=replace(context, controlled_npc_ids=())
                )
            stale = sm.submit_command(
                _response(sid, session, old, "stale.shield.response"), package, context=context
            )
            assert stale.status == "rejected" and stale.error_code == "choice_closed"
            old_command = TypedCommand(
                sid,
                attack_key,
                NPC,
                "combat.intent",
                CombatIntentPayload(
                    intent_type="attack",
                    source_id=NPC,
                    target_id=session.pc_actor_id,
                    stat_block_action_id="greatclub",
                ),
                old.world_version,
            )
            assert sm.submit_command(old_command, package, context=context) == old
            assert sm.get_command_rolls(sid, attack_key, package, context=context)["rolls"] == []
        result = sm.run_enemy_turn(sid, NPC, package, context=context, **request)
        assert result.status == ("completed" if accepted else "waiting")
        assert result.receipts[0].status == "committed"
        assert result.receipts[0].command_id.endswith(":move")
        if not accepted:
            retry = result.receipts[1]
            assert retry.command_id == attack_key + "-1"
            assert retry.pending_choice is not None and retry.historical_choice is None
            assert sm.read_combat_snapshot(sid, package, context=context) == before
            assert sm.read_rng_context(sid, package, context=context) == rng
        else:
            assert result.receipts[1] == old
            assert sm.read_rng_context(sid, package, context=context) == rng
        print(json.dumps([asdict(receipt) for receipt in result.receipts]))


@pytest.mark.parametrize("accepted", [False, True], ids=["abandon-unanswered", "retain-adopted"])
def test_shield_recovery_preserves_npc_move_and_retries_only_unadopted_attack(
    tmp_path, context, accepted
):
    """Restart between committed movement and pending or fully resolved Shield."""
    machine, sid, package, context = _shield_policy_world(tmp_path, context, "shield-policy.sqlite")
    with machine as sm:
        assert initialize(sm, sid, package, context).status == "committed"
        _adopt_goal(sm, sid, package, context, "engage")
        combat = sm.read_combat_snapshot(sid, package, context=context).combat_state
        request = _policy_request(combat)
        result = sm.run_enemy_turn(sid, NPC, package, context=context, **request)
        assert result.status == "waiting", result
        move, attack = result.receipts
        assert move.status == "committed" and attack.pending_choice is not None
        if accepted:
            session = sm.read_session(sid, package, context=context)
            response = _response(sid, session, attack, "adopted.shield.response")
            assert sm.submit_command(response, package, context=context).status == "committed"
    child = subprocess.run(
        [
            sys.executable,
            str(Path(__file__)),
            str(tmp_path),
            sid,
            json.dumps(request),
            attack.command_id,
            str(int(accepted)),
        ],
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=60,
    )
    assert child.returncode == 0, child.stderr
    continued = json.loads(child.stdout)
    assert continued[0]["event_seqs"] == list(move.event_seqs)


def test_active_named_checkpoints_and_untrusted_takeover_still_refuse(
    tmp_path, package_data, context
):
    """Original save admits active combat while copies and unauthorized writers cannot adopt."""
    sm, sid, package, loader = setup(tmp_path, package_data, context)
    active = tmp_path / "dnd.db"
    copy = tmp_path / "active-copy.sqlite"
    target = tmp_path / "new-attempt.sqlite"
    with sm:
        saved = sm.save_session(sid, package, context=context)
        with pytest.raises(StateMachineError) as caught:
            sm.create_checkpoint(sid, package, target, context=context)
        assert caught.value.code == "combat_unrestorable" and not target.exists()
        with closing(sqlite3.connect(active)) as source, closing(sqlite3.connect(copy)) as dest:
            source.backup(dest)
        with pytest.raises(StateMachineError) as caught:
            sm.load_checkpoint(copy, target, sid, package, context=context)
        assert caught.value.code == "combat_unrestorable" and not target.exists()
    with StateMachine(active, dnd_loader=loader) as reopened:
        for supplied, caller, error in (
            (replace(package, package_digest="0" * 64), context, "package_digest_mismatch"),
            (package, replace(context, principal_id="untrusted"), "unauthorized"),
        ):
            with pytest.raises(StateMachineError) as caught:
                reopened.resume_session(sid, supplied, context=caller)
            assert caught.value.code == error
            assert not reopened._store.combat_writer.held(sid)
        assert reopened.resume_session(sid, package, context=context) == saved


def test_invalid_event_ledger_and_failed_takeover_leave_previous_owner(
    tmp_path, package_data, context, monkeypatch
):
    """A failed integrity check or precommit failure releases the unadopted lease."""
    owner, sid, package, assets = setup(tmp_path, package_data, context)
    database = tmp_path / "dnd.db"
    previous = "987654321:" + "a" * 32
    with owner:
        expected = owner.save_session(sid, package, context=context)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE combats SET process_id=? WHERE session_id=?", (previous, sid))
        event = db.execute(
            "SELECT * FROM event_evidence WHERE session_id=? AND event_seq=1", (sid,)
        ).fetchone()
        db.execute("DELETE FROM event_evidence WHERE session_id=? AND event_seq=1", (sid,))
    with StateMachine(database, dnd_loader=assets) as reopened:
        with pytest.raises(StateMachineError) as caught:
            reopened.resume_session(sid, package, context=context)
        assert caught.value.code == "invalid_event"
        assert not reopened._store.combat_writer.held(sid)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("INSERT INTO event_evidence VALUES (?,?,?)", event)
    with StateMachine(database, dnd_loader=assets) as reopened:

        def fail_commit():
            raise RuntimeError("simulated write interruption")

        with monkeypatch.context() as failure:
            failure.setattr(reopened._store, "_commit", fail_commit)
            with pytest.raises(RuntimeError, match="simulated write interruption"):
                reopened.resume_session(sid, package, context=context)
        assert not reopened._store.combat_writer.held(sid)
        assert reopened._store.combat_writer.encounter(sid)["process_id"] == previous
        assert reopened.resume_session(sid, package, context=context) == expected
        assert reopened._store.combat_writer.encounter(sid)["process_id"] != previous


def test_combat_takeover_reconciles_unknown_commit_outcome(
    tmp_path, package_data, context, monkeypatch
):
    """Retain the OS lease until uncertain SQLite ownership is reconciled."""
    owner, sid, package, assets = setup(tmp_path, package_data, context)
    database = tmp_path / "dnd.db"
    with owner:
        expected = owner.save_session(sid, package, context=context)
        rng = owner.read_rng_context(sid, package, context=context)
    with StateMachine(database, dnd_loader=assets) as reopened:
        commit = reopened._store._commit

        def lose_commit_acknowledgement():
            commit()
            raise RuntimeError("simulated lost COMMIT result")

        with monkeypatch.context() as failure:
            failure.setattr(reopened._store, "_commit", lose_commit_acknowledgement)
            with pytest.raises(StateMachineError) as caught:
                reopened.resume_session(sid, package, context=context)
        assert caught.value.code == "commit_outcome_unknown"
        assert reopened._store.combat_writer.held(sid)
        assert not reopened._store.combat_writer.adopted(sid)
        assert reopened.resume_session(sid, package, context=context) == expected
        assert reopened._store.combat_writer.adopted(sid)
        assert reopened.read_rng_context(sid, package, context=context) == rng


def _restart_npc_pass(root, sid, request):
    """Continue the original NPC Pass after the cursor already reached its successor."""
    context = TrustedContext("authenticated:alice", "player.alice", (NPC, "npc.attendant"))
    fixture = root / "pass-fixture"
    fixture.mkdir()
    scratch, _, package = _ready_enemy(fixture, context, "hold")
    with scratch:
        assets = scratch._rules.loader
    with StateMachine(root / "policy.db", dnd_loader=assets) as sm:
        pending = sm._combat_records.turn_progress(sid)
        assert pending["phase"] == "turn_start" and pending["actor_id"] == NPC
        command_id = pending["command_id"]
        assert sm.get_command_receipt(sid, command_id, package, context=context) is None
        saved = sm.read_combat_snapshot(sid, package, context=context)
        assert saved.combat_state.initiative_ids[saved.combat_state.current_turn_index] != NPC
        original_rng = sm.read_rng_context(sid, package, context=context)
        sm.resume_session(sid, package, context=context)
        result = sm.run_enemy_turn(sid, NPC, package, context=context, **request)
        assert result.status == "completed" and len(result.receipts) == 1
        assert sm.run_enemy_turn(sid, NPC, package, context=context, **request) == result
        assert result.receipts[0].command_id == command_id
        assert sm.read_rng_context(sid, package, context=context) == original_rng
        events = [
            event.payload["engine_event"]["type"]
            for event in sm.read_events(sid, package, context=context)
            if event.source_command_id == command_id and event.event_type == "combat.engine_event"
        ]
        assert events.count("turn_ended") == events.count("turn_started") == 1


def test_enemy_policy_resumes_original_pass_key_in_an_independent_process(
    tmp_path, context, monkeypatch
):
    """Persist the NPC Pass's first successful boundary, then restart before the next start."""
    from trpg_state_machine import combat_turn_flow

    sm, sid, package = _ready_enemy(tmp_path, context, "hold")
    execute = combat_turn_flow._phase

    def fail_before_start(snapshot, actor_id, phase, *args, **kwargs):
        if phase == "turn_start":
            raise RuntimeError("simulated successor interruption")
        return execute(snapshot, actor_id, phase, *args, **kwargs)

    with sm:
        combat = sm.read_combat_snapshot(sid, package, context=context).combat_state
        request = {**_policy_request(combat), "attack_id": "scimitar"}
        with monkeypatch.context() as failure:
            failure.setattr(combat_turn_flow, "_phase", fail_before_start)
            with pytest.raises(RuntimeError, match="simulated successor interruption"):
                sm.run_enemy_turn(sid, NPC, package, context=context, **request)
    child = subprocess.run(
        [sys.executable, str(Path(__file__)), str(tmp_path), sid, json.dumps(request)],
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=60,
    )
    assert child.returncode == 0, child.stderr


def _restart_opportunity(root, sid):
    """Use the independent, already declared opportunity after a fresh writer takes over."""
    package, assets = withdrawal_package(
        yaml.safe_load(FIXTURE.read_text("utf-8")), npc_at_reach=True, reviewed_reactions=True
    )
    context = TrustedContext("authenticated:alice", "player.alice", (NPC, "npc.attendant"))
    with StateMachine(root / "opportunity.sqlite", dnd_loader=assets) as sm:
        snapshot = sm.read_combat_snapshot(sid, package, context=context)
        rng = sm.read_rng_context(sid, package, context=context)
        assert snapshot.combat_state.pending_reactions
        reaction = sm.get_command_receipt(sid, "declare-before-close", package, context=context)
        assert reaction.status == "committed"
        sm.resume_session(sid, package, context=context)
        assert sm.read_combat_snapshot(sid, package, context=context) == snapshot
        assert sm.read_rng_context(sid, package, context=context) == rng
        assert (
            sm.get_command_receipt(sid, reaction.command_id, package, context=context) == reaction
        )
        move = walk(sm, sid, package, context, "move-after-recovery", "3,0", actor=NPC)
        outcome = sm.submit_command(move, package, context=context)
        assert outcome.status == "committed"
        after = sm.read_combat_snapshot(sid, package, context=context)
        assert not after.combat_state.pending_reactions
        assert not next(
            a for a in after.character_states if a.entity_id == reaction.actor_id
        ).reaction_available
        assert sm.get_command_rolls(sid, move.command_id, package, context=context)["rolls"]
        assert sm.read_rng_context(sid, package, context=context).version == rng.version + 1


def test_declared_opportunity_survives_fresh_process_and_adopts_once(
    tmp_path, package_data, context
):
    """Save a legal reaction declaration and exercise it after ordinary restart."""
    package, assets = withdrawal_package(package_data, npc_at_reach=True, reviewed_reactions=True)
    context = replace(context, can_start_combat=True)
    with StateMachine(tmp_path / "opportunity.sqlite", dnd_loader=assets) as sm:
        sid = create(sm, package, context)
        start_encounter(sm, sid, package, context, npc_first=True, distance=20)
        decision = command(
            sm,
            sid,
            package,
            context,
            "declare-before-close",
            "combat.opportunity",
            CombatOpportunity(NPC, True),
        )
        assert sm.submit_command(decision, package, context=context).status == "committed"
        sm.save_session(sid, package, context=context)
    child = subprocess.run(
        [sys.executable, str(Path(__file__)), str(tmp_path), sid, "opportunity"],
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=60,
    )
    assert child.returncode == 0, child.stderr


if __name__ == "__main__":
    path, session_id, raw_request, *action = sys.argv[1:]
    if action:
        key, finished = action
        _restart_shield(Path(path), session_id, json.loads(raw_request), key, finished == "1")
    elif raw_request == "opportunity":
        _restart_opportunity(Path(path), session_id)
    else:
        _restart_npc_pass(Path(path), session_id, json.loads(raw_request))

-- One unfinished combat command and its next durable operation per Session.
CREATE TABLE combat_turn_progress (
    session_id TEXT PRIMARY KEY REFERENCES combats(session_id) ON DELETE CASCADE,
    combat_id TEXT NOT NULL,
    command_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    original_version INTEGER NOT NULL CHECK(original_version >= 0),
    execution_version INTEGER NOT NULL CHECK(execution_version >= original_version),
    start_event_seq INTEGER NOT NULL CHECK(start_event_seq >= 0),
    phase TEXT NOT NULL CHECK(phase IN ('turn_start', 'turn_end', 'round_time', 'closure')),
    opening INTEGER NOT NULL CHECK(opening IN (0, 1)),
    time_target INTEGER CHECK(time_target >= 0),
    reason TEXT CHECK(reason IN ('forced', 'withdrawal')),
    condition_id TEXT,
    withdrawal_json TEXT CHECK(withdrawal_json IS NULL OR json_valid(withdrawal_json)),
    payload_json TEXT CHECK(payload_json IS NULL OR json_valid(payload_json)),
    seen_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(seen_json)),
    CHECK(opening = 0 OR phase = 'turn_start'),
    CHECK((phase IN ('round_time', 'closure')) = (time_target IS NOT NULL)),
    CHECK((reason = 'forced') IS (condition_id IS NOT NULL) OR reason IS NULL)
) STRICT;
PRAGMA user_version = 79;

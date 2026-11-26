-- Identify each independently established effect and store its active countdown.
ALTER TABLE ongoing_effects RENAME TO previous_ongoing_effects;
CREATE TABLE ongoing_effects (
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    effect_instance_id TEXT NOT NULL CHECK(length(effect_instance_id) > 0),
    identity_projected INTEGER NOT NULL CHECK(identity_projected IN (0, 1)),
    target_id TEXT NOT NULL,
    effect_id TEXT NOT NULL CHECK(length(effect_id) > 0),
    origin TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
    payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
    concentration_id TEXT,
    chain_ordinal INTEGER CHECK(chain_ordinal IS NULL OR chain_ordinal >= 0),
    conditions_json TEXT CHECK(conditions_json IS NULL OR json_valid(conditions_json)),
    lifecycle_json TEXT CHECK(lifecycle_json IS NULL OR json_valid(lifecycle_json)),
    expires_tick INTEGER CHECK(expires_tick IS NULL OR (typeof(expires_tick)='integer' AND expires_tick>=0)),
    cast_by TEXT,
    cast_spell_id TEXT,
    cast_command_id TEXT,
    cast_slot_level INTEGER CHECK(cast_slot_level IS NULL OR cast_slot_level BETWEEN 0 AND 9),
    duration_combat_id TEXT,
    duration_anchor_id TEXT,
    duration_phase TEXT,
    duration_rounds INTEGER,
    duration_last_turn_serial INTEGER,
    PRIMARY KEY(session_id, effect_instance_id),
    UNIQUE(session_id, ordinal),
    UNIQUE(session_id, concentration_id, chain_ordinal),
    FOREIGN KEY(session_id, target_id) REFERENCES mechanical_actors(session_id, actor_id),
    FOREIGN KEY(session_id, duration_anchor_id) REFERENCES mechanical_actors(session_id, actor_id),
    FOREIGN KEY(session_id, concentration_id)
        REFERENCES effect_concentrations(session_id, concentration_id),
    CHECK((concentration_id IS NULL) = (chain_ordinal IS NULL)),
    CHECK (
        (cast_by IS NULL AND cast_spell_id IS NULL AND cast_command_id IS NULL)
        OR (cast_by IS NOT NULL AND length(cast_by) > 0
            AND cast_spell_id IS NOT NULL AND length(cast_spell_id) > 0
            AND cast_command_id IS NOT NULL AND length(cast_command_id) > 0
            AND (expires_tick IS NOT NULL OR duration_combat_id IS NOT NULL
                OR json_type(payload_json, '$.duration.until_long_rest') IS 'true'))
    ),
    CHECK (
        json_type(payload_json, '$.duration.until_long_rest') IS NOT 'true'
        OR (cast_by IS NOT NULL AND expires_tick IS NULL AND concentration_id IS NULL
            AND duration_combat_id IS NULL)
    ),
    CHECK (
        (duration_combat_id IS NULL AND duration_anchor_id IS NULL
            AND duration_phase IS NULL AND duration_rounds IS NULL
            AND duration_last_turn_serial IS NULL)
        OR (duration_combat_id IS NOT NULL AND length(duration_combat_id) > 0
            AND duration_anchor_id IS NOT NULL AND length(duration_anchor_id) > 0
            AND duration_phase IS NOT NULL AND duration_phase IN ('turn_start', 'turn_end')
            AND typeof(duration_rounds)='integer' AND duration_rounds > 0
            AND (duration_last_turn_serial IS NULL
                OR (typeof(duration_last_turn_serial)='integer' AND duration_last_turn_serial >= 0))
            AND expires_tick IS NULL AND lifecycle_json IS NULL AND cast_by IS NOT NULL)
    )
);
INSERT INTO ongoing_effects (
    session_id,effect_instance_id,identity_projected,target_id,effect_id,origin,ordinal,
    payload_json,concentration_id,chain_ordinal,
    conditions_json,lifecycle_json,expires_tick,cast_by,cast_spell_id,cast_command_id,cast_slot_level
)
SELECT session_id,lower(hex(randomblob(16))),0,target_id,effect_id,origin,ordinal,
       payload_json,concentration_id,chain_ordinal,
       conditions_json,lifecycle_json,expires_tick,cast_by,cast_spell_id,cast_command_id,cast_slot_level
FROM previous_ongoing_effects;
DROP TABLE previous_ongoing_effects;
CREATE INDEX ongoing_effects_target_identity
    ON ongoing_effects(session_id,target_id,effect_id,origin);
CREATE INDEX ongoing_effects_world_deadline
    ON ongoing_effects(session_id,expires_tick,target_id,ordinal)
    WHERE expires_tick IS NOT NULL;
CREATE INDEX ongoing_effects_combat_duration
    ON ongoing_effects(session_id,duration_combat_id,ordinal)
    WHERE duration_combat_id IS NOT NULL;
PRAGMA user_version = 77;

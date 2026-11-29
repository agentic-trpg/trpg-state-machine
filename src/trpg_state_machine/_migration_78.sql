-- Current-schema source of the selected temporary HP balance.
ALTER TABLE mechanical_life ADD COLUMN temp_hp_source TEXT
    CHECK(temp_hp_source IS NULL OR length(temp_hp_source) > 0);
PRAGMA user_version = 78;

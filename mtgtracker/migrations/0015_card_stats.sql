-- Lifetime card stats (forge-gui-web/docs/CARD-STATS.md). play_games.events keeps a match's log so the
-- totals can be rebuilt: {"seats":[{"index","person"}], "events":[...]}. Seats with no person are left
-- out (their events never become rows). A result with no events stores NULL and changes no totals.
ALTER TABLE play_games ADD COLUMN events TEXT;

CREATE TABLE card_stats (
    person    TEXT NOT NULL,  -- a user id, or "discord:<id>"
    card_name TEXT NOT NULL,
    damage    INTEGER NOT NULL DEFAULT 0,
    life      INTEGER NOT NULL DEFAULT 0,
    kills     INTEGER NOT NULL DEFAULT 0,
    casts     INTEGER NOT NULL DEFAULT 0,
    games     INTEGER NOT NULL DEFAULT 0,
    wins      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (person, card_name)
) STRICT;

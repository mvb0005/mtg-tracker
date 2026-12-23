-- Piles: cards kept in a known order (scanned bulk), so that a later search
-- can list what it needs in the order you meet it going down the pile. A lot
-- is one physical card, so its place is on the lot. Position 1 was scanned
-- first and is at the bottom; cards are only ever added on top.
-- See mtgtracker/services/scans.py.

CREATE TABLE piles (
    id          INTEGER PRIMARY KEY,
    owner_id    INTEGER NOT NULL REFERENCES users(id),
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL
) STRICT;

ALTER TABLE lots ADD COLUMN pile_id INTEGER REFERENCES piles(id);
ALTER TABLE lots ADD COLUMN pile_position INTEGER
    CHECK ((pile_id IS NULL) = (pile_position IS NULL));

CREATE UNIQUE INDEX lots_by_pile ON lots(pile_id, pile_position) WHERE pile_id IS NOT NULL;

-- A card that goes into a deck, or out of the collection, has left its pile,
-- whichever of the many paths put it there.
CREATE TRIGGER pile_left_for_a_new_deck AFTER INSERT ON deck_cards WHEN NEW.equipped = 1
BEGIN
    UPDATE lots SET pile_id = NULL, pile_position = NULL WHERE id = NEW.lot_id AND pile_id IS NOT NULL;
END;
CREATE TRIGGER pile_left_for_a_deck AFTER UPDATE OF equipped ON deck_cards WHEN NEW.equipped = 1
BEGIN
    UPDATE lots SET pile_id = NULL, pile_position = NULL WHERE id = NEW.lot_id AND pile_id IS NOT NULL;
END;
CREATE TRIGGER pile_left_for_good AFTER INSERT ON dispositions
BEGIN
    UPDATE lots SET pile_id = NULL, pile_position = NULL WHERE id = NEW.lot_id AND pile_id IS NOT NULL;
END;

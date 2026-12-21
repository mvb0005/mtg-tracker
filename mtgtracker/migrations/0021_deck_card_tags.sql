-- Card tags, per deck: the owner's (or their agent's) own labels for what a
-- card does in this deck ("ramp", "card advantage"). A tag belongs to the
-- card's name on this deck's list, not to a lot or a want, so it survives
-- buying the card, a swap of copies and assembly. card_key is the normalized
-- front-face name (decktags.card_key). Tags are annotations: they are not
-- part of a version snapshot. Additive only.
CREATE TABLE deck_card_tags (
    id        INTEGER PRIMARY KEY,
    deck_id   INTEGER NOT NULL REFERENCES decks(id),
    card_key  TEXT NOT NULL,
    tag       TEXT NOT NULL,
    UNIQUE (deck_id, card_key, tag)
) STRICT;

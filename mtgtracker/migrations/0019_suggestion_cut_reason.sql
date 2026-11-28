-- Deck suggestions: why the card a suggestion replaces is the one to cut (the
-- suggester's own words, beside the reason for the new card). Additive only.
ALTER TABLE deck_suggestions ADD COLUMN cut_reason TEXT;

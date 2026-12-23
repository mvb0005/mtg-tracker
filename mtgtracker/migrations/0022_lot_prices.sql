-- A market price per lot, as its owner recorded it: what the card sold for
-- (price_cents), on which day (price_as_of, YYYY-MM-DD) and where they looked
-- (price_source, "Card Kingdom" by default). The site never fetches a price.
-- It is on the lot rather than on a printing because most lots have no
-- printing chosen (scryfall_id NULL), and because only a lot's owner may
-- write it. All three are set together or not at all. Additive only:
-- nullable columns, no backfill, no table rebuild.
ALTER TABLE lots ADD COLUMN price_cents INTEGER CHECK (price_cents IS NULL OR price_cents >= 0);
ALTER TABLE lots ADD COLUMN price_as_of TEXT;
ALTER TABLE lots ADD COLUMN price_source TEXT
    CHECK ((price_cents IS NULL) = (price_as_of IS NULL) AND (price_cents IS NULL) = (price_source IS NULL));

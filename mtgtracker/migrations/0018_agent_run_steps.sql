-- Ask Claude: keep each run's step log ("Searching Scryfall: ...") after it
-- ends, as a JSON array of strings, for the usage details on the page.
-- Additive only.
ALTER TABLE agent_runs ADD COLUMN steps TEXT;

-- Deck agent runs: someone asks Claude for changes to their deck, and the
-- run posts deck suggestions (never changes). One row per request, with the
-- A/B arm it ran on and what it cost. Additive only.
CREATE TABLE agent_runs (
    id INTEGER PRIMARY KEY,
    deck_id INTEGER NOT NULL REFERENCES decks(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    request TEXT NOT NULL,
    arm TEXT NOT NULL,            -- "model:effort", the A/B arm
    model TEXT NOT NULL,
    effort TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed')),
    summary TEXT,                 -- Claude's closing message
    error TEXT,
    turns INTEGER NOT NULL DEFAULT 0,
    tool_calls INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cost_microusd INTEGER NOT NULL DEFAULT 0,  -- millionths of a dollar, from the token counts
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX agent_runs_deck ON agent_runs (deck_id, id);
CREATE INDEX agent_runs_created ON agent_runs (created_at);

-- Which run posted a suggestion (NULL for people and scripts): its votes and
-- accepts are the A/B score. No foreign key, like change_id.
ALTER TABLE deck_suggestions ADD COLUMN agent_run_id INTEGER;

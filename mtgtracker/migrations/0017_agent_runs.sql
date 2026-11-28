-- Ask Claude: someone asks for changes to their deck, and every A/B arm
-- (a model at an effort) works on the same request in parallel. Each run
-- posts deck suggestions (never changes); a card two arms both propose is
-- one suggestion with two proposals, so the owner's one vote scores both.
-- Additive only.
CREATE TABLE agent_requests (
    id INTEGER PRIMARY KEY,
    deck_id INTEGER NOT NULL REFERENCES decks(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    request TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX agent_requests_deck ON agent_requests (deck_id, id);
CREATE INDEX agent_requests_user ON agent_requests (user_id, created_at);

CREATE TABLE agent_runs (
    id INTEGER PRIMARY KEY,
    request_id INTEGER NOT NULL REFERENCES agent_requests(id),
    arm TEXT NOT NULL,            -- "model:effort"
    model TEXT NOT NULL,
    effort TEXT NOT NULL,
    fallback_for INTEGER REFERENCES agent_runs(id),  -- the failed run this one retries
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
CREATE INDEX agent_runs_request ON agent_runs (request_id);
CREATE INDEX agent_runs_created ON agent_runs (created_at);

-- Every card each run proposed, with its own reason: the suggestion it
-- created, or the existing one it matched (another arm's, or an earlier one).
CREATE TABLE agent_proposals (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES agent_runs(id),
    suggestion_id INTEGER NOT NULL,  -- no foreign key, like change_id
    reason TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (run_id, suggestion_id)
);
CREATE INDEX agent_proposals_suggestion ON agent_proposals (suggestion_id);

-- The run that created a suggestion (NULL for people and scripts), so the
-- page can say it came from Claude. No foreign key, like change_id.
ALTER TABLE deck_suggestions ADD COLUMN agent_run_id INTEGER;

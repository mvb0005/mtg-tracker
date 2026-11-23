-- Agents: a system user that acts for one person only (a friend's own
-- agent), and service credentials the app minted through Cloudflare's API.
-- Additive only (rolling updates run the old code on this schema briefly).
--
-- users.agent_of: NULL for a person and for a full system user (Claude, who
-- may act for anyone); a person's id for that person's agent.
ALTER TABLE users ADD COLUMN agent_of INTEGER REFERENCES users(id);

-- The Cloudflare service token's own id when the app created it (so revoking
-- can delete it there too); NULL for a Client ID registered by hand.
ALTER TABLE service_credentials ADD COLUMN cf_token_id TEXT;

-- Defense in depth beside users.py: only a system user can be an agent, and
-- only of a person.
CREATE TRIGGER users_agent_of_insert BEFORE INSERT ON users
WHEN NEW.agent_of IS NOT NULL AND (
    NEW.kind != 'system'
    OR (SELECT kind FROM users WHERE id = NEW.agent_of) IS NOT 'person'
)
BEGIN SELECT RAISE(ABORT, 'only a system user can be an agent, and only of a person'); END;

CREATE TRIGGER users_agent_of_update BEFORE UPDATE ON users
WHEN NEW.agent_of IS NOT NULL AND (
    NEW.kind != 'system'
    OR (SELECT kind FROM users WHERE id = NEW.agent_of) IS NOT 'person'
)
BEGIN SELECT RAISE(ABORT, 'only a system user can be an agent, and only of a person'); END;

CREATE INDEX users_by_agent_of ON users(agent_of) WHERE agent_of IS NOT NULL;

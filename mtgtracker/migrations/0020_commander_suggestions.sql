-- A suggestion can name a new commander. Accepting it queues the change as
-- usual (flagged here too), and applying that change makes the added card the
-- deck's commander. Additive only.
ALTER TABLE deck_suggestions ADD COLUMN as_commander INTEGER NOT NULL DEFAULT 0 CHECK (as_commander IN (0, 1));
ALTER TABLE deck_changes ADD COLUMN as_commander INTEGER NOT NULL DEFAULT 0 CHECK (as_commander IN (0, 1));

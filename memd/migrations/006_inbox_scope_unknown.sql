-- A session whose project the hook couldn't determine (git didn't answer) is queued with
-- scope_unknown, so daydream asks which scope its facts belong to instead of saving them as
-- global. Unreadable transcripts are now always parked (never dropped as "missing"), so the
-- note in 005 about retrying applies to every unreadable session.
ALTER TABLE inbox ADD COLUMN scope_unknown boolean NOT NULL DEFAULT false;

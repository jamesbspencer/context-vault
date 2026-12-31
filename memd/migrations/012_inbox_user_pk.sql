-- Include user_id (coalescing NULL for bootstrap admin to the nil UUID) in
-- inbox uniqueness so two users sharing a session_id cannot collide or leak
-- session_id ownership.
ALTER TABLE inbox DROP CONSTRAINT inbox_pkey;
CREATE UNIQUE INDEX inbox_user_session
    ON inbox (session_id, COALESCE(user_id, '00000000-0000-0000-0000-000000000000'::uuid));

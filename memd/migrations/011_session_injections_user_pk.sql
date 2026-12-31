-- Include user_id (coalescing NULL for bootstrap admin to the nil UUID) in
-- session_injections uniqueness so two users sharing a session_id cannot drop
-- each other's injection-deduplication rows.
ALTER TABLE session_injections DROP CONSTRAINT session_injections_pkey;
CREATE UNIQUE INDEX session_injections_user_session_item
    ON session_injections (session_id, item_id, COALESCE(user_id, '00000000-0000-0000-0000-000000000000'::uuid));

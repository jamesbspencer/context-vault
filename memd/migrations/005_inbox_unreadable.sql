-- Transcripts memd can't read (path mapping misconfigured, mount missing, file gone) used to be
-- marked reviewed and silently dropped. Park them instead, with the reason, so a configuration
-- fix plus memd_review_inbox(retry_unreadable=true) brings them back.
ALTER TABLE inbox
    ADD COLUMN unreadable_at timestamptz,
    ADD COLUMN last_error    text;

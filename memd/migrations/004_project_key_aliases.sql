-- A project key can have several repo_ids: the hook sends both the origin-URL hash and the
-- path hash, so adding or changing a remote, or moving the checkout, still finds the key
-- through whichever id is unchanged (and registers the new one alongside it).
ALTER TABLE project_keys DROP CONSTRAINT project_keys_pkey;
ALTER TABLE project_keys DROP CONSTRAINT project_keys_repo_id_key;
ALTER TABLE project_keys ADD PRIMARY KEY (repo_id);
CREATE INDEX project_keys_key ON project_keys (key);

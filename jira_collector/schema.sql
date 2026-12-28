CREATE SCHEMA IF NOT EXISTS jira_ingest;

CREATE TABLE IF NOT EXISTS jira_ingest.issues (
    cloud_id uuid NOT NULL,
    profile text NOT NULL DEFAULT 'default',
    issue_id text NOT NULL,
    issue_key text NOT NULL,
    project_key text NOT NULL,
    issue_type text NOT NULL,
    updated_at timestamptz NOT NULL,
    payload jsonb NOT NULL,
    staged_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (cloud_id, profile, issue_id)
);

CREATE TABLE IF NOT EXISTS jira_ingest.attachment_content (
    cloud_id uuid NOT NULL,
    profile text NOT NULL DEFAULT 'default',
    issue_id text NOT NULL,
    attachment_id text NOT NULL,
    content bytea NOT NULL,
    PRIMARY KEY (cloud_id, profile, issue_id, attachment_id)
);

CREATE TABLE IF NOT EXISTS jira_ingest.checkpoints (
    cloud_id uuid NOT NULL,
    profile text NOT NULL DEFAULT 'default',
    scope_id text NOT NULL,
    through_at timestamptz NOT NULL,
    PRIMARY KEY (cloud_id, profile)
);

-- Preserve data and watermarks collected by versions with only one scope per site.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'jira_ingest' AND table_name = 'issues' AND column_name = 'profile'
    ) THEN
        ALTER TABLE jira_ingest.issues ADD COLUMN profile text NOT NULL DEFAULT 'default';
        ALTER TABLE jira_ingest.issues DROP CONSTRAINT issues_pkey,
            ADD PRIMARY KEY (cloud_id, profile, issue_id);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'jira_ingest' AND table_name = 'attachment_content' AND column_name = 'profile'
    ) THEN
        ALTER TABLE jira_ingest.attachment_content ADD COLUMN profile text NOT NULL DEFAULT 'default';
        ALTER TABLE jira_ingest.attachment_content DROP CONSTRAINT attachment_content_pkey,
            ADD PRIMARY KEY (cloud_id, profile, issue_id, attachment_id);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'jira_ingest' AND table_name = 'checkpoints' AND column_name = 'profile'
    ) THEN
        ALTER TABLE jira_ingest.checkpoints ADD COLUMN profile text NOT NULL DEFAULT 'default';
        ALTER TABLE jira_ingest.checkpoints DROP CONSTRAINT checkpoints_pkey,
            ADD PRIMARY KEY (cloud_id, profile);
    END IF;
END;
$$;

CREATE INDEX IF NOT EXISTS jira_ingest_issues_profile_updated_idx
    ON jira_ingest.issues (cloud_id, profile, updated_at);

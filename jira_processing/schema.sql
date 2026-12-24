CREATE SCHEMA IF NOT EXISTS jira_extract;

CREATE TABLE IF NOT EXISTS jira_extract.runs (
    cloud_id uuid NOT NULL,
    profile text NOT NULL,
    issue_id text NOT NULL,
    source_staged_at timestamptz NOT NULL,
    processor_version text NOT NULL,
    processed_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    state text NOT NULL CHECK (state IN ('ready', 'partial', 'empty')),
    attachment_outcomes jsonb NOT NULL,
    PRIMARY KEY (cloud_id, profile, issue_id),
    CONSTRAINT runs_ingest_issue_fk FOREIGN KEY (cloud_id, profile, issue_id)
        REFERENCES jira_ingest.issues (cloud_id, profile, issue_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS jira_extract.passages (
    cloud_id uuid NOT NULL,
    profile text NOT NULL,
    issue_id text NOT NULL,
    ordinal integer NOT NULL,
    source_kind text NOT NULL,
    source_id text NOT NULL,
    locator text NOT NULL,
    body text NOT NULL,
    text_hash text NOT NULL,
    PRIMARY KEY (cloud_id, profile, issue_id, ordinal),
    FOREIGN KEY (cloud_id, profile, issue_id)
        REFERENCES jira_extract.runs (cloud_id, profile, issue_id) ON DELETE CASCADE
);

CREATE OR REPLACE VIEW jira_extract.current_passages AS
SELECT passage.*, issue.issue_key, issue.project_key, issue.issue_type
FROM jira_extract.passages AS passage
JOIN jira_extract.runs AS run USING (cloud_id, profile, issue_id)
JOIN jira_ingest.issues AS issue USING (cloud_id, profile, issue_id)
WHERE run.source_staged_at = issue.staged_at;

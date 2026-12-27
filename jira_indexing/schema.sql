CREATE SCHEMA IF NOT EXISTS jira_index;

CREATE TABLE IF NOT EXISTS jira_index.collections (
    profile text PRIMARY KEY,
    model_fingerprint text NOT NULL,
    dimensions integer NOT NULL CHECK (dimensions > 0),
    activated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS jira_index.embeddings (
    cloud_id uuid NOT NULL,
    profile text NOT NULL,
    issue_id text NOT NULL,
    ordinal integer NOT NULL,
    text_hash text NOT NULL,
    model_fingerprint text NOT NULL,
    dimensions integer NOT NULL CHECK (dimensions > 0),
    embedding vector NOT NULL CHECK (vector_dims(embedding) = dimensions),
    search_text tsvector NOT NULL,
    indexed_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (cloud_id, profile, issue_id, ordinal),
    CONSTRAINT embeddings_ingest_issue_fk FOREIGN KEY (cloud_id, profile, issue_id)
        REFERENCES jira_ingest.issues (cloud_id, profile, issue_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS jira_index_profile_hash_idx
    ON jira_index.embeddings (profile, model_fingerprint, text_hash);
CREATE INDEX IF NOT EXISTS jira_index_search_text_idx
    ON jira_index.embeddings USING gin (search_text);

CREATE OR REPLACE VIEW jira_index.current_passages AS
SELECT p.cloud_id, p.profile, p.issue_id, p.ordinal, p.issue_key, p.project_key, p.issue_type,
       p.source_kind, p.source_id, p.locator, p.body, p.text_hash,
       e.embedding, e.search_text, e.model_fingerprint, e.dimensions, e.indexed_at,
       issue.payload ->> 'url' AS issue_url
FROM jira_index.embeddings AS e
JOIN jira_index.collections AS c
    ON c.profile = e.profile AND c.model_fingerprint = e.model_fingerprint AND c.dimensions = e.dimensions
JOIN jira_extract.current_passages AS p
    ON p.cloud_id = e.cloud_id AND p.profile = e.profile AND p.issue_id = e.issue_id
        AND p.ordinal = e.ordinal AND p.text_hash = e.text_hash
JOIN jira_ingest.issues AS issue
    ON issue.cloud_id = p.cloud_id AND issue.profile = p.profile AND issue.issue_id = p.issue_id;

-- One row per collected issue. Grant reporting access to this view instead of the raw Jira tables.
CREATE OR REPLACE VIEW jira_index.reporting_issues AS
SELECT cloud_id, profile, issue_id, project_key, issue_type, updated_at,
       NULLIF(btrim(payload #>> '{fields,status,name}'), '') AS status,
       NULLIF(btrim(payload #>> '{fields,priority,name}'), '') AS priority,
       CASE WHEN (payload #>> '{fields,created}') ~
            '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|[+-][0-9]{2}:?[0-9]{2})$'
            THEN payload #>> '{fields,created}' END AS created_value
FROM jira_ingest.issues;

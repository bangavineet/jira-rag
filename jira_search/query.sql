WITH
terms AS (
    SELECT websearch_to_tsquery('simple', %(keywords)s) AS value
),
application_issues AS MATERIALIZED (
    SELECT i.cloud_id, i.issue_id
    FROM (
        SELECT DISTINCT profile, cloud_id, issue_id, project_key, model_fingerprint
        FROM jira_index.current_passages
        WHERE profile = %(profile)s AND model_fingerprint = %(model)s
          AND %(application_rules)s::jsonb IS NOT NULL
    ) AS i
    WHERE EXISTS (
          SELECT 1
          FROM jsonb_to_recordset(%(application_rules)s::jsonb) AS rule(projects text[], fields jsonb)
          WHERE (cardinality(rule.projects) = 0 OR i.project_key = ANY(rule.projects))
            AND NOT EXISTS (
                SELECT 1 FROM jsonb_each(rule.fields) AS condition(field_id, allowed)
                WHERE NOT EXISTS (
                    SELECT 1 FROM jira_index.current_passages f
                    CROSS JOIN LATERAL regexp_split_to_table(f.body, E'\\n') AS lines(value)
                    WHERE f.cloud_id = i.cloud_id AND f.profile = i.profile AND f.issue_id = i.issue_id
                      AND f.model_fingerprint = i.model_fingerprint
                      AND f.source_kind = 'field' AND f.source_id = condition.field_id
                      AND EXISTS (
                          SELECT 1 FROM jsonb_array_elements_text(condition.allowed) AS approved(value)
                          WHERE lower(btrim(lines.value)) = lower(btrim(approved.value))
                      )
                )
            )
      )
),
scoped AS NOT MATERIALIZED (
    SELECT cloud_id, profile, issue_id, ordinal, issue_key, project_key, issue_type,
           source_kind, source_id, locator, body, issue_url, embedding, search_text
    FROM jira_index.current_passages
    WHERE profile = %(profile)s
      AND model_fingerprint = %(model)s
      AND dimensions = %(dimensions)s
      AND (cardinality(%(projects)s::text[]) = 0 OR project_key = ANY(%(projects)s::text[]))
      AND (cardinality(%(issue_types)s::text[]) = 0 OR lower(issue_type) = ANY(%(issue_types)s::text[]))
      AND (cardinality(%(issue_filter)s::text[]) = 0 OR issue_key = ANY(%(issue_filter)s::text[]))
      AND (%(application_rules)s::jsonb IS NULL OR EXISTS (
          SELECT 1 FROM application_issues a
          WHERE a.cloud_id = current_passages.cloud_id AND a.issue_id = current_passages.issue_id
      ))
),
semantic_candidates AS (
    SELECT cloud_id, issue_id, ordinal, embedding <=> %(query_vector)s AS distance
    FROM scoped
    ORDER BY distance, cloud_id, issue_id, ordinal
    LIMIT %(candidate_limit)s
),
semantic_rank AS (
    SELECT cloud_id, issue_id, ordinal, row_number() OVER (ORDER BY distance, cloud_id, issue_id, ordinal) AS rank
    FROM semantic_candidates
),
keyword_candidates AS (
    SELECT cloud_id, issue_id, ordinal, ts_rank_cd(search_text, terms.value, 32) AS relevance
    FROM scoped CROSS JOIN terms
    WHERE numnode(terms.value) > 0 AND search_text @@ terms.value
    ORDER BY relevance DESC, cloud_id, issue_id, ordinal
    LIMIT %(candidate_limit)s
),
keyword_rank AS (
    SELECT cloud_id, issue_id, ordinal, row_number() OVER (ORDER BY relevance DESC, cloud_id, issue_id, ordinal) AS rank
    FROM keyword_candidates
),
exact_candidates AS (
    SELECT cloud_id, issue_id, ordinal FROM (
        SELECT cloud_id, issue_id, ordinal, row_number() OVER (
            PARTITION BY cloud_id, issue_id
            ORDER BY CASE WHEN source_kind = 'field' AND source_id = 'summary' THEN 0 ELSE 1 END, ordinal
        ) AS source_rank
        FROM scoped
        WHERE issue_key = ANY(%(mentioned_keys)s::text[])
    ) AS exact_sources
    ORDER BY source_rank, cloud_id, issue_id, ordinal
    LIMIT %(candidate_limit)s
),
contributions AS (
    SELECT cloud_id, issue_id, ordinal, 1.0 / (60 + rank) AS score,
           true AS semantic, false AS keyword, false AS exact_key
    FROM semantic_rank
    UNION ALL
    SELECT cloud_id, issue_id, ordinal, 1.0 / (60 + rank), false, true, false
    FROM keyword_rank
    UNION ALL
    SELECT cloud_id, issue_id, ordinal, 1.0, false, false, true
    FROM exact_candidates
),
fused AS (
    SELECT cloud_id, issue_id, ordinal, sum(score) AS score,
           bool_or(semantic) AS semantic, bool_or(keyword) AS keyword, bool_or(exact_key) AS exact_key
    FROM contributions
    GROUP BY cloud_id, issue_id, ordinal
),
distinct_sources AS (
    SELECT DISTINCT ON (s.cloud_id, s.issue_id, s.source_kind, s.source_id, s.locator)
           s.cloud_id, s.issue_id, s.ordinal, s.issue_key, s.project_key, s.issue_type, s.issue_url,
           s.source_kind, s.source_id, s.locator, s.body, f.score, f.semantic, f.keyword, f.exact_key
    FROM fused f JOIN scoped s USING (cloud_id, issue_id, ordinal)
    ORDER BY s.cloud_id, s.issue_id, s.source_kind, s.source_id, s.locator, f.score DESC, s.ordinal
),
ranked_sources AS (
    SELECT distinct_sources.*,
           row_number() OVER (PARTITION BY cloud_id, issue_id ORDER BY score DESC, ordinal) AS source_rank
    FROM distinct_sources
),
top_issues AS (
    SELECT cloud_id, issue_id, score AS issue_score
    FROM ranked_sources
    WHERE source_rank = 1
    ORDER BY score DESC, issue_key, cloud_id, issue_id
    LIMIT %(issue_limit)s
)
SELECT s.*, t.issue_score
FROM ranked_sources s JOIN top_issues t USING (cloud_id, issue_id)
WHERE s.source_rank <= %(source_limit)s
ORDER BY t.issue_score DESC, s.issue_key, s.cloud_id, s.issue_id, s.source_rank;

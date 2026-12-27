WITH eligible AS MATERIALIZED (
    SELECT i.*,
           CASE WHEN %(date_basis)s = 'updated' THEN updated_at
                WHEN pg_input_is_valid(created_value, 'timestamp with time zone') THEN created_value::timestamptz
           END AS event_at
    FROM jira_index.reporting_issues i
    WHERE profile = %(profile)s
      AND (cardinality(%(projects)s::text[]) = 0 OR project_key = ANY(%(projects)s::text[]))
      AND (cardinality(%(statuses)s::text[]) = 0 OR lower(status) = ANY(%(statuses)s::text[]))
      AND (cardinality(%(priorities)s::text[]) = 0 OR lower(priority) = ANY(%(priorities)s::text[]))
      AND (cardinality(%(issue_types)s::text[]) = 0 OR lower(issue_type) = ANY(%(issue_types)s::text[]))
),
dated_or_unknown AS MATERIALIZED (
    SELECT * FROM eligible
    WHERE event_at IS NULL OR (
        event_at >= (%(start_date)s::date::timestamp AT TIME ZONE %(time_zone)s)
        AND event_at < ((%(end_date)s::date + 1)::timestamp AT TIME ZONE %(time_zone)s)
    )
),
memberships AS MATERIALIZED (
    SELECT i.cloud_id, i.issue_id, app.name AS application
    FROM dated_or_unknown i
    CROSS JOIN jsonb_each(%(applications)s::jsonb) AS app(name, rules)
    WHERE EXISTS (
        SELECT 1 FROM jsonb_to_recordset(app.rules) AS rule(projects text[], fields jsonb)
        WHERE {application_rule}
    )
),
scoped AS MATERIALIZED (
    SELECT i.*, date_trunc(%(interval)s::text, event_at AT TIME ZONE %(time_zone)s)::date AS period_start
    FROM dated_or_unknown i
    WHERE NOT %(filter_applications)s OR EXISTS (
        SELECT 1 FROM memberships m WHERE m.cloud_id = i.cloud_id AND m.issue_id = i.issue_id
    )
),
dated AS MATERIALIZED (
    SELECT * FROM scoped WHERE event_at IS NOT NULL
),
grouped_issues AS MATERIALIZED (
    SELECT i.period_start, jsonb_build_object('application', m.application, 'project', i.project_key,
           'status', i.status, 'priority', i.priority) - %(omitted_groups)s::text[] AS dimensions
    FROM dated i
    LEFT JOIN memberships m
           ON %(group_application)s AND m.cloud_id = i.cloud_id AND m.issue_id = i.issue_id
    WHERE %(has_groups)s
)
SELECT 'total' AS row_kind, NULL::date AS period_start, NULL::jsonb AS dimensions, count(*) AS count FROM dated
UNION ALL
SELECT 'undated', NULL, NULL, count(*) FROM scoped WHERE event_at IS NULL
UNION ALL
SELECT 'group', NULL, dimensions, count(*) FROM grouped_issues GROUP BY dimensions
UNION ALL
SELECT 'trend', period_start, NULL, count(*) FROM dated WHERE period_start IS NOT NULL GROUP BY period_start
UNION ALL
SELECT 'group_trend', period_start, dimensions, count(*)
FROM grouped_issues WHERE period_start IS NOT NULL GROUP BY period_start, dimensions
ORDER BY row_kind, period_start, dimensions
LIMIT %(row_limit)s;

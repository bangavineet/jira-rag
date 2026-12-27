(cardinality(rule.projects) = 0 OR i.project_key = ANY(rule.projects))
AND NOT EXISTS (
    SELECT 1 FROM jsonb_each(rule.fields) AS condition(field_id, allowed)
    WHERE NOT EXISTS (
        SELECT 1 FROM jira_index.current_passages f
        CROSS JOIN LATERAL regexp_split_to_table(f.body, E'\\n') AS lines(value)
        WHERE f.cloud_id = i.cloud_id AND f.profile = i.profile AND f.issue_id = i.issue_id
          AND f.source_kind = 'field' AND f.source_id = condition.field_id
          AND EXISTS (
              SELECT 1 FROM jsonb_array_elements_text(condition.allowed) AS accepted(value)
              WHERE lower(btrim(lines.value)) = lower(btrim(accepted.value))
          )
    )
)

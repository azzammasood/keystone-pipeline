-- A published incident label has a non-empty evidence span inside the text it was found in,
-- and two different models behind it (ADR-096).
SELECT l.vuln_id
FROM {{ ref('fct_incident_label') }} AS l
INNER JOIN {{ ref('stg_atlas__incident_labels') }} AS s
    ON l.vuln_id = s.vuln_id AND l.prompt_version = s.prompt_version
WHERE
    l.span_start < 0
    OR l.span_end <= l.span_start
    OR l.span_end > s.text_chars
    OR l.model = l.second_model

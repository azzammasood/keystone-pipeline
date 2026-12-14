-- An incident label is consistent (ADR-096): `labelled` exactly when the reason is `agreed`
-- and a class is given; a published label has an evidence span of 15 to 400 characters inside
-- the text it was found in, and two different models behind it.
SELECT s.vuln_id
FROM {{ ref('stg_atlas__incident_labels') }} AS s
WHERE
    (s.outcome = 'labelled') != (s.reason = 'agreed')
    OR (s.outcome = 'labelled') != (s.incident_class IS NOT NULL)
    OR (s.outcome = 'labelled' AND (s.span_start IS NULL OR s.span_end IS NULL))
UNION ALL
SELECT l.vuln_id
FROM {{ ref('fct_incident_label') }} AS l
INNER JOIN {{ ref('stg_atlas__incident_labels') }} AS s
    ON l.vuln_id = s.vuln_id AND l.prompt_version = s.prompt_version
WHERE
    l.span_start < 0
    OR l.span_end - l.span_start < 15
    OR l.span_end - l.span_start > 400
    OR l.span_end > s.text_chars
    OR l.model = l.second_model

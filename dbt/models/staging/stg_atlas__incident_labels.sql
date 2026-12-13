-- The latest decision per OSV advisory and prompt version of the incident labeller (ADR-096).
-- No advisory text: classes, models, span offsets and the text's hash only.
WITH ranked AS (
    SELECT
        *,
        ROW_NUMBER() OVER (
            PARTITION BY vuln_id, prompt_version ORDER BY labelled_at DESC
        ) AS rn
    FROM {{ source('silver', 'atlas_incident_labels') }}
)

SELECT
    vuln_id,
    prompt_version,
    outcome,
    reason,
    incident_class,
    model,
    second_model,
    first_class,
    second_class,
    span_start,
    span_end,
    text_sha256,
    text_chars,
    advisory_modified_at,
    labelled_at,
    source_file,
    source_sha256,
    fetched_at
FROM ranked
WHERE rn = 1

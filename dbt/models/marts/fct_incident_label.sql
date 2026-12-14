-- One row per labelled OSV advisory (F2 Incident Atlas, ADR-096): the latest prompt version's
-- decision, kept only when both models agreed and the evidence span was found by code.
-- No advisory text is stored or published, since it can name people. Advisories OSV has
-- withdrawn are left out (labels of records not in the warehouse, such as gold-set ones, stay).
WITH latest AS (
    SELECT
        *,
        ROW_NUMBER() OVER (PARTITION BY vuln_id ORDER BY labelled_at DESC) AS rn
    FROM {{ ref('stg_atlas__incident_labels') }}
),

withdrawn AS (
    SELECT vuln_id
    FROM {{ ref('stg_osv__vulns') }}
    WHERE withdrawn_at IS NOT NULL
)

SELECT
    vuln_id,
    incident_class,
    incident_class IN (
        'account_takeover', 'maintainer_handover', 'protestware', 'malicious_release'
    ) AS is_repo_level,
    model,
    second_model,
    prompt_version,
    span_start,
    span_end,
    text_sha256,
    advisory_modified_at,
    labelled_at
FROM latest
WHERE
    rn = 1
    AND outcome = 'labelled'
    AND vuln_id NOT IN (SELECT w.vuln_id FROM withdrawn AS w)

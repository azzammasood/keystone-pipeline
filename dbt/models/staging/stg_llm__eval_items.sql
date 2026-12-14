-- One row per eval run, golden item, variant and model (ADR-101).
SELECT
    run_id,
    run_at,
    suite,
    slice AS eval_slice,
    item_id,
    variant,
    expect,
    got,
    status,
    status = 'pass' AS is_pass,
    detail,
    model,
    cached,
    calls,
    tokens,
    input_sha256,
    prompt_version,
    source_sha256 AS golden_sha256
FROM {{ source('silver', 'llm_eval_items') }}

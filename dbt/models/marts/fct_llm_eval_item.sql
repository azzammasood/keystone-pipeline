-- Eval results as a fact (ADR-101): one row per run, golden item, variant and model. Join to
-- fct_llm_call on input_sha256 for the attempts behind an item.
SELECT
    run_id,
    run_at,
    CAST(run_at AS DATE) AS run_date,
    suite,
    eval_slice,
    item_id,
    variant,
    expect,
    got,
    status,
    is_pass,
    detail,
    model,
    cached,
    calls,
    tokens,
    input_sha256,
    prompt_version,
    golden_sha256
FROM {{ ref('stg_llm__eval_items') }}

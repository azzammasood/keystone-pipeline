-- Language-model calls as a fact (ADR-101): what each feature asked of which free model, with
-- what outcome, tokens and latency. Evidence for `ai[]` and the eval items' cost.
SELECT
    call_at,
    call_date,
    feature,
    provider,
    model,
    outcome,
    http_status,
    prompt_tokens,
    completion_tokens,
    total_tokens,
    latency_ms,
    input_sha256,
    ledger,
    source_file,
    source_line
FROM {{ ref('stg_llm__calls') }}

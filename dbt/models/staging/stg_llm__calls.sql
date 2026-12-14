-- One row per language-model HTTP attempt (ADR-101). Tokens and latency only: the ledger
-- never holds a prompt or an answer.
SELECT
    called_at AS call_at,
    CAST(called_at AS DATE) AS call_date,
    feature,
    provider,
    model,
    outcome,
    status AS http_status,
    prompt_tokens,
    completion_tokens,
    prompt_tokens + completion_tokens AS total_tokens,
    latency_ms,
    input_sha256,
    ledger,
    source_file,
    source_line
FROM {{ source('silver', 'llm_calls') }}

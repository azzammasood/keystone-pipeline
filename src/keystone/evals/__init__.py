"""Evals and language-model telemetry as data products (docs/ai-plan.md F7, ADR-101).

Golden sets under `evals/<suite>/`, a runner with a plug-in scorer per suite (result rows
compared, never SQL text), the call ledger and eval results landed as Parquet for the dbt
marts `fct_llm_call` and `fct_llm_eval_item`, a pooled health score with intervals, and a
weekly probe of every chain model on its own.
"""

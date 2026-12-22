# Relay context engine

Relay extends the native compressor in this fork. It requests a short checkpoint for ordinary automatic compression, adds up to 6,000 characters of prior assistant excerpts in lean mode and searches archived turns for the current text question. It uses the existing session store and no separate service.

## Profile configuration

Merge these keys into the owning profile's `config.yaml` and create a new agent instance. Keep the model context length unchanged.

```yaml
context:
  engine: relay
compression:
  prepare_ahead: true
  threshold_tokens: 140000
  relay_recall: true
```

The lower of the native trigger and the configured cap applies. With a 272,000 token window and this cap, native preparation becomes eligible at 123,200. Other host checks can delay or prevent preparation. The trigger relies on measured usage. A large turn can cross both thresholds and the next request may wait for the worker.

Set `compression.relay_recall` to `false` to disable archive lookup while retaining the short checkpoint and excerpts. To disable Relay, restore `context.engine` to `compressor` and restore any previous compression settings, including `threshold_tokens` and `prepare_ahead`. Start a new agent instance. Existing checkpoints remain in session history.

## Retrieval and limits

After a checkpoint, Relay searches up to the latest 4,096 display rows of the bound session, including tool rows in the limit. Only eligible archived user and assistant text is quoted. It skips restricted records, tool calls, summaries, non-text content and bodies over 32,000 characters. It uses word and Chinese bigram overlap, nearby corrections and source order. Repeated matching text keeps its latest occurrence. This is heuristic retrieval. It can miss corrections, split a condition from a value or return redundant evidence. There is no independent fact version store.

Up to 32 JSON records totaling 6,000 characters plus framing are added to the current request copy. The model provider sees these excerpts. They are untrusted historical data. The original user message and tool sequence stay in storage. Budget checks use rough message usage and a conservative byte allowance. Each tool iteration can repeat lookup. A changed user envelope, missing session store or missing checkpoint can suppress recall.

This implementation depends on fork-specific compressor internals, prompt markers and transcript projection. Recheck the short prompt, redaction, archive visibility and preparation after host upgrades. The boundary checker alone does not validate these interfaces.

## Regression checks

```sh
bash scripts/run_tests.sh tests/plugins/test_relay_context.py tests/agent/test_context_engine*.py tests/agent/test_prepared_compaction.py tests/plugins/test_context_engine_user_dir.py
```

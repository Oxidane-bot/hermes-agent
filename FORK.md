# Oxidane Hermes Agent

This fork tracks [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent).
The source release [oxidane-v1.0.2.1](https://github.com/Oxidane-bot/hermes-agent/releases/tag/oxidane-v1.0.2.1)
uses upstream [v1.0.2](https://github.com/NousResearch/hermes-agent/commit/750c82d8c6ea29fe0d431cd71d4baef86692eb64).
The final component of the fork tag identifies the fork revision.

## Get this version

The installation links in the main README refer to upstream builds. To use this fork,
check out the fork tag and follow the [development setup](CONTRIBUTING.md) in that checkout.

```sh
git clone --branch oxidane-v1.0.2.1 --depth 1 https://github.com/Oxidane-bot/hermes-agent.git
cd hermes-agent
git describe --tags --exact-match
```

The GitHub release also includes a source archive and its SHA-256 checksum.
Keep your own settings, credentials, personal skills and session data outside the checkout.

## Runtime changes

- Smart approval skips the same-provider retry after a full timeout. A configured fallback can still respond. Timeout alone never grants permission.
- Background reviews check for missing instructions before updating a skill. The reviewer can skip a routine success or a correction that the current instructions already cover.
- Session search returns compact JSON. Web search accepts [a snippet budget](apps/docs/content/en/user-guide/features/web-search.md#limit-search-snippets). The default of zero keeps full descriptions.
- Gateway terminal progress uses compact previews. Telegram handles replies to clarification prompts and keeps an authored caption separate from generated media text.
- Cron retains the unused part of its fallback chain after resolving a provider during startup. Pinned jobs keep their selected route.
- Tavily supports multiple configured keys. The CLI handles their display and reload consistently.
- The optional Telegram connectivity helper runs separately. Starting the gateway leaves it inactive.

## Verify changes

Use a temporary Hermes home and the test environment described in CONTRIBUTING.md.
The fork uses the repository's standard lint checks and per-file test runner.

```sh
uv run --no-project python scripts/check --base 750c82d8c6ea29fe0d431cd71d4baef86692eb64
bash scripts/run_tests.sh tests/agent/test_background_review.py tests/agent/test_auxiliary_title_timeout_bound.py tests/tools/test_web_tools_config.py tests/gateway/test_telegram_clarify_replies.py
```

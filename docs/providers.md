# Providers

Ctx ships a catalog of LLM providers, each with an API type, a base URL, and an authentication method (API key, OAuth credentials, or no key). This page lists every provider in the catalog, explains how to pick one, and covers auth modes, login flows, local servers, custom providers, and model discovery.

## The catalog

The catalog is loaded from `packages/ctx/src/ctx/ai/provider.yaml` and merged with six OAuth providers registered in Python, so the shipped count is 61 + 6 = **67 providers** (`packages/ctx/src/ctx/ai/provider_catalog.py`). `list_providers()` returns them in `provider.yaml` order with OAuth entries appended, and custom providers join the same list (see [Custom providers](#custom-providers)).

Fifty-eight of the 61 `provider.yaml` entries declare `family: openai_compat` and three declare `family: anthropic`; five OAuth entries use `openai_compat` and one uses `devin`. The shipped catalog therefore has 63 `openai_compat`, 3 `anthropic`, and 1 `devin` providers.

The CLI's `--provider` choices come from `list_providers()` (`packages/code/src/ctx/code/cli.py:83`), so every shipped and custom catalog slug is accepted. An unknown slug is rejected by argparse.

A provider's API type comes from its `api` field when present, otherwise from its `family` field. Three providers speak the Anthropic API: `anthropic`, `aerolink`, and `fastrouter`; `codex` and `junie` use the Responses API. `devin` uses its own API family. `ollama` is local (`is_local`) and needs no key.

| Slug | Name | API type | Auth | Env var |
|---|---|---|---|---|
| `aerolink` | Aerolink | `anthropic` | API key | `ANTHROPIC_API_KEY` |
| `aihubmix` | AIHubMix | `openai-sdk` | API key | `AIHUBMIX_API_KEY` |
| `airouter` | Airouter | `openai-sdk` | API key | `AIROUTER_API_KEY` |
| `anthropic` | Anthropic | `anthropic` | API key | `ANTHROPIC_API_KEY` |
| `apertis` | Apertis AI | `openai-sdk` | API key | `APERTIS_API_KEY` |
| `badtheorylabs` | BadTheoryLabs | `openai-sdk` | API key | `BADTHEORYLABS_API_KEY` |
| `bai` | B.ai | `openai-sdk` | API key | `BAI_API_KEY` |
| `baseten` | Baseten | `openai-sdk` | API key | `BASETEN_API_KEY` |
| `berget` | Berget AI | `openai-sdk` | API key | `BERGET_API_KEY` |
| `blackbox` | Blackbox AI | `openai-sdk` | API key | `BLACKBOX_API_KEY` |
| `chutes` | Chutes AI | `openai-sdk` | API key | `CHUTES_API_KEY` |
| `clarifai` | Clarifai | `openai-sdk` | API key | `CLARIFAI_API_KEY` |
| `cline` | Cline | `openai-sdk` | OAuth | `CLINE_API_KEY` |
| `codex` | OpenAI Codex | `openai-responses` | OAuth | `OPENAI_API_KEY` |
| `conduit` | Conduit | `openai-sdk` | API key | `CONDUIT_API_KEY` |
| `cortecs` | Cortecs | `openai-sdk` | API key | `CORTECS_API_KEY` |
| `crof` | Crof AI | `openai-sdk` | API key | `CROF_API_KEY` |
| `deepai` | DeepAI Code | `openai-sdk` | API key / desktop import | `DEEPAI_API_KEY` |
| `deepinfra` | DeepInfra | `openai-sdk` | API key | `DEEPINFRA_API_KEY` |
| `deepseek` | DeepSeek | `openai-sdk` | API key | `DEEPSEEK_API_KEY` |
| `devin` | Devin | `devin` | OAuth | `WINDSURF_API_KEY` |
| `dialagram` | Dialagram | `openai-sdk` | API key | `DIALAGRAM_API_KEY` |
| `dinference` | Dinference | `openai-sdk` | API key | `DINFERENCE_API_KEY` |
| `experientiallabs` | Experiential Labs | `openai-sdk` | API key | `EXPERIENTIALLABS_API_KEY` |
| `fastrouter` | FastRouter | `anthropic` | API key | `FASTROUTER_API_KEY` |
| `fireworks` | Fireworks AI | `openai-sdk` | API key | `FIREWORKS_API_KEY` |
| `freemodel` | FreeModel | `openai-sdk` | API key | `FREEMODEL_API_KEY` |
| `freepi` | FreePi | `openai-sdk` | External OAuth | `FREEPI_API_KEY` |
| `friendli` | Friendli | `openai-sdk` | API key | `FRIENDLI_API_KEY` |
| `github-copilot` | GitHub Copilot | `openai-sdk` | OAuth | `GITHUB_TOKEN` |
| `groq` | Groq | `openai-sdk` | API key | `GROQ_API_KEY` |
| `hicapai` | HicapAI | `openai-sdk` | API key | `HICAPAI_API_KEY` |
| `huggingface` | Hugging Face | `openai-sdk` | API key | `HF_TOKEN` |
| `jiekou` | Jiekou AI | `openai-sdk` | API key | `JIEKOU_API_KEY` |
| `junie` | Junie (JetBrains) | `openai-responses` | OAuth | `JUNIE_API_KEY` |
| `kilo` | Kilo Gateway | `openai-sdk` | API key | `KILO_API_KEY` |
| `kimchi` | Kimchi | `openai-sdk` | API key | `KIMCHI_API_KEY` |
| `knox` | Knox | `openai-sdk` | API key | `KNOX_API_KEY` |
| `lightningai` | LightningAI | `openai-sdk` | API key | `LIGHTNINGAI_API_KEY` |
| `llmgateway` | LLMGateway | `openai-sdk` | API key | `LLMGATEWAY_API_KEY` |
| `meganova` | MegaNova | `openai-sdk` | API key | `MEGANOVA_API_KEY` |
| `meta` | Meta AI | `openai-sdk` | API key | `META_API_KEY` |
| `minimax` | MiniMax | `openai-sdk` | API key | `MINIMAX_API_KEY` |
| `mistral` | Mistral AI | `openai-sdk` | API key | `MISTRAL_API_KEY` |
| `moark` | Moark | `openai-sdk` | API key | `MOARK_API_KEY` |
| `modelscope` | ModelScope | `openai-sdk` | API key | `MODELSCOPE_API_KEY` |
| `moonshot` | MoonshotAI | `openai-sdk` | API key | `MOONSHOT_API_KEY` |
| `nanogpt` | NanoGPT | `openai-sdk` | API key | `NANOGPT_API_KEY` |
| `nvidia` | NVIDIA NIM | `openai-sdk` | API key | `NVIDIA_API_KEY` |
| `ollama` | Ollama (local) | `openai-sdk` | No key | none |
| `openai` | OpenAI | `openai-sdk` | API key | `OPENAI_API_KEY` |
| `opencode` | OpenCode Zen | `openai-sdk` | API key | `OPENCODE_API_KEY` |
| `opengateway` | Gitlawb Opengateway | `openai-sdk` | API key | `OPENGATEWAY_API_KEY` |
| `openrouter` | OpenRouter | `openai-sdk` | API key | `OPENROUTER_API_KEY` |
| `pollinations` | Pollinations AI | `openai-sdk` | API key | `POLLINATIONS_API_KEY` |
| `respan` | Respan | `openai-sdk` | API key | `RESPAN_API_KEY` |
| `routingrun` | Routing.run | `openai-sdk` | API key | `ROUTINGRUN_API_KEY` |
| `sarvam` | Sarvam AI | `openai-sdk` | API key | `SARVAM_API_KEY` |
| `seraphyn` | Seraphyn | `openai-sdk` | API key | `SERAPHYN_API_KEY` |
| `sherlock` | Sherlock (CloudFerro) | `openai-sdk` | API key | `SHERLOCK_API_KEY` |
| `together` | Together AI | `openai-sdk` | API key | `TOGETHER_API_KEY` |
| `tokenharbor` | TokenHarbor | `openai-sdk` | API key | `TOKENHARBOR_API_KEY` |
| `tokenrouter` | TokenRouter | `openai-sdk` | API key | `TOKENROUTER_API_KEY` |
| `vercelai` | Vercel AI | `openai-sdk` | API key | `VERCELAI_API_KEY` |
| `zenmux` | Zenmux | `openai-sdk` | API key | `ZENMUX_API_KEY` |
| `zhipu` | ZhiPu | `openai-sdk` | API key | `ZAI_API_KEY` |
| `zyloo` | Zyloo | `openai-sdk` | API key | `ZYLOO_API_KEY` |

### `--provider` accepts catalog slugs

For example, `deepai` is a valid provider slug and appears in the catalog:

```bash
ctx --provider deepai --model glm-5.3-flash
```

```text
ctx: error: invalid choice: 'not-a-provider' (choose from the current catalog slugs)
```

Custom providers loaded from `~/.ctx/providers/` or the project-local `.ctx/providers/` directory are included in these choices as well. `/model` can list models across the catalog; use `--provider` to select the provider for a run.

## Picking a provider

### On the command line

```bash
ctx --provider anthropic --model claude-sonnet-4-20250514
ctx --provider ollama --model qwen3-coder --base-url http://localhost:11434/v1
ctx --model gpt-5.5 --provider codex
```

| Flag | Effect |
|---|---|
| `--provider` | Sets the initial provider; choices come from the shipped and custom provider catalog |
| `--model` | Sets the initial model (`packages/code/src/ctx/code/cli.py:81`) |
| `--api-key`, `-k` | Explicit key, wins over every other source (`packages/code/src/ctx/term/app.py:154`) |
| `--base-url`, `-u` | Overrides the provider's base URL (`packages/code/src/ctx/term/app.py:161`) |
| `--openai-compat-auth` | `auto`, `required`, or `none` (`packages/code/src/ctx/code/cli.py:94-98`) |
| `--anthropic-compat-auth` | `auto`, `required`, or `none` (`packages/code/src/ctx/code/cli.py:99-103`) |
| `--insecure-skip-verify` | Turns off TLS certificate verification (`packages/code/src/ctx/code/cli.py:104-108`) |

### In the config file

```yaml
llm:
  default_provider: "anthropic"
  default_model: "claude-sonnet-4-20250514"
  default_base_url: ""
```

`llm.default_provider` and `llm.default_model` are free-form strings, so they are not limited to the `--provider` allowlist (`packages/ctx/src/ctx/core/config.py:137`, `packages/ctx/src/ctx/core/config.py:138`).

### In the TUI

`/provider` opens a picker over the configured providers and writes `ui.model_provider_filter` (`packages/code/src/ctx/term/commands/providers.py`), which narrows the `/model` list to one provider. `/model` picks a model from the catalog and switches providers as a side effect (`packages/code/src/ctx/term/commands/models.py`). When you change either one, the choice is recorded in `last_selected` so the next session starts on it (`packages/ctx/src/ctx/core/config.py:1225`).

### Automatically from the environment

With no flag and no config, `detect_provider_from_env()` picks the provider (`packages/ctx/src/ctx/ai/provider_catalog.py:275`):

1. `CTX_PROVIDER`, if it names a provider in the catalog.
2. The first non-local provider, in catalog order, whose `api_key_env` is set.
3. The first provider with recognized stored OAuth credentials in catalog order (`github-copilot`, `cline`, `codex`, `devin`, then `junie`). FreePi and DeepAI external credential files are not checked here.
4. The first local, key-optional provider (`ollama`).
5. `openai` as the fallback (`DEFAULT_PROVIDER_SLUG`, `packages/ctx/src/ctx/ai/provider_catalog.py:261`).

That last step means a machine with no credentials configured resolves to `openai`, regardless of the `openai-codex` default in the shipped config file.

## How the flags resolve

The runtime resolves the model and provider independently, then reconciles them:

```python
initial_model = model or last_selected.model_id or config.llm.default_model
initial_model_provider = (
    provider
    if provider is not None
    else (
        last_selected.provider
        if last_selected.provider
        else (config.llm.default_provider if model is None else None)
    )
)
```

(`packages/code/src/ctx/term/app.py:144-149`)

Two consequences follow from that code:

- Passing `--model` alone leaves `model_provider` as `None`, so the provider is inferred from the model when the model is looked up.
- Passing `--provider` alone keeps the configured default model, which may not belong to that provider.

The model lookup is the last word. `_model_api_and_base_url()` checks the catalog first, then the dynamic (cache-only) catalog, and only then falls back to `resolve_provider_api_type(provider)` plus the provider's default base URL (`packages/ctx/src/ctx/agent/runtime.py:981-994`). When the provider filter does not match, `find_model()` retries without it and scans every provider for the model id (`packages/ctx/src/ctx/ai/provider_catalog.py:676`). That scan is why `--model gpt-5.5 --provider aerolink` still resolves to the Codex endpoint for `gpt-5.5`, and the runtime logs a warning when it happens (`packages/ctx/src/ctx/agent/runtime.py:1040-1045`).

Base URL resolution runs in the same order, with `--base-url` sitting above all of it (`packages/code/src/ctx/term/app.py:161`, `packages/ctx/src/ctx/agent/runtime.py:981-994`):

```text
--base-url  >  the model's own base_url  >  default_base_url_for_provider(slug)  >  default_base_url_for_api(api_type)
```

The last two default to `https://api.openai.com/v1` when nothing matches (`packages/ctx/src/ctx/agent/runtime.py:70-73`, `packages/ctx/src/ctx/agent/runtime.py:76-84`).

A resumed session records its own provider, model, and base URL, and those beat the flags unless you override them explicitly (`packages/ctx/src/ctx/agent/runtime.py:209-237`).

## Auth modes for compatible endpoints

The OpenAI and Anthropic SDKs do not agree on when a key is optional. Ctx normalizes this with one of three modes, applied separately to the two transports (`packages/ctx/src/ctx/ai/base.py:104`).

| Mode | Behavior |
|---|---|
| `auto` | Use the key if one is present. If the base URL is local, send the placeholder key instead of failing (`packages/ctx/src/ctx/ai/base.py:160-161`) |
| `required` | Demand a key. No env var, no placeholder, and the provider constructor raises (`packages/ctx/src/ctx/ai/base.py:163`) |
| `none` | Never look for a key. Send `ctx-local` as the `Authorization` header (`packages/ctx/src/ctx/ai/base.py:103`, `packages/ctx/src/ctx/ai/base.py:158-159`) |

The resolution order inside `resolve_api_key()` is:

```python
if explicit_api_key:
    return explicit_api_key
for env_var in env_vars:
    value = os.environ.get(env_var)
    if value:
        return value
if auth_mode == "none":
    return LOCAL_API_KEY_PLACEHOLDER
if auth_mode == "auto" and is_local_base_url(base_url):
    return LOCAL_API_KEY_PLACEHOLDER
return None
```

(`packages/ctx/src/ctx/ai/base.py:143-163`)

`is_local_base_url()` treats `localhost`, `127.0.0.1`, `0.0.0.0`, `::1`, any `.local` hostname, and any loopback, private, or link-local IP address as local (`packages/ctx/src/ctx/ai/base.py:107-127`).

Set the mode per endpoint:

```bash
ctx --openai-compat-auth none --provider ollama
ctx --anthropic-compat-auth required --provider anthropic
```

```yaml
llm:
  auth:
    openai_compat: "auto"
    anthropic_compat: "auto"
```

The defaults come from `packages/ctx/src/ctx/core/config.py:128` and `packages/ctx/src/ctx/core/config.py:129`. Precedence is `--openai-compat-auth` over `llm.auth.openai_compat` (`packages/code/src/ctx/term/app.py:167-169`), and `--anthropic-compat-auth` over `llm.auth.anthropic_compat` (`packages/code/src/ctx/term/app.py:170-172`).

The two constructors apply these differently. `AnthropicSDKProvider` only ever looks at `ANTHROPIC_API_KEY`, ignoring the provider's own env var (`packages/ctx/src/ctx/ai/providers/anthropic_sdk.py:45-50`). `OpenAISDKProvider` uses the provider's `api_key_env`, falling back to `OPENAI_API_KEY`, then to a key stored by `/login`, and only then refuses to start (`packages/ctx/src/ctx/ai/providers/openai_sdk.py:46-63`).

## `--insecure-skip-verify`

`--insecure-skip-verify` sets `llm.tls.insecure_skip_verify` on the live config object before the provider is built (`packages/code/src/ctx/code/cli.py:310-311`). The built-in providers do not currently read this flag when constructing their HTTP clients, so TLS verification follows each SDK's default. Request timeouts still come from `llm.request_timeout_seconds`.

```bash
# self-signed certificate on a LAN-hosted gateway
ctx --provider zyloo --base-url https://10.0.0.5:8443/v1 --insecure-skip-verify
```

```yaml
llm:
  tls:
    insecure_skip_verify: true
```

The config key is only consulted when the flag is absent. The flag is a field assignment, not a config write, so it does not persist and a later `/reload` reverts to the file value (`packages/code/src/ctx/code/cli.py:310-311`).

## Sign-in and OAuth

The `/login` sign-in picker lists `github-copilot`, `codex`, `cline`, `devin`, `deepai`, and `junie`. Four use Ctx-managed browser or device-code flows (`github-copilot`, `codex`, `cline`, and `junie`); Devin delegates login to `devin auth login`. DeepAI imports credentials from its desktop app or asks for an API key. FreePi credentials are read from the external FreePi CLI and are not managed by `/login`.

| Provider | Flow | Storage |
|---|---|---|
| `github-copilot` | GitHub device code | `~/.ctx/copilot_auth.json` (`packages/ctx/src/ctx/ai/oauth/copilot.py:46-47`) |
| `codex` | OAuth with a local callback server | `~/.ctx/codex_auth.json`, falling back to the legacy `~/.ctx/openai_auth.json` (`packages/ctx/src/ctx/ai/oauth/codex.py:65-69`) |
| `cline` | WorkOS device code, then a Cline token exchange | `~/.ctx/cline_auth.json` (`packages/ctx/src/ctx/ai/oauth/cline.py:66-67`) |
| `devin` | Runs `devin auth login` | `~/.local/share/devin/credentials.toml` (or `$XDG_DATA_HOME/devin/credentials.toml`) |
| `junie` | JetBrains Account OAuth with a local callback | `~/.ctx/junie_auth.json`; can import `~/.junie/secure_credentials.json` |
| `deepai` | Imports desktop credentials or prompts for an API key | `~/.ctx/deepai_auth.json`; desktop credentials at `~/.deepai-code/userdata/secrets/deepai-account.bin` |
| `freepi` | Managed by the FreePi CLI, not `/login` | `~/.free-pi/agent/credentials.json` |

The Codex flow opens a callback server on `http://localhost:1455/auth/callback` (`packages/ctx/src/ctx/ai/oauth/codex.py:33`) and fails with a specific message if that port is taken or the callback never arrives (`packages/ctx/src/ctx/ai/oauth/codex.py:361`, `packages/ctx/src/ctx/ai/oauth/codex.py:393`). It also reads the native Codex CLI credentials from `~/.codex/auth.json` before starting its own flow (`packages/ctx/src/ctx/ai/oauth/codex.py:62`). Cline does the same from `~/.cline/data/settings/providers.json` (`packages/ctx/src/ctx/ai/oauth/cline.py:71`).

`/logout` clears credentials managed by Ctx. Credentials owned by companion apps or CLIs (including FreePi, Devin, and native Junie or DeepAI sessions) must be removed through those apps. Automatic provider detection checks stored credentials for GitHub Copilot, Cline, Codex, Devin, and Junie; it does not probe the external FreePi or DeepAI desktop credential files (`packages/ctx/src/ctx/ai/provider_catalog.py:390-434`).

## API keys pasted through `/login`

Pick the `API key` row and paste the key. Ctx stores it in the dynamic auth file and looks it up per provider slug, so it works for any provider including custom ones (`packages/ctx/src/ctx/ai/oauth/dynamic.py:189`). The file is written with mode 0600 and lives at the first of these that resolves (`packages/ctx/src/ctx/ai/oauth/dynamic.py:52`):

```text
~/ctx/dynamic_auth.yml
$XDG_CONFIG_HOME/ctx/dynamic_auth.json
~/.ctx/dynamic_auth.json
```

A key from `/login` sits below the provider's env var in the resolution order and above "no key" (`packages/ctx/src/ctx/ai/providers/openai_sdk.py:49`). `is_provider_configured()` consults this file, which is how `/model` and `/login` tell a keyed provider apart from an unconfigured one (`packages/ctx/src/ctx/ai/provider_catalog.py:328-356`).

## Local models

`ollama` is the only provider in the catalog flagged both `api_key_optional: true` and `is_local: true` (`packages/ctx/src/ctx/ai/provider.yaml:232-233`, `packages/ctx/src/ctx/ai/provider_catalog.py:329`). That has two visible effects: `is_provider_configured()` returns `True` for it with no key at all, and it is the target of step 4 in `detect_provider_from_env()`.

```bash
ctx --provider ollama --model qwen3-coder
```

```yaml
llm:
  default_provider: "ollama"
  default_model: "qwen3-coder"
  default_base_url: "http://localhost:11434/v1"
  auth:
    openai_compat: "none"
```

Any other local server works. Point `--base-url` at it and set `--openai-compat-auth none` (or leave it `auto` and let `is_local_base_url()` recognize the address), which keeps the request from failing on a missing key (`packages/ctx/src/ctx/ai/base.py:160-161`, `packages/ctx/src/ctx/ai/base.py:107-127`).

The `/login` picker labels these providers "local / no key needed" and offers no key prompt for them (`packages/code/src/ctx/term/commands/auth.py:124`).

## Custom providers

You can add a provider without editing `provider.yaml`. Three routes, all funnelling through the same validation (`packages/ctx/src/ctx/ai/provider_catalog.py:496-526`):

1. Drop a YAML file in `~/.ctx/providers/*.yaml`.
2. Drop a YAML file in `<cwd>/.ctx/providers/*.yaml`.
3. Call `register_custom_provider()` from Python before the first catalog lookup.

Files load in sorted filename order, global first then project-local, so project-local wins and an earlier file's slug can be overwritten (`packages/ctx/src/ctx/ai/provider_catalog.py:467-495`). `family` must be `openai_compat` or `anthropic`; anything else raises `ValueError` (`packages/ctx/src/ctx/ai/provider_catalog.py:524-526`).

```yaml
slug: my-gateway
display_name: My Gateway
description: Internal OpenAI-compatible gateway
family: openai_compat
base_url: https://gateway.internal.example.com/v1
api_key_env: MY_GATEWAY_API_KEY
known_models:
  - llama-3.3-70b
  - qwen3-coder
supports_tools: true
supports_vision: true
supports_thinking: true
fetch_models: true
models_endpoint: /models
```

Optionally nest a `model_parser` block to tell the fetcher how to read a non-standard `/models` response; the defaults are `data` for the array, `id` for the id, `context_length` for the context window, and `max_completion_tokens` for the output cap (`packages/ctx/src/ctx/ai/provider_catalog.py:75-108`).

Every custom provider with a `base_url` is mirrored into the dynamic fetcher automatically, so it shows up in `/model` and responds to `/model refresh` (`packages/ctx/src/ctx/ai/provider_catalog.py:568-590`).

## Dynamic model discovery

The static catalog knows `known_models` for each provider. To see what a provider actually serves today, run a refresh:

```bash
# inside the TUI
/model
/model refresh
/model refresh anthropic
```

`/model refresh` fetches every provider's `/models` endpoint; `refresh <slug>` fetches one (`packages/code/src/ctx/term/commands/models.py:47`). 60 of the 61 `provider.yaml` entries have `fetch_models: true`, and all 61 have a `base_url`, so all 61 can participate in dynamic model discovery (`packages/ctx/src/ctx/ai/provider.yaml`).

Fetched results are cached per provider under `~/.ctx/models/<slug>.json`, or under `$CTX_MODELS_CACHE_DIR` if set (`packages/ctx/src/ctx/ai/dynamic_models.py:306-309`, `packages/ctx/src/ctx/ai/model_fetcher.py:56-57`). The cache is valid for six hours and each fetch has a seven-second timeout, so a slow provider cannot stall startup (`packages/ctx/src/ctx/ai/dynamic_models.py:54-55`). Refreshes are de-duplicated per provider with a 60-minute cooldown to avoid hammering an endpoint (`packages/ctx/src/ctx/ai/model_fetcher.py:37`).

Context windows and output caps do not come from the provider. They come from models.dev, cached for 24 hours in `~/.ctx/models_dev_limits.json` (`packages/ctx/src/ctx/ai/context_length.py:23-24`). When a model is not in that table, `safe_max_output_tokens()` falls back to 8192 tokens under 128k context, 16384 under 256k, and 32768 above that (`packages/ctx/src/ctx/ai/context_length.py:32-35`). The full harness default for an unknown model is `agent.default_context_window`, 200000 by default (`packages/ctx/src/ctx/core/config.py:155`).

An empty cache is not an error: `/model` says "No models configured" and tells you to run a refresh (`packages/code/src/ctx/term/commands/models.py:93`).

## Known gaps

- `ctx models list --format json` lists catalog models and provider metadata but does not refresh model caches; refresh is available through `/model refresh` in the TUI.
- The shipped `llm.default_provider` is `openai-codex` (`packages/ctx/src/ctx/core/defaults/config.yml:5`), which is not a catalog slug. It resolves anyway, but only because `find_model()` falls back to a catalog-wide scan for the model id (`packages/ctx/src/ctx/ai/provider_catalog.py:676`). Pick `codex` or `openai` instead.
- `AnthropicSDKProvider` ignores the provider's `api_key_env` and only reads `ANTHROPIC_API_KEY` (`packages/ctx/src/ctx/ai/providers/anthropic_sdk.py:45-50`), so `aerolink` and `fastrouter` share that one variable with `anthropic`.
- Custom providers can select a supported transport through `api`, but cannot add a new transport adapter. Their `family` is restricted to `openai_compat` or `anthropic` (`packages/ctx/src/ctx/ai/provider_catalog.py:708-711`).
- `detect_provider_from_env()` scans in `provider.yaml` order, so with several keys exported the winner depends on file ordering rather than on anything you chose (`packages/ctx/src/ctx/ai/provider_catalog.py:383-388`).
- `llm.default_thinking_level` is not validated, and the model's `thinking_level_map` can null out a level the catalog advertises, so a typo surfaces only when the provider clamps it (`packages/ctx/src/ctx/core/config.py:140`, `packages/ctx/src/ctx/ai/base.py:269-289`).

Related pages: [configuration.md](configuration.md), [theming.md](theming.md), [cli.md](cli.md), [permissions.md](permissions.md), [skills.md](skills.md), [plugins.md](plugins.md).

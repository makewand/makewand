# Execution contract

This document covers what the Python CLI in `v4.0.0` and `master` implements: exit
codes, shared provider configuration, the call ledger and deadlines, reviewer
capacity for `makewand review`, and execution events. The canonical fixtures are in
`makewand/execution_contract.json`. v4.0.0 removed the Go engine and `serve`, the
pipeline, `run`, `race`, `apply`, `ensemble`, the daemon and `--protect`; their
contract text is in the tag `archive/pre-trim-20261105`.

## Outcomes and compatibility

| Status | Exit code | Meaning |
| --- | ---: | --- |
| PASSED | 0 | Requested stage completed |
| INTERNAL_ERROR | 1 | Local coordinator failed |
| INVALID_REQUEST | 2 | Invalid parameters or incompatible policy |
| FAILED | 10 | Known rejection or failed check |
| UNVERIFIED | 11 | Missing tests, eligible engines or approval |
| CANCELLED | 12 | Cancelled execution |
| BUDGET_EXHAUSTED | 13 | Admission refused by the shared budget |
| APPLY_CONFLICT | 14 | Destination no longer matches its frozen baseline, already has an entry the candidate adds, or has an entry apply cannot write |
| SANDBOX_UNAVAILABLE | 15 | Required isolation is unavailable |
| TIMEOUT | 16 | Requested deadline expired |
| UNKNOWN | 17 | Result cannot be established after dispatch |

`PASSED` applies to one stage. A direct `makewand <tool>` dispatch checks no
verdict: the caller accepts or rejects the result and records that with
`makewand outcome`. `outcome_known` distinguishes a timeout before invocation from
loss of a result after invocation. An unknown remote result must not trigger
automatic provider fallback or replay. A provider CLI's own refusal of the
invocation, recognized by the shared message catalog
(`makewand/cli_message_catalog.json`), is a known `FAILED` result.

Provider-result `duration_ms` measures provider execution. Accounting and
telemetry use bounded independent cleanup so cancellation cannot erase an
attempt; cleanup can delay the return after a provider finished on time. Such
a known provider result remains known.

Python `ExecutionResult` remains a three-element tuple `(success, output, error)`
with typed metadata and `to_dict()`.

Requests include task/stage/engine, tier/model, read-only and repository trust,
API policy, selected account-root reference, deadline, timeout, budget and
workflow/risk. Account references are opaque bindings to the selected credential
root, not an assertion of account identity. Neither telemetry nor the admission
ledger stores prompts or credentials. API policy retains `subscription_only`
and `allow_paid`; library users supply their application's policy explicitly.

## Shared provider configuration

The Python CLI and the Go quota helper (`makewand-server quota`) read provider
enablement from the same `config.json`. `enabled_providers` overrides the legacy
`active_providers` allowlist. Local models require opt-in.
`MAKEWAND_DISABLE_<PROVIDER>` and `MAKEWAND_ENABLE_<PROVIDER>` override the file,
then `MAKEWAND_ENABLE_PROVIDERS` replaces the result with its final allowlist.
Disabled providers are excluded from discovery probes, routing, API fallback
and quota probes.

A missing optional configuration file uses the defaults. An existing
`config.json` that cannot be read, parsed or interpreted as a JSON object stops
execution and provider discovery. The default enabled providers are not restored
after such an error.
Provider controls also require their declared types: `enabled_providers` maps
names to JSON booleans, `active_providers` is a list of strings, and
`local_model_enabled` is a boolean. An entire field set to `null` retains the
missing-field behavior. Other invalid authorization types stop execution;
for example, use `false`, not the string `"false"`.
Python saves configuration and credentials by syncing a private temporary file
and replacing the destination atomically, so readers see complete JSON documents.

For Claude, Gemini and OpenAI, API settings use this precedence:
nonempty environment variables, `api_keys.json`, `config.json`, then provider
defaults. Shared configuration accepts the native flat fields, such as
`claude_api_key` and `claude_model`, and the nested `api` provider records.
The API key, model and base URL are resolved independently; an explicit model
or endpoint override does not discard a key supplied by a lower-priority source.
An explicit per-call model takes precedence over the provider default model.
This configuration does not authorize
paid API use: `allow_paid` remains an explicit requirement. Nor does a configured
key make an engine usable by itself: routing counts an engine whose CLI is limited,
logged out or missing as usable, and the claude and codex adapters relay its work
to the API, only under `allow_paid`. The one exception is the opt-in Codex
direct-API relay, off by default and described in [SECURITY.md](../SECURITY.md).
An unreadable or malformed lower-priority `api_keys.json` produces a diagnostic;
valid environment and `config.json` fields remain available. It cannot override
the execution policy or authorize paid calls.

## Admission and deadlines

Use the same request ID and the same absolute ledger path to share a maximum across
processes; without a request ID every process starts a request of its own:

```bash
makewand codex --request-id task-42 --max-model-calls 3 --call-budget-file /tmp/task-budget.json --readonly -f task.md
```

Admission locks the `.lock` sidecar with compatible Unix `flock` or Windows
`LockFileEx`, atomically replaces a private schema-1 JSON ledger, and preserves
unknown extension fields. A call that states a lower maximum lowers the one the
ledger holds; no call raises it. A request's maximum goes up only through
`makewand budget request --request-id <ID> --set-limit <N>`, an operator action
after approval that keeps the ID and the count already used. Failed, cancelled
and interrupted attempts still count.
No result, token or fee is inferred from an unfinished reservation.

Ledgers are limited to 16 MiB and must be regular files; devices, pipes, malformed
JSON and nonfinite values are rejected before invoking a provider. Budget lock
acquisition obeys the admission deadline. Accounting has a separate bounded
cleanup deadline so expired work cannot discard the record of a sent attempt.

The Python SDK resolves operator-selected aliases at the start of each locked
transaction and keeps its canonical parent directory pinned through lock, read,
temporary write and atomic replacement. POSIX operations use that directory
file descriptor; Windows holds the canonical ancestor chain without delete
sharing. Unsafe file types, owners or multiple links are rejected before
permission changes or writes.

`--max-model-calls` states a request's maximum at the CLI entry point. A call
with `--request-id` and no stated maximum gets 3: that filled-in value starts a
new request and never lowers a maximum somebody chose (stated when the request
began, or changed since), and `route` then prints the maximum the ledger holds. A
request begun without any maximum, by a real probe that inherited its ID for
example, holds 200 if its calls are counted at all (with a ledger, a daily limit or
the capacity policy); nobody chose that, so the filled-in 3 lowers it. The execution
library requires a ledger path when a maximum is set; it cannot silently start a second
independent budget. With neither a stated maximum nor a request ID, no
per-request maximum applies. This is a dispatch limit, not a vendor billing or
token limit. A
provider CLI may perform several internal tool turns during one admitted
invocation; explicit HTTP retries after known refusals consume new admissions.
Read-only scope also constrains API fallback, which cannot apply generated code
to the workspace.

Nested Python SDK requests inherit the parent's effective deadline and ledger.
They cannot increase its maximum or select a different ledger. Dispatch attempt
IDs are recorded even without a configured limit, so validated provider spans
can count dispatches without inferring token use or fees.

For direct provider commands and `review`, an omitted `--timeout` inherits
`--total-timeout`. With neither option, the per-call default is 1800 seconds.
With both options, the per-call limit is their minimum. `sandbox` retains its
independent 120-second default.
Dispatched children inherit their task deadline; the observer excludes tasks
within that deadline from hung classification, cleanup candidates and termination.
Child scopes can shorten a parent deadline, never extend it. Cancellation
terminates local work where the adapter supports it; it cannot revoke a remote
call already sent.

## Reviewer capacity

A review verdict counts only from a reviewer that received the complete prompt
with the complete diff. Diffs and prompts are measured as dispatched: an
undecodable file-name byte counts as its four-byte `\xNN` escape, for the review
cap, the whole-prompt limits and the local context window alike. A diff over the
review cap (`MAKEWAND_REVIEW_DIFF_MAX_BYTES`, default 262,144 bytes; an invalid
value falls back with one warning) is never reviewed truncated by
`makewand review`: the outcome is `UNVERIFIED`.

The agy adapter passes a prompt over 32 KiB as a file that its agent reads in
paged views, so no review prompt over 31 KiB goes to agy. `makewand review`
keeps its codex → agy ladder, so when agy is the only usable engine there an
oversized prompt ends `UNVERIFIED`.

Read-only local model calls go to Ollama's native
`/api/chat` with `truncate: false` and `shift: false`. `num_ctx` is a token
estimate of the messages (half their dispatched UTF-8 size, each ASCII digit one
token) plus 512 template and 8,192 answer tokens, capped at the model's trained context
length from `/api/show`. The answer counts only when `prompt_eval_count` and
`eval_count` show that the prompt fitted with room for the system message and
the answer, and that at least one token per 6 bytes was processed. A prompt that
fills that window, or that Ollama refuses as too long, is sent once more with room
for one token per byte (`num_ctx` up to the prompt's bytes + 8,704, capped at the
trained length); when `/api/show` reports no context length nothing is retried
and only a prompt and answer within 2,048 tokens count. An endpoint without
Ollama's native API (vLLM, llama.cpp, LM Studio) is asked through its
OpenAI-compatible API and counts only when `usage.prompt_tokens` is at least the
prompt's bytes / 6. A context-length refusal, a missing count or a failed
`/api/show` probe is `UNVERIFIED`. Coding dispatches keep the OpenAI-compatible
path. OpenRouter requests send `transforms: []`, and its context-length refusals
are `UNVERIFIED`. Residual: a server that cuts a prompt yet reports at least one
token per 6 bytes (an Ollama that over-reports its trained length, a truncating
llama.cpp or LM Studio overflow policy, an OpenAI-compatible proxy in front of
Ollama) cannot be told from a whole prompt; prompts made of long runs of one
character can fail closed, and a retried window can need a large KV cache.

## Stage measurements

Set `MAKEWAND_EXECUTION_EVENTS_FILE` to enable private JSONL events. Each span's
start/end records share `event_id` and `task_id`; provider spans also bind to
`attempt_id`. Events record the stage, engine, read-only flag, timestamps,
duration, outcome, safe error category and optional artifact digest. Nested
stages are reported separately and must not be summed into a total duration.

Events exclude prompt text, source paths, output, raw errors and credentials.
Observed tokens and fees may be recorded; estimates must remain separate from
observed amounts. Unmeasured token, monetary and memory values stay `null`.
Memory sampling across arbitrary vendor process trees is not implemented in
this revision. An incomplete span has no final duration. Telemetry failure must
not replay a model task or invalidate an already completed operation.

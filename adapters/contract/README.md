# The event contract

An adapter translates coding-CLI output into contract events; the runtime (`instance/runtime/run.py`) validates them and is the only writer to `local/events.db`. The observer opens the database read-only; adapters never open it (they get the wake text on stdin). CLI sessions—not the observer log—supply conversation history to the models for black-box adapters.

[`events.json`](events.json) defines the fields. Run `python3 dev/adapters/contract/test_contract.py` to check storage and observer rendering against the same events. Each adapter also has its own translator and regression tests under `dev/tests/`.

## Events

| Type | Direction | To the model | When written |
|---|---|---|---|
| `user_message` | input | ✔ | One wake (`files` lists this batch of inbox files, `attempt` is which reminder this is; when a new conversation continues the last turn, `unfinished` names that turn's unfinished messages and `carried` is how many errors in a row came before) |
| `tool_result` | input | ✔ | A tool call got its result |
| `assistant_message` | output | ✔ | One complete response from the model (`blocks`) |
| `error` | output | ✘ | This request failed (upstream, provider client, or per-turn cap). `class` has only two values: `transient` (the runtime retries per the backoff table) and `permanent` (retrying will not help; the runtime stops at once and reports). **The runtime also appends the cause to `inbox/ERROR.md`** (`from: @system`; `budget: 0` is added only for tick-level failures), because this event is not sent to the model, making `inbox/ERROR.md` the only place the model learns why the last tick failed |
| `user_note` | output | ✘ | A mark for humans only, e.g. a conversation retirement note (`kind: retired`) or a black-box adapter's subagent start/end (`kind: subagent`, `task` = that subagent's ID) |

See [`events.json`](events.json) for each field. Two cross-field rules are below.

## Blocks (in the `blocks` of `assistant_message`)

| Block | Fields |
|---|---|
| `thinking` | `provider` + `model` + `opaque_b64`, all three required |
| `text` | `text` |
| `tool_use` | `id` + `name` + `input` (an object; if the arguments are not valid JSON, `{"_invalid": "<original>"}`) |

`thinking` is **the only block allowed to store provider-shaped content**: what goes into `opaque_b64` is up to each adapter or provider client (for example, raw thinking text or a signed provider block JSON). **Whether to send it back depends only on `provider`, not `model`, and that rule belongs to the adapter or provider client.**

## `usage` on `assistant_message` (optional)

When an upstream CLI or provider client reports usage, it goes here **in OpenAI's shape**, read consistently by the runtime, observer, and roster:

| Field | Meaning |
|---|---|
| `prompt_tokens` | The input tokens actually sent in **the single request behind this reply**: the observer's **exact anchor** for context use (subsequent increments are estimated from characters). For a turn with multiple requests, the sum **must not** be reported here |
| `completion_tokens` | Output tokens |
| `total_tokens` | **Real consumption**: the observer sums these per message into the conversation total. With one request behind a reply, this equals `prompt_tokens + completion_tokens`; with multiple requests behind it (a black-box adapter running multiple model/tool steps within one turn), it is the sum of all those inputs plus output—**not** `prompt_tokens + completion_tokens` |

**The contract does not require reporting usage**: without `usage` (or without `prompt_tokens`), the observer falls back to estimating from characters (`CHARS_PER_TOKEN = 3`). It is a best-effort reading, not an obligation.

- **`pi` adapter** ([`adapters/pi/run.py`](../pi/run.py)): each assistant reply carries usage for **that single request**: `prompt_tokens = input + cacheRead + cacheWrite`, `completion_tokens = output`, `total_tokens = totalTokens`, attached to every reply.
- **`claude` adapter** ([`adapters/claude/run.py`](../claude/run.py)): one call can span multiple segments and `result` lines (for example, when Claude waits on its own background subagent and then continues). Each segment's usage is attached to **the last `assistant_message` of that segment** and emitted as soon as `result` arrives: `prompt_tokens = input_tokens + cache_creation_input_tokens + cache_read_input_tokens` from that reply's own `message.usage` (context actually sent in that single request); `completion_tokens` = the `result` line's `output_tokens`; `total_tokens` = the `result` line's three input counts plus output. Because the `result` line's input total sums all requests in the segment, earlier replies in the segment receive only `{prompt_tokens}` (their own single-request input) so live context readings stay accurate without double-counting `total_tokens`.
- **`codex` adapter** ([`adapters/codex/run.py`](../codex/run.py)): the turn total from `turn.completed` (subtracting earlier turns when the local rollout confirms thread-wide counters) is attached to the last reply as `completion_tokens` and `total_tokens` (the turn's summed input + output). `prompt_tokens` is tracked from Codex's rollout (`token_count.info.last_token_usage.input_tokens`, cache included): whenever a reply is emitted and a new reading exists, it is attached once. Because Codex writes the reading **after** a request finishes, mid-turn values reflect the previous request (one step behind); the turn's last reply waits up to 1 second for the final reading so it is exact.
- **`agy` adapter** ([`adapters/agy/run.py`](../agy/run.py)): one report per request (one `agent_response` step): `prompt_tokens = input_tokens + cache_read_tokens`, `total_tokens = prompt_tokens + output_tokens`. For a request that only invokes tools without emitting text, the usage is attached to the `tool_use` reply that follows.

## Two rules

1. **One event = one transaction**: either the whole event is stored or nothing is (no partial events). When a payload exceeds 1 MB, the full payload goes into `event_blobs`, and the event keeps a `_blob_ref` placeholder.
2. **`error` and `user_note` are not model inputs**. The runtime reports failures to the model separately via `inbox/ERROR.md`.

## Who reads and writes it

| Component | Access |
|---|---|
| `instance/runtime/run.py` | Writes `local/events.db` (the only writer), validates each event against [`events.json`](events.json), and decides wake/retry behavior from stored events |
| `observer/observer_data.py` | Opens `local/events.db` read-only to render blocks and context estimates (and imports read-evidence and budget helpers from `instance/runtime/`) |
| Adapters (`adapters/*/run.py`) | Get the wake text on stdin (`{"prompt": …}`); built-in adapters never open `local/events.db` (an event-driven custom adapter may read it read-only) |

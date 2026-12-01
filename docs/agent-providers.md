# Named agent providers

`clauderoutine` (Claude Code Routine), `claudeduet` (Claude Duet),
`gemini_spark` (Gemini Spark), `grokbot` (Grok Bot) and `muse` (Muse Wonder
agent) are separate provider identities. Existing `dot`, `grok`, `claude` and
API routes keep their meanings. Names are not interchangeable worker
credentials or model attestations. Agent mode stays separate from API mode
(`gemini_api` and similar).

| Provider | Configuration type | Example enablement | Invocation |
| --- | --- | --- | --- |
| `clauderoutine` | `claude_routine` | `true` | Push: Cloudflare fires the Claude Code Routine API per task; dispatch takes seconds |
| `claudeduet` | `claudeduet` | `true` | `pull_poll`; the agent runs an hourly schedule, lists assigned tasks, claims and reports over MCP |
| `muse` | `muse` | `false` | Asynchronous `webhook_trigger` (configured `url` + `key_env`) or `mcp_events` (`events/subscribe`) + OAuth MCP claim (registered; kept disabled by default) |
| `grokbot` | `grok_webhook` | `false` | Opt-in Grok Bot Routine `webhook_trigger` (registered; kept disabled by default) |
| `gemini_spark` | `gemini_spark` | `false` | `pull_poll`; Spark requires manual confirmation for every write tool call, so it stays disabled |
| `dot` | `dot_events` | `false` | Opt-in Dot `mcp_events` subscription + OAuth MCP claim (registered; kept disabled by default) |

Agent tasks route in order of `clauderoutine` (push) and `claudeduet` (pull).
No other agent provider is enabled or listed in a scenario. API-mode scenarios
never list agent providers.

In `config/quant.example.json` and `cloudflare/task-service/wrangler.example.jsonc`, `clauderoutine` and `claudeduet` are `enabled: true` while `muse`, `grokbot`, `gemini_spark`, and `dot` remain `enabled: false` without URLs or secret bindings. The enclosing Python example service stays `enabled: false`. Synchronous API slots include `openai` (`openai_api`), `claude` (`anthropic_api`), `gemini` (`gemini_api`), and `chatgpt-plan` (`chatgpt_plan_oauth`), all disabled and unauthorized until configured; `max_output_tokens` supports `1..32768` and `timeout_seconds` supports `1..180`.

To enable a Routine adapter (`grokbot`, `clauderoutine`), supply an approved HTTPS endpoint, `key_env`, and bound Secret; `claude_routine` only accepts the official `api.anthropic.com` fire path. Disabled `grok_webhook`/`claude_routine` entries skip URL and `key_env` checks during configuration validation. Without credentials, Python startup and Worker submission both reject enabled triggers. Disabled `dot_events` providers also fail closed (`disabled` or `not_configured`) in both Python and Worker runtimes. There is no fallback to a disabled agent or API route.

## Pull-poll agents

Claude Duet (`type: "claudeduet"`) is the enabled pull consumer. Gemini Spark
(`type: "gemini_spark"`) is registered but disabled: it is a consumer agent with
no inbound API or webhook, but it requires a manual confirmation for every write
tool call and cannot run unattended. Both add the Worker as a custom MCP
connector and run their own schedule. `deliveryMode` is `pull_poll`: the Worker
makes no outbound call for these providers. Configure them without `url` or
`key_env`:

```json
{"AGENT_PROVIDERS":{"claudeduet":{"type":"claudeduet","enabled":true,"poll":{"claim_timeout_seconds":7200,"stale_after_seconds":10800},"capabilities":{"image_input":false}},"spark":{"type":"gemini_spark","enabled":false}}}
```

`poll.claim_timeout_seconds` (`60..86400`, default `7200`) bounds how long an
unclaimed pull task stays with its current provider; `poll.stale_after_seconds`
(`60..604800`, default `10800`) bounds how long a worker counts as live. Unknown
keys and `url`/`key_env` are rejected. Push providers accept the optional
top-level `claim_timeout_seconds` (`60..86400`, default `900`) without a `poll`
block; the setting only controls claim-timeout handoff. The Python runtime
accepts the same pull fields but fails closed at startup when either provider is
`enabled: true`; pull-poll agents are served by the Cloudflare Worker only.

Each scheduled run calls `list_assigned_tasks` (optional `project`, optional
`limit` `1..20`, default `10`). It returns all eligible tasks up to the limit,
oldest `assigned_at` first, with `task_id`, `project`, `status`, `revision`,
`deadline` and `claimed`; materials are fetched with `get_task`. The call records
`agent_presence(owner, provider, last_seen)` for every project scanned, and
routing uses that presence as readiness (missing or older than
`stale_after_seconds` is `stale`). `list_assigned_tasks` is only advertised for
`pull_poll` providers.

A queued pull task enters `running` with `handle.acceptance = "poll_pending"` and
no outbound request. At submit the Worker stores the ordered `fallbacks` list.
`fallbacks` and `assigned_at` are internal scheduling state and are not exposed
in REST task records or OAuth MCP task snapshots.

Claim-timeout handoff applies to any unclaimed agent-mode task with stored
`fallbacks`, in either delivery order. If the task is still unclaimed after the
current provider's `claim_timeout_seconds` (pull: `poll.claim_timeout_seconds`;
push: top-level `claim_timeout_seconds`), the Worker reassigns it in one
transaction to the first fallback whose provider is currently ready, rewrites
the stored request model/reasoning effort, resets `assigned_at`, records a
`reassigned` event, and drops consumed fallbacks. A ready push fallback returns
the task to `queued` so the normal wake runs; a ready pull fallback enters
`running` with `poll_pending`. Event-subscription agents (`dot_events`, `muse`
without a trigger URL) are never handoff targets: their cursor-based fan-out
cannot deliver a mid-flight reassignment exactly once. They remain valid
primary providers. A due task that could not be handed off yet is retried after
at most 60 seconds (immediately after a slow wake), never past its deadline.

A definitive push-wake rejection (`submission_rejected`) also hands off
immediately when a ready fallback exists. An ambiguous wake
(`outcome_unknown`, timeout after send) never hands off immediately: the task
keeps its current provider and waits for the same claim timeout, so a routine
that did start can still claim it. The timeout pass includes unclaimed
`outcome_unknown` tasks. A claimed task is never handed off, and the old
provider can no longer claim it.

Capabilities are declared per adapter: `claudeduet` has `write_needs_human:
false`; `gemini_spark` has `write_needs_human: true` because Spark requires a
manual confirmation for every write tool call, which is why Spark stays disabled
and out of every scenario. `image_input` comes from
`capabilities.image_input` (default `false`); a submitted image task skips a
candidate that declares `image_input: false`, while an undeclared push adapter
keeps its previous behaviour.

`muse` is the reserved long-conversation agent identity for Muse Wonder. It is
not an API-mode model slot and must not share Gemini or ChatGPT plan routes.
Shared surface with Dot / GrokBot / Claude Routine / Claude Duet / Spark is the
**Cloudflare Worker** task service (OAuth, queue, MCP claim/report). Each named agent keeps
its own wake channel; they must not share a Cursor Cloud Agents launch path.

The Cloudflare Worker uses a shared asynchronous callback core (durable task state, OAuth MCP claim/report, and signed `COMPLETION_WEBHOOKS` terminal callbacks) with platform-specific adapters in `cloudflare/task-service/src/agent-adapters.mjs` and `src/ai_service/providers.py`. Scheduled polling (`poll_muse_tasks` / `muse_poll_seconds`) remains retired; pull-poll presence is recorded only when the agent itself lists tasks.

### Muse asynchronous wake modes

Configure `AGENT_PROVIDERS.muse` with `url` and `key_env` to wake Muse via `webhook_trigger` (direct Muse trigger endpoint or lightweight wake bridge), or omit `url` to wake via scoped `mcp_events` subscriptions (`events/subscribe`). Results return through OAuth MCP `claim_task` and `report_task_result`, and terminal callbacks can notify callers asynchronously via `COMPLETION_WEBHOOKS`. Keep the example provider disabled in production until its project and worker grant pass end-to-end acceptance. Cloudflare does not use Cursor Cloud Agents or require a Muse API key.

## Routing and admission

The default examples route `agent` to `clauderoutine`, with `claudeduet` as the
ordered pull fallback. Projects admit the matching model aliases and OAuth
workers explicitly. `muse`, `grokbot`, `gemini_spark`, and `dot` remain
registered but disabled. API profiles have their own provider and model
allowlists and never list agent providers.

Placeholder worker grants use distinct subjects and `azp` clients, with only
`tasks:read` and `tasks:work`. They are examples, not live admissions.

For the Worker, `AGENT_PROVIDERS` in `cloudflare/task-service/wrangler.example.jsonc`
contains the registrations. The other admission maps intentionally stay
empty. An operator must separately provide all of the following through the
existing protected configuration process:

- A route such as `PROJECT_POLICIES[project].providers["agent"] = "clauderoutine"`
  and the corresponding model allowlist, plus a `claudeduet` fallback route where
  pull delivery is admitted.
- `PROJECT_CONTEXTS[projectId].providers` containing the exact provider identity.
- A distinct `AUTH_CLIENTS[clientId]` entry with that provider, the MCP resource
  and read/work scopes; explicit same-owner `projects` only where required.

- The matching `ADMISSIONS_JSON` entry binding organization, project, user,
  owner, client and provider. Caller identities remain submit/read only.

Dot and Muse worker grants use `events:subscribe` for scoped queue delivery.
Claude Routine and Grok Bot use Routine webhooks. Existing project/provider
checks reject legacy `grok` or `claude` workers claiming a new provider's task.
Registering an OAuth public client alone does not grant task access. The examples
include no registration or grant-writing tooling.

## Scenario contracts and verification

These names are accepted in the instance and task schemas wherever other agent
workers are accepted, including the agent phase of `protocol_probe`. API-only
phase, tool and budget restrictions remain. Offline compilation does not enable
a provider or change its policy.

The current pilot adapter and candidate helper
remain restricted to a single Dot stage; do not switch an existing pilot by
changing its worker name alone.

Grok Bot reuses [Routine webhook semantics](https://cursor.com/help/grok-bot/routines):
only task identifiers/revisions are sent, HTTP 200 means started, and completion
requires the assigned worker's current claim and schema-valid report.

Unknown acceptance is never retried immediately; an unclaimed task may still
hand off to a ready fallback after its claim timeout. Cancellation requires
worker confirmation.
Model verification remains `unavailable` for native trigger receipts.

Offline regressions cover schema compilation, enablement, missing credentials,
scoped claim/report, cross-provider/project denial and no immediate retry after
ambiguous receipts. They use synthetic credentials and intercepted transports
only; they do not verify real connections, billing, latency or business
completion.

The native three-role briefing consumer also accepts the new provider names
in its protected role binding. Distinct worker identities and current readback
remain required; a name alone never yields approval, and `gemini_spark` remains
disabled in the examples until an operator admits its Worker route and MCP
grant.
Preflight worker tool verification (`check_worker_tools`) accepts enabled
owner-scoped `dot_events` or `muse` workers. Enable an agent project route
only after verifying its delivery mode, MCP worker identity, cancellation, and
result receipt.

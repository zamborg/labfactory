# Lab Factory Layers

Lab Factory is split into five clean layers. Every layer has one job and never
reaches across its seam.

## 1. Kernel (`labfactory.kernel`)
The research run plane. Owns four primitives and nothing else:
- **Factory**: global resource control plane (encrypted provider records, Labs,
  usage ledger, budget grants and requests). Tracks spend without enforcing caps.
- **Lab**: a git-backed workspace (`agents/`, `modules/`, `docs/`) led by one
  persistent **PI Bot**.
- **Bot vs Session**: Bots persist across turns and own ongoing outcomes;
  Sessions are bounded workers that run a task, report back to their parent (or
  the nearest open owner), and close once their inbox is empty.
- **Modules**: Lab-scoped directories under `modules/` with a `module.toml`.
  The kernel hosts, addresses, and serves them without understanding their
  semantics.
- **Previews**: names for ports on the Lab's computer. The kernel stores the name
  and port only; agents start and stop the apps themselves.

A turn's events are appended to `transcript.jsonl` as they happen, ending with a `status` of `completed`, `failed`, or `canceled`. The kernel can
cancel a turn in flight; the agent, its shell, and its conversation remain.

The kernel never names a provider, harness, or research methodology.

## 2. Adapters (`labfactory.adapters`)
Where agents execute locally:
- **Harness** (`ClaudeCodeHarness`, `CodexHarness`): turns an inbox batch into
  one headless CLI turn and parses structured events (`delta`, `text`, `tool`,
  `tool_result`, `usage`, `session`, `notice`, `error`).
- **Runner** (`TmuxRunner`): owns one local tmux window per agent, and interrupts
  the command in it on cancel.

**Two separate seams, never merged:** agents always run locally via the Runner;
GPU/remote jobs run via **Compute connectors** (provider credentials + docs in
`docs/compute/`), never as a sandbox agents live inside.

## 3. API (`labfactory.api`)
Thin FastAPI layer over the Kernel with scoped bearer tokens:
- **Factory token**: owner control over providers, Labs, grants, and decisions.
- **Lab/agent token**: scoped to one Lab for `lf` commands inside agent shells.
- **Module token**: read-only, short-lived token passed to sandboxed static
  Module iframes via `#lf_read=...&lab=...`.

- **Event stream**: `GET /v1/agents/{id}/events?stream=true` follows the transcript
  as server-sent events; resume with `Last-Event-ID` or `after`.
- **Preview proxy**: `/v1/labs/{lab}/previews/{name}/…` forwards HTTP and WebSockets
  to `127.0.0.1:<port>` only. Factory credentials never reach the app, and its pages
  are sandboxed away from the Factory UI. The preview's `url` carries its own key.

## 4. Interfaces (`labfactory.cli` and `labfactory.web`)
CLI-first: `lf` is the canonical interface for both humans and agents. The web
UI calls the exact same `/v1/...` endpoints with zero private endpoints.

## 5. Lab Workspace (agent-authored)
Everything research-specific lives in the Lab's git workspace: `BOT.md` roles,
experiment code, compute launch scripts, W&B run logging, Agent Lens tracing,
and custom Modules (`modules/home/`, dashboards, boards, reports).

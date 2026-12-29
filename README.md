# Lab Factory

A local, CLI-first research workspace. Create a Lab, talk to its PI, and let it
delegate bounded work to a Session. Labs are git workspaces; the Factory
tracks activity and costs without enforcing budgets. W&B owns Runs and
artifacts, not the Factory.

## Set up

Install [uv](https://docs.astral.sh/uv/), git, tmux, and Python 3.11+ on a
POSIX machine. Install and authenticate either [Claude Code](https://code.claude.com/docs/en/setup)
(`claude`) or [Codex CLI](https://developers.openai.com/codex/cli)
(`codex`, tested API configuration targets 0.180.0). Make sure your chosen
CLI and tmux are on `PATH`.

```sh
git clone https://github.com/zamborg/labfactory.git
cd labfactory
uv sync
source .venv/bin/activate
lf serve
```

In a second terminal, activate the same environment. Export the credentials
for the providers you use, then connect them by **variable name** so that
values are not passed on the command line:

```sh
source .venv/bin/activate
# Export WANDB_API_KEY, WANDB_ENTITY, and WANDB_PROJECT first.
lf provider connect wandb --kind tracking --env WANDB_API_KEY --env WANDB_ENTITY --env WANDB_PROJECT

# Choose the model provider for your harness, or use its existing login.
lf provider connect anthropic --kind model --env ANTHROPIC_API_KEY
lf provider connect openai --kind model --env OPENAI_API_KEY

# Optional; skip unless you have Modal or CoreWeave Sandbox credentials.
lf provider connect modal --kind compute --doc docs/compute/modal.md \
  --env MODAL_TOKEN_ID --env MODAL_TOKEN_SECRET
lf provider connect cwsandbox --kind compute --doc docs/compute/cwsandbox.md \
  --env CWSANDBOX_API_KEY
```

To track dollar spend as well as token counts, set `LF_CLAUDE_MODEL` or
`LF_CODEX_MODEL` before starting the server and pass `--prices` when
connecting that provider. The JSON format is
`{"EXACT_MODEL_ID":{"input_tokens":3,"output_tokens":15}}`; substitute your
model's actual rates in USD per million tokens. With no matching price, the
Factory uses harness-reported spend when available; otherwise it records the
token counts at $0. Both dollar spend and input/output token counts appear in
`lf usage` and the UI. Providers exist only when explicitly connected. Record
remote compute spend with `lf record compute PROVIDER AMOUNT_USD`.

## Try the loop

**Web:** Visit [http://127.0.0.1:8765](http://127.0.0.1:8765), choose **New
lab**, and select your installed harness. In the PI chat, send the prompt
below. Watch the Session appear in the agent list and open its transcript.
Return to the Factory to see usage. The UI shows the matching `lf` command
for each action.

**CLI:**

```sh
lf lab create "Run smoke test" --harness claude --tokens 5 --compute 0
# Copy the Lab id and pi_agent_id from the output.
export LF_LAB_ID=<lab-id>
lf send <pi-agent-id> "Spawn one local Session. Have it use `uv run --with wandb` (or the optional `tracking` extra) to create a real online W&B Run in WANDB_ENTITY/WANDB_PROJECT, log a small loss curve, finish the run, and send the Run URL back to you. Add that URL to the Lab homepage."
lf ls
lf logs <pi-agent-id>
lf logs -f <session-id>    # follow it live
lf cancel <session-id>     # stop its current turn; send a message to redirect it
lf usage
```

Wait for the Session to close and the PI to receive its report. Open the Run
URL to verify the metrics. The PI can edit Home in place or add a URL Module
for the Run. Use **Open in new tab** if W&B blocks embedding. Replace
`--harness claude` with `--harness codex` if that's the CLI you installed.

## Local operation

- `tmux attach -t labfactory` lets you watch active agent windows.
- `lf lab pause LAB` or `lf lab stop LAB` stops scheduling work;
  `lf lab resume LAB` resumes scheduling. Budget requests never gate a turn.
- Defaults: `~/.labfactory` for local state, `127.0.0.1:8765` for HTTP.
  For a custom directory set `LF_DATA_DIR` in both terminals (or pass
  `lf serve --data-dir DIR` and set `LF_DATA_DIR` in the client).
  `LF_API_URL` points the CLI at a different local port.
- `lf preview add NAME --port PORT` shows a web app running on this machine under
  **Computer → Apps**. Codex agents need `LF_CODEX_SANDBOX=danger-full-access` set on
  the server to keep such apps running on Linux; this removes Codex's command sandbox.
- Keep the service on loopback. The local UI has Factory credentials,
  and agents run code under your OS account. Keep the data directory
  private and use trusted Modules, prompts, and providers.

**Agent Lens (optional):** Install the appropriate npm package and follow
its setup: [`@coreweave/forge-agent-lens-for-claude-code`](https://www.npmjs.com/package/@coreweave/forge-agent-lens-for-claude-code)
or [`@coreweave/forge-agent-lens-for-codex`](https://www.npmjs.com/package/@coreweave/forge-agent-lens-for-codex).
Supply `FORGE_TRACE_PROJECT` (`entity/project`) and `WANDB_API_KEY` using
the provider environment. Review the plugins' scope before enabling them:
Claude's plugin can trace all Claude Code sessions on the machine; the
Codex package documents explicit collection for headless runs.

Run `lf docs lf`, `lf docs layers`, `lf docs modules`, `lf docs adapters`, `lf docs modal`, or
`lf docs cwsandbox` for reference docs (`LF.md`, `LAYERS.md`, `MODULES.md`, and
`ADAPTERS.md` are copied into every Lab, along with docs for connected
providers). Run tests with `uv run pytest`.

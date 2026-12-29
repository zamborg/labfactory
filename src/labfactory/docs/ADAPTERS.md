# Adapters

A harness builds one headless command and parses each output line into events;
`adapters/harness.py` lists them. Claude Code streams text as it is written.
Codex reports each message, tool call, and tool result as it completes. A runner
opens an agent shell, runs the command, can cancel it, and closes the shell.
Cancel sends the harness an interrupt, then kills whatever is still attached to
it after a few seconds; detached processes keep running. Codex reports no usage
for a canceled turn, so those tokens are counted in the agent's next turn. The local runner uses one tmux window per agent;
attach with `tmux attach -t labfactory` while a turn is running.

The Factory commits the Lab git workspace after each turn. Model price tables
are provider data keyed by the exact model ID and token usage field. Values
are USD per million tokens. If no price matches, the Factory records the
harness-reported cost, or $0 when none is reported. Token counts (input and
output) are aggregated per Lab and per agent in `lf usage` and `/usage`. Set
`LF_CLAUDE_MODEL` or `LF_CODEX_MODEL` before starting the server when you want
to pin a model. Codex's `input_tokens` already include its cached tokens, so price
`input_tokens` and `output_tokens` only.

`codex exec` signs in with its own login or `CODEX_API_KEY`; the Factory passes a
connected `OPENAI_API_KEY` as that. Codex commands run in its `workspace-write`
sandbox. Set `LF_CODEX_SANDBOX=danger-full-access` before starting the server to
remove it, for example so that Codex can leave preview servers running on Linux.

Compute connectors are separate: they are pure provider data (credentials +
how-to doc) connected via `lf provider connect`. An agent launches jobs using
the provider's tools, records external compute spend with `lf record compute`,
and logs research output outside the Factory.

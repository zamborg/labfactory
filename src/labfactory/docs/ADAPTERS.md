# Adapters

A harness builds one headless command and parses its output into text, tool,
usage, completion, and error events. A runner opens an agent shell, runs the
command, and closes the shell. The local runner uses one tmux window per agent;
attach with `tmux attach -t labfactory` while a turn is running.

The Factory commits the Lab git workspace after each turn. Model price tables
are provider data keyed by the exact model ID and token usage field. Values
are USD per million tokens. If no price matches, the Factory records the
harness-reported cost, or $0 when none is reported. Token counts (input and
output) are aggregated per Lab and per agent in `lf usage` and `/usage`. Set
`LF_CLAUDE_MODEL` or `LF_CODEX_MODEL` before starting the server when you want
to pin a model.

Compute connectors are separate: they are pure provider data (credentials +
how-to doc) connected via `lf provider connect`. An agent launches jobs using
the provider's tools, records external compute spend with `lf record compute`,
and logs research output outside the Factory.

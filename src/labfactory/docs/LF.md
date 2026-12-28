# Lab Factory CLI

Run `lf --help` and `lf COMMAND --help` for exact arguments. Commands accept
`--json`. Inside an agent shell, `LF_TOKEN`, `LF_API_URL`, `LF_LAB_ID`, and
`LF_AGENT_ID` are set by the Factory. On your own terminal, pass the Lab ID or
set `LF_LAB_ID` and let `lf` read the Factory token from the data directory.

- `lf ls` lists the Lab's agents; `lf show AGENT` inspects one.
- `lf send AGENT "message"` sends a message; `lf wake --in 30m` wakes yourself later.
- `lf bot spawn --role "Maintain the literature review" "Literature"` creates a persistent Bot.
- `lf session spawn "Run the experiment and report evidence"` starts a bounded Session.
  Add `--harness claude` or `--harness codex` to override your current harness.
- `lf logs AGENT` shows the transcript; `lf usage` and `lf budget show` report spend and grants.
- `lf module ls`, `lf module add NAME --kind url --source URL`, and `lf module rm NAME`
  manage directory-backed Modules. Edit `modules/home/index.html` directly.
- `lf request budget compute 10 --reason "Why more compute helps"` records a request; it gates nothing.
- `lf provider ls` and `lf provider show NAME` describe providers without exposing credentials.

Only the Factory owner can connect providers, create or control Labs, add
grants, or decide requests. A Bot or Session can spawn another Session in its Lab.

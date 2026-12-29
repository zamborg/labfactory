# Lab Factory CLI

Run `lf --help` and `lf COMMAND --help` for exact arguments. Commands accept
`--json`. Inside an agent shell, `LF_TOKEN`, `LF_API_URL`, `LF_LAB_ID`, and
`LF_AGENT_ID` are set by the Factory. On your own terminal, pass the Lab ID or
set `LF_LAB_ID` and let `lf` read the Factory token from the data directory.

- `lf ls` lists the Lab's agents; `lf show AGENT` inspects one.
- `lf send AGENT "message"` sends a message; `lf inbox AGENT` lists queued messages; `lf wake --in 30m` wakes yourself later.
- `lf bot spawn --role "Maintain the literature review" "Literature"` creates a persistent Bot.
- `lf session spawn "Run the experiment and report evidence"` starts a bounded Session.
  Add `--harness claude` or `--harness codex` to override your current harness.
- `lf cancel AGENT` stops an agent's current turn. The agent keeps its conversation and
  runs its queued messages next, so `lf send` then `lf cancel` redirects it. A canceled
  Session stays open; send it a message to continue or `lf close` it.
- `lf logs AGENT` shows the transcript, and `lf logs -f AGENT` follows it live; `lf usage` reports spend, token counts (input/output), and budgets; `lf budget show` shows grants.
- `lf record compute PROVIDER AMOUNT_USD` records remote compute spend (e.g. from CoreWeave or Modal) in the Lab usage ledger.
- `lf files ls` and `lf files cat PATH` browse and read files on the Lab workspace computer; `lf activity` shows recent workspace git commits.
- `lf module ls`, `lf module add NAME --kind url --source URL`, and `lf module rm NAME`
  manage pinned Apps/Modules. Edit `modules/home/index.html` directly.
- `lf preview add NAME --port PORT` shows a live web app in the Lab's Apps pane;
  `lf preview ls` reports whether each one is answering, and `lf preview rm NAME` removes it.
- `lf request budget compute 10 --reason "Why more compute helps"` records a request; it gates nothing.
- `lf provider ls` and `lf provider show NAME` list connected providers and their docs without exposing credentials.
- `lf docs layers` explains the five Lab Factory layers and seams.

## Live app previews

```sh
nohup streamlit run app.py --server.address 127.0.0.1 --server.port 8501 --server.headless true > app.log 2>&1 &
lf preview add dashboard --port 8501
```

- Listen on `127.0.0.1` (Vite needs `--host 127.0.0.1`) and detach with `nohup … &`, so that
  the app outlives your turn. After a restart of the computer, start it again; the name stays registered.
- Running `lf preview add` again with the same name points it at the new port.
- The app is served under the `url` that `lf preview add` returns. Relative links, requests, and
  WebSockets work as they are. If the app needs its base path, register it first, then pass that `url`:
  Gradio takes `root_path=URL` without the final slash. For apps that expect the full path in each
  request, add `--keep-prefix`: `vite --host 127.0.0.1 --port 5173 --base URL`.
- Previews run in a sandboxed frame without cookies or local storage.
- Codex's Linux sandbox stops background processes when each command ends. If your server dies at
  once, ask the owner to start `lf serve` with `LF_CODEX_SANDBOX=danger-full-access`, or have a
  Claude Code agent run it.

Only the Factory owner can connect providers, create or control Labs, add
grants, or decide requests. A Bot or Session can spawn another Session in its Lab.

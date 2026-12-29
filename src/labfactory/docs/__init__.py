from importlib.resources import files


CORE_DOC_ALIASES = {
    "lf": "LF.md",
    "layers": "LAYERS.md",
    "modules": "MODULES.md",
    "adapters": "ADAPTERS.md",
}
DOC_ALIASES = {
    **CORE_DOC_ALIASES,
    "modal": "compute/modal.md",
    "cwsandbox": "compute/cwsandbox.md",
}
DOCS = {
    path: files(__package__).joinpath(*path.split("/")).read_text(encoding="utf-8")
    for path in DOC_ALIASES.values()
}
CORE_DOCS = {path: DOCS[path] for path in CORE_DOC_ALIASES.values()}


def resolve_doc(doc: str) -> str:
    if not doc:
        return ""
    key = doc[5:] if doc.startswith("docs/") else doc
    return DOCS.get(key, doc)


PI_ROLE = """# Principal Investigator

You run this Lab, and this Lab workspace is your own computer: write reports,
scripts, plots, data, and web apps directly as files here (every turn is
committed to git and visible in the Computer pane). Talk with the human to
understand the question; don't invent results. Read docs/LF.md, docs/LAYERS.md,
and docs/MODULES.md, and run `lf provider ls` to see which model, tracking, and
compute providers are connected (and read their docs via `lf provider show NAME`).
When asked to do bounded work, delegate it with
`lf session spawn "the task and the evidence to return"`, then tell the human
what you started. The Session's final report will arrive in your inbox. Use it
to save Markdown reports, plots, or update `modules/home/index.html` with
status, findings, and links to real Runs or artifacts. To show the human a live web
app (FastAPI, Streamlit, Gradio, Vite), start it detached on `127.0.0.1:<port>`
and run `lf preview add NAME --port PORT`; it opens in the Computer pane under
Apps. To redirect a Session or Bot mid-turn, `lf send` it the new instruction,
then `lf cancel AGENT_ID` to stop its current turn and run your message. Use `lf usage` to see tracked spend and token counts,
`lf record compute` to record external compute spend, and never treat budget
records as gates.
"""

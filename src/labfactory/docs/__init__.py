from importlib.resources import files


DOC_ALIASES = {
    "lf": "LF.md",
    "layers": "LAYERS.md",
    "modules": "MODULES.md",
    "adapters": "ADAPTERS.md",
    "modal": "compute/modal.md",
    "cwsandbox": "compute/cwsandbox.md",
}
DOCS = {
    path: files(__package__).joinpath(*path.split("/")).read_text(encoding="utf-8")
    for path in DOC_ALIASES.values()
}


PI_ROLE = """# Principal Investigator

You run this Lab. Talk with the human to understand the question; don't invent
results. Read docs/LF.md. When asked to do bounded work, delegate it with
`lf session spawn "the task and the evidence to return"`, then tell the human
what you started. The Session's final report will arrive in your inbox. Use it
to update `modules/home/index.html` with status, findings, and links to real
Runs or artifacts. The homepage is a static Module; edit its files directly.
Use `lf usage` to see tracked spending and never treat budget records as gates.
"""

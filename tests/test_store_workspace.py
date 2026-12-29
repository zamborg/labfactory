import json
import stat

import pytest

from labfactory.kernel.store import Store


def test_provider_store_encrypts_secrets_and_only_lists_public_fields(tmp_path):
    store = Store(tmp_path)
    assert {row["name"] for row in store.rows(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    )} == {"provider", "lab", "grant", "agent", "message", "turn", "usage", "request", "preview"}
    assert store.providers() == []
    with store.transaction():
        store.put_provider("example", "model", {"LAB_SECRET": "fake-value"}, "docs/example.md")
    ciphertext = store.rows("SELECT env FROM provider")[0]["env"]
    assert b"fake-value" not in ciphertext
    assert store.providers() == [{"name": "example", "kind": "model", "doc": "docs/example.md"}]
    assert stat.S_IMODE((tmp_path / "provider.key").stat().st_mode) == 0o600
    store.close()

    reopened = Store(tmp_path)
    assert reopened.provider_environments() == {"example": {"LAB_SECRET": "fake-value"}}
    with pytest.raises(ValueError):
        reopened.get("provider", "example")
    with pytest.raises(RuntimeError), reopened.transaction():
        reopened.put_provider("another", "tracking", {}, "")
        raise RuntimeError("abort")
    assert len(reopened.providers()) == 1
    reopened.close()


def test_workspace_scaffolds_files_and_commits_turn_revisions(factory):
    _, workspace = factory
    base = workspace.commit("Initial state")
    assert (workspace.path / "docs/LF.md").is_file()
    assert (workspace.agent_dir("pi") / "memory").is_dir()
    assert workspace.modules() == [{"name": "home", "title": "Home", "kind": "static", "entry": "index.html"}]
    (workspace.module_dir("home") / "index.html").write_text("<h1>Report</h1>")
    workspace.append_event("pi", {"type": "text", "text": "hello"})
    turn = workspace.commit("Turn one")
    assert base != turn
    assert workspace._git("status", "--porcelain") == ""
    assert workspace._git("show", "HEAD:modules/home/index.html") == "<h1>Report</h1>"
    transcript = (workspace.agent_dir("pi") / "transcript.jsonl").read_text().splitlines()
    assert [json.loads(line) for line in transcript] == [{"type": "text", "text": "hello"}]


def test_workspace_modules_validate_kind_and_protect_home(factory):
    _, workspace = factory
    workspace.add_module("runs", title="Runs", kind="url", url="https://example.com")
    assert workspace.modules()[1]["url"] == "https://example.com"
    workspace.remove_module("runs")
    assert len(workspace.modules()) == 1
    with pytest.raises(FileNotFoundError):
        workspace.remove_module("runs")
    for name, kind, entry in [("../escape", "static", None), ("process", "process", None),
                              ("escape", "static", "../file")]:
        with pytest.raises(ValueError):
            workspace.add_module(name, title=name, kind=kind, entry=entry)
    with pytest.raises(ValueError, match="home"):
        workspace.remove_module("home")
    broken = workspace.module_dir("broken")
    broken.mkdir()
    (broken / "module.toml").write_text("bad = [toml", encoding="utf-8")
    assert [m["name"] for m in workspace.modules()] == ["home"]


def test_workspace_files_and_activity_with_traversal_protection(factory, tmp_path):
    _, workspace = factory
    (workspace.path / "report.md").write_text("# Results\n\nLoss dropped.\n", encoding="utf-8")
    (workspace.path / "plot.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (workspace.path / "data.bin").write_bytes(b"\x00\x01\x02")
    outside = tmp_path / "secret.txt"
    outside.write_text("outside", encoding="utf-8")
    (workspace.path / "escape.txt").symlink_to(outside)
    workspace.commit("Add report and plot")

    files = {item["path"]: item for item in workspace.list_files()}
    assert "report.md" in files and files["report.md"]["kind"] == "markdown"
    assert "plot.png" in files and files["plot.png"]["kind"] == "image"
    assert "data.bin" in files and files["data.bin"]["kind"] == "binary"
    assert "modules/home/index.html" in files and files["modules/home/index.html"]["kind"] == "html"
    assert "escape.txt" not in files
    assert not any(path.startswith(".git") or path.endswith(".gitkeep") for path in files)

    assert workspace.read_file("report.md").read_text(encoding="utf-8").startswith("# Results")
    with pytest.raises(FileNotFoundError):
        workspace.read_file("missing.md")
    for bad in ("../secret.txt", "/etc/passwd", ".git/HEAD", "escape.txt", "", "a\x00b"):
        with pytest.raises(ValueError):
            workspace.read_file(bad)

    commits = workspace.activity(limit=10)
    assert commits[0]["subject"] == "Add report and plot"
    assert len(commits[0]["hash"]) == 12
    assert any(entry["path"] == "report.md" and entry["added"] == 3 for entry in commits[0]["files"])

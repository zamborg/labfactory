import json
import os
import shutil
import socket
import stat
import sys
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest
import uvicorn
from click.testing import CliRunner
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from labfactory.adapters.harness import Command, Turn
from labfactory.adapters.runner import TmuxRunner
from labfactory.api import create_app
from labfactory.cli import main
from labfactory.kernel.workspace import Workspace


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def api(tmp_path):
    app = create_app(tmp_path, schedule=False)
    with TestClient(app) as client:
        yield client, app, bearer((tmp_path / "factory.token").read_text().strip())


def make_lab(client, headers, name="Bench Lab"):
    response = client.post("/v1/labs", json={"name": name, "tokens": 5, "compute": 1}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def test_web_root_serves_local_ui_and_docs_use_packaged_modules_guide(tmp_path):
    app = create_app(tmp_path, schedule=False)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        token = (tmp_path / "factory.token").read_text().strip()
        result = client.get("/")
        assert result.status_code == 200
        assert result.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in result.headers["content-security-policy"]
        assert f'<meta name="lf-token" content="{token}">' in result.text
        assert '<title>Lab Factory</title>' in result.text
        assert client.get("/", headers={"Host": "example.com"}).status_code == 403
        assert client.get("/", headers={"Origin": "null"}).status_code == 403
        lab = make_lab(client, bearer(token))
        directory = Path(lab["workspace_path"]) / "docs"
        cli = CliRunner()
        human = cli.invoke(main, ["docs", "modules"])
        assert human.exit_code == 0
        assert "# Modules" in human.output
        assert human.output == (directory / "MODULES.md").read_text()
        output = cli.invoke(main, ["docs", "modules", "--json"])
        assert json.loads(output.output) == {"topic": "modules", "text": human.output}


def test_provider_metadata_never_returns_values_and_factory_token_persists(tmp_path):
    key = tmp_path / "factory.token"
    app = create_app(tmp_path, schedule=False)
    with TestClient(app) as client:
        token = key.read_text().strip()
        assert stat.S_IMODE(key.stat().st_mode) == 0o600
        assert client.get("/v1/providers").status_code == 401
        assert client.get("/v1/providers", headers=bearer("wrong")).status_code == 401
        headers = bearer(token)
        assert client.get("/v1/providers", headers=headers).json() == []
        prices = {"demo": {"input_tokens": 2.5}}
        put = client.put("/v1/providers/sample", headers=headers, json={
            "kind": "model", "doc": "docs/compute/modal.md", "prices": prices, "env": {"MODEL_KEY": "synthetic-test-value"}
        })
        assert put.json()["name"] == "sample"
        assert put.json()["doc"] == "docs/compute/modal.md"
        assert "Modal compute connector" in put.json()["doc_content"]
        assert put.json()["prices"] == prices
        assert put.json()["env_keys"] == ["MODEL_KEY"]
        listing = client.get("/v1/providers", headers=headers)
        assert "synthetic-test-value" not in listing.text
        bad = client.put("/v1/providers/sample", headers=headers, json={
            "kind": "model", "env": {"INVALID-NAME": "synthetic-test-value"}
        })
        assert bad.status_code == 422
        assert "synthetic-test-value" not in bad.text
    with TestClient(create_app(tmp_path, schedule=False)) as client:
        assert key.read_text().strip() == token
        assert client.get("/v1/providers", headers=bearer(token)).status_code == 200


def test_scoped_tokens_work_with_own_lab_and_cannot_write_factory_resources(api):
    client, app, factory = api
    one, two = [make_lab(client, factory, name) for name in ("First", "Second")]
    lab1, lab2, pi1, pi2 = one["id"], two["id"], one["pi_agent_id"], two["pi_agent_id"]
    path1, path2 = f"/v1/labs/{lab1}", f"/v1/labs/{lab2}"
    agent = bearer(app.state.tokens.issue_agent(lab1, pi1))

    assert client.get(path1, headers=agent).json()["name"] == "First"
    assert client.get("/v1/providers", headers=agent).status_code == 200
    assert client.get(path1 + "/usage", headers=agent).json() == {
        "rows": [], "totals": {"tokens": 0, "compute": 0},
        "tokens": {"input": 0, "output": 0, "total": 0},
        "by_agent": {pi1: {"tokens": 0, "compute": 0}},
        "tokens_by_agent": {pi1: {"input": 0, "output": 0, "total": 0}},
        "budget": {"tokens": 5, "compute": 1},
    }
    own_request = client.post(path1 + "/requests", headers=agent, json={
        "kind": "compute", "amount": 2, "reason": "Batch evaluation",
    }).json()
    other_request = client.post(path2 + "/requests", headers=factory, json={
        "kind": "tokens", "amount": 8, "reason": "Longer evaluation",
    }).json()
    assert [row["id"] for row in client.get("/v1/requests", headers=agent).json()] == [own_request["id"]]
    assert len(client.get("/v1/requests", headers=factory).json()) == 2

    violations = [
        ("GET", "/v1/labs", None),
        ("GET", path2, None),
        ("GET", path2 + "/grants", None),
        ("GET", path2 + "/usage", None),
        ("GET", path2 + "/agents", None),
        ("GET", path2 + "/modules", None),
        ("GET", path2 + "/files", None),
        ("GET", path2 + "/files/docs/LF.md", None),
        ("GET", path2 + "/activity", None),
        ("GET", path2 + "/previews", None),
        ("POST", path2 + "/previews", {"name": "app", "port": 9000}),
        ("DELETE", path2 + "/previews/app", None),
        ("GET", path2 + "/previews/app/", None),
        ("POST", f"/v1/agents/{pi2}/cancel", None),
        ("GET", f"/v1/agents/{pi2}/events", None),
        ("GET", f"/labs/{lab2}/m/home/", None),
        ("POST", f"/v1/agents/{pi2}/messages", {"body": "out of scope"}),
        ("POST", f"/v1/agents/{pi2}/close", None),
        ("POST", path2 + "/agents", {"kind": "session", "task": "wrong lab"}),
        ("POST", "/v1/labs", {"name": "wrong scope"}),
        ("PATCH", path1, {"state": "paused"}),
        ("PATCH", path1, {"state": "stopped"}),
        ("PATCH", path1, {"state": "active"}),
        ("PUT", "/v1/providers/sample", {"kind": "model"}),
        ("POST", path1 + "/grants", {"envelope": "compute", "amount_usd": 2}),
        ("POST", "/v1/requests/" + own_request["id"] + "/decision", {"status": "approved"}),
    ]
    for method, path, payload in violations:
        assert client.request(method, path, headers=agent, json=payload).status_code == 403, (method, path)

    approval = client.post("/v1/requests/" + own_request["id"] + "/decision",
                           headers=factory, json={"status": "approved", "note": "Go ahead."})
    assert approval.json()["status"] == "approved"
    grants = client.get(path1 + "/grants", headers=agent).json()
    assert grants["budget"] == {"tokens": 5, "compute": 3}
    assert grants["grants"][-1]["request_id"] == own_request["id"]
    assert client.post("/v1/requests/" + own_request["id"] + "/decision",
                       headers=factory, json={"status": "approved"}).status_code == 409
    assert client.post("/v1/requests/" + other_request["id"] + "/decision",
                       headers=factory, json={"status": "denied"}).json()["status"] == "denied"
    with TestClient(create_app(app.state.store.data_dir, schedule=False)) as inspector:
        rows = inspector.portal.call(inspector.app.state.store.rows,
                                     'SELECT "from", body FROM message WHERE to_agent_id = ?', (pi1,))
    assert rows == [{"from": "system", "body": "Your compute request for $2 was approved. Go ahead."}]


def test_workspace_static_modules_transcripts_and_messages(api, tmp_path):
    client, app, factory = api
    lab = make_lab(client, factory)
    lab_id, pi = lab["id"], lab["pi_agent_id"]
    workspace = Workspace(lab["workspace_path"])
    lab_path = f"/v1/labs/{lab_id}"
    events = f"/v1/agents/{pi}/events"
    assert set(path.name for path in (workspace.path / "docs").iterdir()) == {
        "LF.md", "LAYERS.md", "MODULES.md", "ADAPTERS.md",
    }
    assert "docs/LAYERS.md" in (workspace.agent_dir(pi) / "BOT.md").read_text()
    assert "docs/MODULES.md" in (workspace.agent_dir(pi) / "BOT.md").read_text()
    assert "lf provider ls" in (workspace.agent_dir(pi) / "BOT.md").read_text()
    assert "lf session spawn" in (workspace.agent_dir(pi) / "BOT.md").read_text()
    assert "modules/home/index.html" in (workspace.agent_dir(pi) / "BOT.md").read_text()
    assert workspace._git("status", "--porcelain") == ""

    assert client.get(events, headers=factory).json() == []
    workspace.append_event(pi, {"type": "text", "text": "Evidence"})
    assert client.get(events, headers=factory).json() == [{"type": "text", "text": "Evidence"}]
    inbox = f"/v1/agents/{pi}/messages"
    assert client.post(inbox, headers=factory, json={"body": "Hi", "deliver_at": 0}).json()["deliver_at"] == 0
    assert [m["body"] for m in client.get(inbox, headers=factory).json()] == ["Hi"]
    assert client.post(inbox, headers=factory, json={
        "body": "Hi", "deliver_at": 0, "delay_seconds": 1
    }).status_code == 422

    modules = lab_path + "/modules"
    listing = client.get(modules, headers=factory)
    assert listing.json()[0]["name"] == "home"
    assert isinstance(listing.json()[0]["revision"], int)
    frame_token = listing.headers["x-lf-module-token"]
    static = f"/labs/{lab_id}/m/home/"
    frame = client.get(static)
    assert frame.status_code == 200
    assert "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox;" in frame.headers["content-security-policy"]
    read = client.get(lab_path + "/usage", headers={**bearer(frame_token), "Origin": "null"})
    assert read.status_code == 200
    assert read.headers["access-control-allow-origin"] == "null"
    assert client.get(lab_path).status_code == 200
    assert client.post(inbox, json={"body": "Module cannot write"}).status_code == 403
    assert client.delete(modules + "/home", headers=factory).status_code == 422
    created = client.post(modules, headers=factory, json={"name": "report", "kind": "static", "entry": "site.html"})
    assert created.status_code == 201
    assert client.get(f"/labs/{lab_id}/m/report/").status_code == 200
    assert client.get(f"/labs/{lab_id}/m/report/site.html").status_code == 200
    private = tmp_path / "outside.txt"
    private.write_text("not a module file")
    (workspace.module_dir("report") / "outside.txt").symlink_to(private)
    assert client.get(f"/labs/{lab_id}/m/report/outside.txt").status_code == 404
    assert client.delete(modules + "/report", headers=factory).json() == {"name": "report", "removed": True}
    assert client.get(f"/labs/{lab_id}/m/report/").status_code == 404
    broken = workspace.module_dir("broken")
    broken.mkdir()
    (broken / "module.toml").write_text("not valid = [toml", encoding="utf-8")
    assert [m["name"] for m in client.get(modules, headers=factory).json()] == ["home"]
    (broken / "module.toml").unlink()
    broken.rmdir()

    assert client.post(f"/v1/agents/{pi}/close", headers=factory).status_code == 409
    assert client.get(f"/v1/agents/{pi}", headers=factory).json()["state"] == "idle"
    bot = client.post(lab_path + "/agents", headers=factory, json={"kind": "bot", "name": "Bot"}).json()["id"]
    workspace.append_event(bot, {"type": "text", "text": "Evidence"})
    events, inbox = f"/v1/agents/{bot}/events", f"/v1/agents/{bot}/messages"
    assert client.post(f"/v1/agents/{bot}/close", headers=factory).json()["state"] == "closed"
    response = client.get(events + "?stream=1", headers=factory)
    assert response.headers["content-type"].startswith("text/event-stream")
    assert 'data: {"type": "text", "text": "Evidence"}' in response.text
    assert client.post(inbox, headers=factory, json={"body": "Closed"}).status_code == 409
    assert client.get(events, headers=bearer(app.state.tokens.issue_agent(lab_id, bot))).status_code == 401


def test_workspace_files_and_activity_endpoints(api, tmp_path):
    client, _, factory = api
    lab = make_lab(client, factory)
    lab_id = lab["id"]
    workspace = Workspace(lab["workspace_path"])
    (workspace.path / "notes.md").write_text("# Lab notes\n", encoding="utf-8")
    (workspace.path / "chart.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8")
    (workspace.path / "page.html").write_text("<h1>Preview</h1>", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("nope", encoding="utf-8")
    (workspace.path / "escape.txt").symlink_to(outside)
    workspace.commit("Add notes and chart")

    listing = client.get(f"/v1/labs/{lab_id}/files", headers=factory)
    assert listing.status_code == 200
    paths = {item["path"] for item in listing.json()}
    assert {"notes.md", "chart.svg", "page.html", "modules/home/index.html"} <= paths
    assert "escape.txt" not in paths

    md = client.get(f"/v1/labs/{lab_id}/files/notes.md", headers=factory)
    assert md.status_code == 200
    assert md.text == "# Lab notes\n"
    assert md.headers["x-content-type-options"] == "nosniff"
    assert md.headers["cache-control"] == "no-store"

    html = client.get(f"/v1/labs/{lab_id}/files/page.html", headers=factory)
    assert html.status_code == 200
    assert "sandbox allow-scripts" in html.headers["content-security-policy"]

    svg = client.get(f"/v1/labs/{lab_id}/files/chart.svg", headers=factory)
    assert svg.status_code == 200
    assert svg.headers["content-security-policy"] == "sandbox; frame-ancestors 'self'"

    assert client.get(f"/v1/labs/{lab_id}/files/missing.txt", headers=factory).status_code == 404
    assert client.get(f"/v1/labs/{lab_id}/files/escape.txt", headers=factory).status_code == 400
    assert client.get(f"/v1/labs/{lab_id}/files/.git/HEAD", headers=factory).status_code == 400
    assert client.get(f"/v1/labs/{lab_id}/files/%2e%2e/outside.txt", headers=factory).status_code == 400

    activity = client.get(f"/v1/labs/{lab_id}/activity?limit=5", headers=factory)
    assert activity.status_code == 200
    commits = activity.json()
    assert commits[0]["subject"] == "Add notes and chart"
    assert any(f["path"] == "notes.md" for f in commits[0]["files"])


@pytest.fixture
def live_api(tmp_path, monkeypatch):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    app = create_app(tmp_path, api_url=url, schedule=False)
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        monkeypatch.setenv("LF_API_URL", url)
        monkeypatch.setenv("LF_DATA_DIR", str(tmp_path))
        for name in ("LF_TOKEN", "LF_LAB_ID", "LF_AGENT_ID"):
            monkeypatch.delenv(name, raising=False)
        yield app
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
        assert not thread.is_alive()


def test_cli_commands_against_live_server(live_api, monkeypatch):
    cli = CliRunner()

    def run(*args, as_json=True):
        result = cli.invoke(main, [*args, *(["--json"] if as_json else [])])
        assert result.exit_code == 0, (result.output, result.exception)
        return json.loads(result.output) if as_json else result.output

    assert "Modal compute connector" in run("docs", "modal", as_json=False)
    assert "CoreWeave Sandbox compute connector" in run("docs", "cwsandbox", as_json=False)
    assert "Lab Factory Layers" in run("docs", "layers", as_json=False)
    assert run("docs", "lf")["topic"] == "lf"
    assert run("lab", "ls") == []
    lab = run("lab", "create", "CLI Lab", "--tokens", "7", "--harness", "codex")
    lab_id, pi = lab["id"], lab["pi_agent_id"]
    assert "CLI Lab" in run("lab", "ls", as_json=False)
    assert run("lab", "show", lab_id)["id"] == lab_id
    assert run("lab", "pause", lab_id)["state"] == "paused"
    assert run("lab", "resume", lab_id)["state"] == "active"
    assert run("lab", "fund", "tokens", "4", "--lab", lab_id)["amount_usd"] == 4
    assert run("budget", "show", lab_id)["budget"]["tokens"] == 11
    assert run("provider", "ls") == []
    monkeypatch.setenv("DEMO_KEY", "test-value")
    assert run("provider", "connect", "example", "--kind", "model", "--env", "DEMO_KEY")["env_keys"] == ["DEMO_KEY"]
    assert run("provider", "connect", "modal", "--kind", "compute", "--doc", "docs/compute/modal.md")["name"] == "modal"
    assert "test-value" not in run("provider", "show", "example", as_json=False)
    assert run("send", pi, "Hello from CLI")["body"] == "Hello from CLI"
    assert [m["body"] for m in run("inbox", pi)] == ["Hello from CLI"]
    assert run("logs", pi) == []

    monkeypatch.setenv("LF_TOKEN", live_api.state.tokens.issue_agent(lab_id, pi))
    monkeypatch.setenv("LF_LAB_ID", lab_id)
    monkeypatch.setenv("LF_AGENT_ID", pi)
    assert run("show")["name"] == "PI"
    assert len(run("ls")) == 1
    assert run("bot", "spawn", "Researcher", "--role", "Find references.")["parent_id"] == pi
    session = run("session", "spawn", "run a baseline")
    assert session["parent_id"] == pi and session["lab_id"] == lab_id and session["harness"] == "codex"
    workspace = Path(lab["workspace_path"])
    codex = live_api.state.harnesses["codex"]
    for resume_id in (None, "thread-id"):
        argv = codex.command(Turn("Run", workspace, workspace / "BOT.md", resume_id)).argv
        assert "--full-auto" not in argv
        assert "sandbox_workspace_write.network_access=true" in argv
    monkeypatch.setenv("LF_TOKEN", live_api.state.tokens.issue_agent(lab_id, session["id"]))
    monkeypatch.setenv("LF_AGENT_ID", session["id"])
    child = run("session", "spawn", "check a comparison")
    assert child["parent_id"] == session["id"]
    assert run("wake", "--in", "30m")["deliver_at"] >= time.time() + 1795
    assert run("usage")["budget"]["tokens"] == 11
    recorded = run("record", "compute", "modal", "1.25")
    assert recorded["totals"]["compute"] == 1.25
    assert run("usage")["totals"]["compute"] == 1.25
    assert run("module", "ls")[0]["name"] == "home"
    assert run("module", "add", "links", "--kind", "url", "--source", "https://example.com")["name"] == "links"
    assert run("module", "rm", "links")["removed"]
    listed_files = run("files", "ls")
    assert any(item["path"] == "docs/LF.md" for item in listed_files)
    assert "# Lab Factory CLI" in run("files", "cat", "docs/LF.md", as_json=False)
    assert run("files", "cat", "docs/LF.md")["path"] == "docs/LF.md"
    added = run("preview", "add", "dashboard", "--port", "9")
    assert (added["name"], added["port"], added["live"], added["agent_id"]) == ("dashboard", 9, False, session["id"])
    assert run("preview", "add", "dashboard", "--port", "10", "--keep-prefix")["keep_prefix"] is True
    assert [(item["name"], item["port"]) for item in run("preview", "ls")] == [("dashboard", 10)]
    assert run("preview", "rm", "dashboard")["removed"]
    assert cli.invoke(main, ["preview", "rm", "dashboard"]).exit_code == 1
    assert cli.invoke(main, ["preview", "add", "bad", "--port", "70000"]).exit_code == 2
    idle = cli.invoke(main, ["cancel", pi])
    assert idle.exit_code == 1 and "not running a turn" in idle.output
    commits = run("activity")
    assert commits and commits[0]["subject"] == "Initialize Lab workspace"
    requested = run("request", "budget", "compute", "3", "--reason", "Another batch")
    assert run("request", "ls")[0]["id"] == requested["id"]
    denied = run("request", "budget", "compute", "5", "--reason", "Larger batch")
    out = cli.invoke(main, ["request", "approve", requested["id"]])
    assert out.exit_code == 1 and "HTTP 403" in out.output
    assert run("close", child["id"])["state"] == "closed"

    monkeypatch.delenv("LF_TOKEN")
    assert run("request", "approve", requested["id"])["status"] == "approved"
    assert run("request", "deny", denied["id"])["status"] == "denied"
    assert run("lab", "stop")["state"] == "stopped"


def test_background_scheduler_passes_scoped_cli_environment(tmp_path):
    class Harness:
        def command(self, turn):
            return Command(("synthetic",))

        def parse(self, line):
            return [{"type": "text", "text": line}]

    class Runner:
        async def open(self, agent):
            return agent

        async def run(self, shell, argv, *, env):
            self.env = env
            yield "Test PI response"
            yield 0

        async def alive(self, shell):
            return True

        async def close(self, shell):
            pass

    runner = Runner()
    api_url = "http://127.0.0.1:56789"
    app = create_app(tmp_path, runner=runner, harnesses={"claude": Harness()}, api_url=api_url)
    with TestClient(app) as client:
        factory = bearer((tmp_path / "factory.token").read_text().strip())
        lab = make_lab(client, factory)
        pi = lab["pi_agent_id"]
        assert client.post(f"/v1/agents/{pi}/messages", headers=factory, json={"body": "Hello"}).status_code == 201
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            events = client.get(f"/v1/agents/{pi}/events", headers=factory).json()
            if any(event["type"] == "text" for event in events):
                break
            time.sleep(0.02)
        else:
            pytest.fail("No scheduler response")
        assert runner.env["LF_LAB_ID"] == lab["id"]
        assert runner.env["LF_AGENT_ID"] == pi
        assert runner.env["LF_API_URL"] == api_url
        assert str(Path(sys.executable).parent) in runner.env["PATH"].split(os.pathsep)
        scope = app.state.tokens.read(runner.env["LF_TOKEN"])
        assert (scope.kind, scope.lab_id, scope.agent_id) == ("lab", lab["id"], pi)


def test_event_stream_resumes_and_snapshot_folds_deltas(api):
    client, _, factory = api
    lab = make_lab(client, factory)
    bot = client.post(f"/v1/labs/{lab['id']}/agents", headers=factory, json={"kind": "bot", "name": "Bot"}).json()["id"]
    workspace = Workspace(lab["workspace_path"])
    events = [
        {"type": "delta", "text": "Hel", "turn_id": "1"}, {"type": "delta", "text": "lo", "turn_id": "1"},
        {"type": "text", "text": "Hello", "turn_id": "1"},
        {"type": "delta", "text": "Wor", "turn_id": "1"}, {"type": "delta", "text": "ld", "turn_id": "1"},
    ]
    for event in events:
        workspace.append_event(bot, event)
    path = f"/v1/agents/{bot}/events"
    assert client.get(path, headers=factory).json() == [events[2], {"type": "delta", "text": "World", "turn_id": "1"}]

    client.post(f"/v1/agents/{bot}/close", headers=factory)  # so that the stream ends

    def stream(query="", **headers):
        text = client.get(path + "?stream=true" + query, headers={**factory, **headers}).text
        assert 'event: agent\ndata: {"state": "closed"}' in text
        frames = [frame.split("\n") for frame in text.split("\n\n") if frame.startswith("id: ")]
        return [(frame[0][4:], json.loads(frame[1][6:])) for frame in frames]

    sent = stream()
    assert [event for _, event in sent] == events
    assert stream(f"&after={sent[1][0]}") == stream(**{"Last-Event-ID": sent[1][0]}) == sent[2:]
    assert client.get(path + "?stream=true&after=3", headers=factory).status_code == 400


@pytest.fixture
def web_app():
    """A small app on a loopback port that reports what it received."""
    app = FastAPI()

    @app.get("/redirect")
    def redirect():
        return RedirectResponse("/landing?x=1")

    @app.websocket("/socket")
    async def echo(socket: WebSocket):
        await socket.accept()
        await socket.send_json({"origin": socket.headers["origin"], "said": await socket.receive_text()})
        await socket.close()

    @app.api_route("/{path:path}", methods=["GET", "POST"])
    async def inspect(path: str, request: Request):
        return JSONResponse(
            {"path": path, "query": request.url.query, "headers": dict(request.headers),
             "body": (await request.body()).decode()},
            headers={"Set-Cookie": "app=1", "X-Frame-Options": "DENY", "X-App": "yes"},
        )

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    yield sock.getsockname()[1]
    server.should_exit = True
    thread.join(timeout=10)
    sock.close()


def test_preview_registry_and_proxy(api, web_app):
    client, app, factory = api
    lab_id = make_lab(client, factory)["id"]
    path = f"/v1/labs/{lab_id}/previews"

    def add(**body):
        return client.post(path, headers=factory, json=body)

    for bad in ({"port": 0}, {"port": 65536}, {"port": "80"}, {"port": 8765}, {"port": 9000, "host": "example.com"},
                {"port": 9000, "name": "../x"}):
        assert add(**{"name": "app", **bad}).status_code == 422, bad
    created = add(name="app", port=web_app)
    assert created.status_code == 201 and created.json()["live"] is True
    url = created.json()["url"]
    assert [item["url"] for item in client.get(path, headers=factory).json()] == [url]

    client.cookies.clear()
    page = client.get(url + "a%20b/c?q=1", headers={
        "Authorization": "Bearer secret", "Cookie": "lf_module=secret", "Origin": "null",
    })
    seen = page.json()
    assert (seen["path"], seen["query"]) == ("a b/c", "q=1")
    assert "secret" not in page.text
    assert seen["headers"]["host"] == f"127.0.0.1:{web_app}"
    assert seen["headers"]["origin"] == f"http://127.0.0.1:{web_app}"
    assert seen["headers"]["x-forwarded-prefix"] == url.rstrip("/")
    assert page.headers["x-app"] == "yes"
    assert "set-cookie" not in page.headers and "x-frame-options" not in page.headers
    assert page.headers["content-security-policy"].startswith("sandbox ")
    assert "allow-same-origin" not in page.headers["content-security-policy"]
    assert page.headers["access-control-allow-origin"] == "null"
    assert client.post(url + "save", content="hello").json()["body"] == "hello"
    preflight = client.options(url + "save", headers={"Origin": "null", "Access-Control-Request-Method": "POST"})
    assert preflight.status_code == 204 and preflight.headers["access-control-allow-methods"] == "POST"
    moved = client.get(url + "redirect", follow_redirects=False)
    assert moved.headers["location"] == url + "landing?x=1"
    with client.websocket_connect(url + "socket") as connection:
        connection.send_text("hi")
        assert connection.receive_json() == {"origin": f"http://127.0.0.1:{web_app}", "said": "hi"}

    assert client.get(f"{path}/app/").status_code == 401
    assert client.get(f"{path}/app/~{'0' * 32}/").status_code == 401
    assert client.get(f"{path}/app/plain", headers=factory).json()["path"] == "plain"
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(f"{path}/app/~wrong/socket"):
            pass

    assert add(name="app", port=web_app, keep_prefix=True).json()["url"] == url
    assert client.get(url + "x").json()["path"] == url.lstrip("/") + "x"

    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        assert add(name="off", port=unused.getsockname()[1]).json()["live"] is False
        off = next(item for item in client.get(path, headers=factory).json() if item["name"] == "off")
        assert client.get(off["url"]).status_code == 502
        assert "offline" in client.get(off["url"], headers={"Accept": "text/html"}).text
    assert client.delete(f"{path}/app", headers=factory).json() == {"name": "app", "removed": True}
    assert client.get(url).status_code == 401


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
def test_cancel_endpoint_stops_a_live_tmux_turn(tmp_path):
    class Harness:
        def command(self, turn):
            return Command(("bash", "-c", "echo started; sleep 60") if "slow" in turn.prompt else ("echo", "quick"))

        def parse(self, line):
            return [{"type": "text", "text": line}]

    runner = TmuxRunner(socket_name=f"lf-test-{uuid4().hex}", poll_interval=0.01)
    app = create_app(tmp_path, runner=runner, harnesses={"claude": Harness()})
    with TestClient(app) as client:
        factory = bearer((tmp_path / "factory.token").read_text().strip())
        agent = f"/v1/agents/{make_lab(client, factory)['pi_agent_id']}"

        def wait_for(text):
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                events = client.get(agent + "/events", headers=factory).json()
                if any(event.get("text") == text and event["type"] == "text" for event in events):
                    return events
                time.sleep(0.02)
            pytest.fail(f"No {text!r} event")

        client.post(agent + "/messages", headers=factory, json={"body": "slow"})
        wait_for("started")
        assert client.get(agent, headers=factory).json()["state"] == "running"
        client.post(agent + "/messages", headers=factory, json={"body": "next"})
        assert client.post(agent + "/cancel", headers=factory).status_code == 200
        events = wait_for("quick")
        assert {"type": "canceled", "by": "human"}.items() <= next(e for e in events if e["type"] == "canceled").items()
        assert not any(event["type"] == "error" for event in events)

import asyncio
import hmac
import json
import shutil
import time
import tomllib
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, WebSocket
from fastapi.responses import FileResponse, StreamingResponse

from labfactory import routes
from labfactory.api.auth import MODULE_COOKIE
from labfactory.api import previews
from labfactory.api.models import (
    AgentCreate, ComputeUsageCreate, GrantCreate, LabCreate, LabPatch, MessageCreate, ModuleCreate, PreviewCreate,
    ProviderWrite, RequestCreate, RequestDecision, timestamp,
)
from labfactory.docs import PI_ROLE, resolve_doc
from labfactory.kernel.workspace import Workspace


api = APIRouter()
module_pages = APIRouter()


async def authenticate(request: Request):
    authorization = request.headers.get("authorization")
    if authorization is not None:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer":
            token = ""
    else:
        token = request.cookies.get(MODULE_COOKIE, "")
    scope = request.app.state.tokens.read(token)
    if scope.kind == "module" and request.method != "GET":
        raise HTTPException(403, "Module access is read-only")
    if scope.kind == "lab":
        agent = request.app.state.store.get("agent", scope.agent_id)
        if agent is None or agent["lab_id"] != scope.lab_id or agent["state"] == "closed":
            raise HTTPException(401, "Agent token is no longer active")
    return scope


async def factory_scope(scope=Depends(authenticate)):
    scope.require_factory()
    return scope


async def store(request: Request):
    return request.app.state.store


def _row(db, table, row_id):
    if (row := db.get(table, row_id)) is None:
        raise HTTPException(404, f"{table.capitalize()} not found")
    return row


def _lab(db, scope, lab_id):
    scope.require_lab(lab_id)
    return _row(db, "lab", lab_id)


def _agent(db, scope, agent_id):
    agent = _row(db, "agent", agent_id)
    scope.require_lab(agent["lab_id"])
    return agent


def _harness(request, name):
    if name not in request.app.state.harnesses:
        raise HTTPException(422, "Unknown harness")
    return name


def _grant(db, lab_id, envelope, amount_usd, starts_at, rate_usd_per_day=None, request_id=None):
    row = dict(id=uuid4().hex, lab_id=lab_id, envelope=envelope, amount_usd=amount_usd,
               starts_at=starts_at, rate_usd_per_day=rate_usd_per_day, request_id=request_id)
    db.insert("grant", **row)
    return row


def _message(db, agent_id, sender, body, at):
    row = dict(id=uuid4().hex, to_agent_id=agent_id, body=body, deliver_at=at, turn_id=None)
    row["from"] = sender
    db.insert("message", **row)
    return row


def _provider_data(db):
    env = db.provider_environments()
    prices = {row["name"]: json.loads(row["price_table"])
              for row in db.rows("SELECT name, price_table FROM provider")}
    return [
        {
            **provider,
            "doc_content": resolve_doc(provider.get("doc") or ""),
            "prices": prices[provider["name"]],
            "env_keys": sorted(env[provider["name"]]),
        }
        for provider in db.providers()
    ]


@api.get(routes.PROVIDERS, dependencies=[Depends(authenticate)])
async def list_providers(db=Depends(store)):
    return _provider_data(db)


@api.put(routes.PROVIDER, dependencies=[Depends(factory_scope)])
async def put_provider(name: str, payload: ProviderWrite, db=Depends(store)):
    with db.transaction():
        db.put_provider(name, payload.kind, payload.env, payload.doc, payload.prices)
    return next(provider for provider in _provider_data(db) if provider["name"] == name)


@api.get(routes.LABS, dependencies=[Depends(factory_scope)])
async def list_labs(db=Depends(store)):
    return db.rows("SELECT * FROM lab ORDER BY rowid")


@api.post(routes.LABS, status_code=201, dependencies=[Depends(factory_scope)])
async def create_lab(payload: LabCreate, request: Request, db=Depends(store)):
    harness = _harness(request, payload.harness)
    lab_id, pi_id = uuid4().hex, uuid4().hex
    workspace = Workspace(db.data_dir / "labs" / lab_id)
    now = time.time()
    try:
        provider_docs = {
            f"providers/{provider['name']}.md": resolve_doc(provider["doc"])
            for provider in db.providers()
            if provider.get("doc")
        }
        workspace.initialize(docs=provider_docs)
        workspace.create_agent(pi_id, PI_ROLE)
        workspace.commit("Initialize Lab workspace")
        with db.transaction():
            db.insert("lab", id=lab_id, name=payload.name, state="active", pi_agent_id=pi_id,
                      workspace_path=str(workspace.path))
            db.insert("agent", id=pi_id, lab_id=lab_id, kind="bot", parent_id=None, name="PI",
                      harness=harness, state="idle")
            for envelope in ("tokens", "compute"):
                if (amount := getattr(payload, envelope)) is not None:
                    _grant(db, lab_id, envelope, amount, now)
    except Exception:
        shutil.rmtree(workspace.path, ignore_errors=True)
        raise
    return db.get("lab", lab_id)


@api.get(routes.LAB)
async def get_lab(lab_id: str, db=Depends(store), scope=Depends(authenticate)):
    return _lab(db, scope, lab_id)


@api.patch(routes.LAB, dependencies=[Depends(factory_scope)])
async def patch_lab(lab_id: str, payload: LabPatch, request: Request, db=Depends(store)):
    lab = _row(db, "lab", lab_id)
    with db.transaction():
        db.update("lab", lab_id, state=payload.state)
    if payload.state != "active":
        for agent in db.rows("SELECT id FROM agent WHERE lab_id = ? AND state = 'running'", (lab_id,)):
            await request.app.state.scheduler.close_shell(agent["id"])
    return {**lab, "state": payload.state}


@api.get(routes.GRANTS)
async def list_grants(lab_id: str, request: Request, db=Depends(store), scope=Depends(authenticate)):
    _lab(db, scope, lab_id)
    return {
        "grants": db.rows('SELECT * FROM "grant" WHERE lab_id = ? ORDER BY starts_at, rowid', (lab_id,)),
        "budget": request.app.state.tracker.budget(lab_id),
    }


@api.post(routes.GRANTS, status_code=201, dependencies=[Depends(factory_scope)])
async def create_grant(lab_id: str, payload: GrantCreate, db=Depends(store)):
    _row(db, "lab", lab_id)
    starts_at = time.time() if payload.starts_at is None else timestamp(payload.starts_at)
    with db.transaction():
        return _grant(db, lab_id, payload.envelope, payload.amount_usd, starts_at, payload.rate_usd_per_day)


@api.get(routes.LAB_AGENTS)
async def list_agents(lab_id: str, db=Depends(store), scope=Depends(authenticate)):
    _lab(db, scope, lab_id)
    return db.rows("SELECT * FROM agent WHERE lab_id = ? ORDER BY rowid", (lab_id,))


@api.post(routes.LAB_AGENTS, status_code=201)
async def create_agent(lab_id: str, payload: AgentCreate, request: Request, db=Depends(store),
                       scope=Depends(authenticate)):
    lab = _lab(db, scope, lab_id)
    parent = scope.agent_id or lab["pi_agent_id"]
    harness = _harness(request, payload.harness or _row(db, "agent", parent)["harness"])
    agent_id = uuid4().hex
    name = payload.name or payload.task.splitlines()[0][:80] or "Session"
    role = payload.role or (
        "Complete the bounded task in your inbox and return a final report with evidence and links."
        if payload.kind == "session" else "Own your assigned responsibilities in this Lab."
    )
    workspace = Workspace(lab["workspace_path"])
    try:
        workspace.create_agent(agent_id, f"# {name}\n\n{role}\n\nRead docs/LF.md for your available commands.\n")
        with db.transaction():
            db.insert("agent", id=agent_id, lab_id=lab_id, kind=payload.kind, parent_id=parent, name=name,
                      harness=harness, state="idle")
            if payload.task:
                _message(db, agent_id, scope.agent_id or "human", payload.task, time.time())
    except Exception:
        shutil.rmtree(workspace.agent_dir(agent_id), ignore_errors=True)
        raise
    return db.get("agent", agent_id)


@api.get(routes.AGENT)
async def get_agent(agent_id: str, db=Depends(store), scope=Depends(authenticate)):
    return _agent(db, scope, agent_id)


@api.post(routes.AGENT_CLOSE)
async def close_agent(agent_id: str, request: Request, db=Depends(store), scope=Depends(authenticate)):
    agent = _agent(db, scope, agent_id)
    if agent_id == db.get("lab", agent["lab_id"])["pi_agent_id"]:
        raise HTTPException(409, "A Lab's PI cannot be closed; stop the Lab instead")
    with db.transaction():
        db.update("agent", agent_id, state="closed")
    await request.app.state.scheduler.close_shell(agent_id)
    return {**agent, "state": "closed"}


@api.post(routes.AGENT_CANCEL)
async def cancel_turn(agent_id: str, request: Request, db=Depends(store), scope=Depends(authenticate)):
    """Stop the current turn. The agent stays open and its queued messages run next."""
    _agent(db, scope, agent_id)
    if not await request.app.state.scheduler.cancel(agent_id, scope.agent_id or "human"):
        raise HTTPException(409, "Agent is not running a turn")
    return db.get("agent", agent_id)


@api.get(routes.MESSAGES)
async def list_messages(agent_id: str, db=Depends(store), scope=Depends(authenticate)):
    _agent(db, scope, agent_id)
    return db.rows(
        "SELECT * FROM message WHERE to_agent_id = ? AND turn_id IS NULL ORDER BY deliver_at, rowid",
        (agent_id,),
    )


@api.post(routes.MESSAGES, status_code=201)
async def send_message(agent_id: str, payload: MessageCreate, db=Depends(store), scope=Depends(authenticate)):
    agent = _agent(db, scope, agent_id)
    if agent["state"] == "closed":
        raise HTTPException(409, "Agent is closed")
    at = (timestamp(payload.deliver_at) if payload.deliver_at is not None
          else time.time() + (payload.delay_seconds or 0))
    with db.transaction():
        return _message(db, agent_id, scope.agent_id or "human", payload.body, at)


def _read_events(file):
    """Yield (offset after the event, event) for each complete line."""
    while True:
        offset = file.tell()
        line = file.readline()
        if not line.endswith(b"\n"):
            file.seek(offset)
            return
        yield file.tell(), json.loads(line)


def _fold_deltas(events):
    """Merge text fragments, and drop those already replaced by their complete text."""
    folded, partial = [], {}
    for event in events:
        turn = event.get("turn_id")
        if event["type"] == "delta":
            if turn in partial:
                partial[turn]["text"] += event["text"]
                continue
            partial[turn] = event
        elif event["type"] == "text" and turn in partial:
            stale = partial.pop(turn)
            folded = [item for item in folded if item is not stale]
        folded.append(event)
    return folded


@api.get(routes.EVENTS)
async def events(agent_id: str, request: Request, stream: bool = False, after: int = Query(0, ge=0),
                 db=Depends(store), scope=Depends(authenticate)):
    """Read the transcript, or follow it as server-sent events.

    Each streamed event's `id` is a transcript offset; reconnect with it in
    `Last-Event-ID` or `after`. An `agent` event carries the agent's state.
    """
    agent = _agent(db, scope, agent_id)
    lab = _lab(db, scope, agent["lab_id"])
    transcript = Workspace(lab["workspace_path"]).agent_dir(agent_id) / "transcript.jsonl"
    if not stream:
        with transcript.open("rb") as file:
            return _fold_deltas(event for _, event in _read_events(file))
    if (last := request.headers.get("last-event-id", "")).isdecimal():
        after = int(last)
    if after:
        with transcript.open("rb") as file:
            file.seek(after - 1)
            if file.read(1) != b"\n":
                raise HTTPException(400, "Unknown event offset")

    async def follow():
        state, quiet = None, 0
        with transcript.open("rb") as file:
            file.seek(after)
            yield ": connected\n\n"
            while not await request.is_disconnected():
                # Read the state first, so that a closed agent's last events are still sent.
                current = db.get("agent", agent_id)["state"]
                settled = not db.rows("SELECT 1 FROM turn WHERE agent_id = ? AND status = 'running'", (agent_id,))
                frames = [f"id: {offset}\ndata: {json.dumps(event)}\n\n" for offset, event in _read_events(file)]
                if current != state:
                    state = current
                    frames.append(f"event: agent\ndata: {json.dumps({'state': state})}\n\n")
                if frames:
                    quiet = 0
                    yield "".join(frames)
                elif (quiet := quiet + 1) % 75 == 0:
                    yield ": keep-alive\n\n"
                if state == "closed" and settled:
                    return
                await asyncio.sleep(0.2)

    return StreamingResponse(follow(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@api.get(routes.USAGE)
async def usage(lab_id: str, request: Request, db=Depends(store), scope=Depends(authenticate)):
    _lab(db, scope, lab_id)
    tracker = request.app.state.tracker
    agent_ids = [row["id"] for row in db.rows("SELECT id FROM agent WHERE lab_id = ?", (lab_id,))]
    by_agent = {agent_id: tracker.spent(lab_id, agent_id=agent_id) for agent_id in agent_ids}
    tokens_by_agent = {agent_id: tracker.tokens(lab_id, agent_id=agent_id) for agent_id in agent_ids}
    return {
        "rows": db.rows("SELECT * FROM usage WHERE lab_id = ? ORDER BY at, rowid", (lab_id,)),
        "totals": tracker.spent(lab_id),
        "tokens": tracker.tokens(lab_id),
        "by_agent": by_agent,
        "tokens_by_agent": tokens_by_agent,
        "budget": tracker.budget(lab_id),
    }


@api.post(routes.USAGE, status_code=201)
async def record_usage(lab_id: str, payload: ComputeUsageCreate, request: Request, db=Depends(store),
                       scope=Depends(authenticate)):
    _lab(db, scope, lab_id)
    if not db.rows("SELECT 1 FROM provider WHERE name = ?", (payload.provider,)):
        raise HTTPException(422, f"Unknown provider: {payload.provider}")
    request.app.state.tracker.record_compute(
        lab_id, payload.provider, payload.amount_usd, agent_id=scope.agent_id,
    )
    return {
        "lab_id": lab_id,
        "provider": payload.provider,
        "envelope": "compute",
        "amount_usd": payload.amount_usd,
        "totals": request.app.state.tracker.spent(lab_id),
    }


@api.get(routes.MODULES)
async def list_modules(lab_id: str, request: Request, response: Response, db=Depends(store),
                       scope=Depends(authenticate)):
    lab = _lab(db, scope, lab_id)
    if scope.kind != "module":
        token = request.app.state.tokens.issue_module(lab_id)
        response.headers["X-LF-Module-Token"] = token
        response.headers["Cache-Control"] = "no-store"
        response.set_cookie(
            MODULE_COOKIE, token, max_age=3600,
            httponly=True, secure=request.url.scheme == "https", samesite="strict",
        )
    workspace = Workspace(lab["workspace_path"])
    return [
        {**module, **({"revision": workspace.module_revision(module["name"])} if module.get("kind") == "static" else {})}
        for module in workspace.modules()
    ]


@api.post(routes.MODULES, status_code=201)
async def add_module(lab_id: str, payload: ModuleCreate, db=Depends(store), scope=Depends(authenticate)):
    lab = _lab(db, scope, lab_id)
    try:
        return Workspace(lab["workspace_path"]).add_module(
            payload.name, title=payload.title or payload.name, kind=payload.kind, entry=payload.entry,
            url=payload.url, description=payload.description, owner=scope.agent_id,
        )
    except FileExistsError:
        raise HTTPException(409, "Module already exists") from None
    except ValueError as error:
        raise HTTPException(422, str(error)) from None


@api.delete(routes.MODULE)
async def remove_module(lab_id: str, name: str, db=Depends(store), scope=Depends(authenticate)):
    lab = _lab(db, scope, lab_id)
    try:
        Workspace(lab["workspace_path"]).remove_module(name)
    except FileNotFoundError:
        raise HTTPException(404, "Module not found") from None
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    return {"name": name, "removed": True}


def _preview_url(tokens, lab_id, name):
    key = tokens.preview_key(lab_id, name)
    return routes.API_PREFIX + routes.PREVIEW.format(lab_id=lab_id, name=name) + f"/~{key}/"


def _preview_data(request, row, live):
    return {**row, "keep_prefix": bool(row["keep_prefix"]), "live": live,
            "url": _preview_url(request.app.state.tokens, row["lab_id"], row["name"])}


@api.get(routes.PREVIEWS)
async def list_previews(lab_id: str, request: Request, db=Depends(store), scope=Depends(authenticate)):
    _lab(db, scope, lab_id)
    rows = db.previews(lab_id)
    live = await asyncio.gather(*(previews.is_live(row["port"]) for row in rows))
    return [_preview_data(request, row, up) for row, up in zip(rows, live)]


@api.post(routes.PREVIEWS, status_code=201)
async def add_preview(lab_id: str, payload: PreviewCreate, request: Request, db=Depends(store),
                      scope=Depends(authenticate)):
    """Register a port, or point an existing name at a new one."""
    _lab(db, scope, lab_id)
    if payload.port in {request.app.state.api_port, (request.scope.get("server") or (None, None))[1]}:
        raise HTTPException(422, "That is the Factory's own port")
    with db.transaction():
        db.put_preview(lab_id, payload.name, payload.port, keep_prefix=payload.keep_prefix,
                       agent_id=scope.agent_id, at=time.time())
    row = db.preview(lab_id, payload.name)
    return _preview_data(request, row, await previews.is_live(row["port"]))


@api.delete(routes.PREVIEW)
async def remove_preview(lab_id: str, name: str, db=Depends(store), scope=Depends(authenticate)):
    _lab(db, scope, lab_id)
    with db.transaction():
        if not db.remove_preview(lab_id, name):
            raise HTTPException(404, "Preview not found")
    return {"name": name, "removed": True}


def _preview_target(connection, lab_id, name, path):
    """Resolve (row, prefix, path) for a URL that carries the preview's key, else None."""
    key, _, rest = path.partition("/")
    expected = "~" + connection.app.state.tokens.preview_key(lab_id, name)
    if not hmac.compare_digest(key.encode(), expected.encode()):
        return None
    row = connection.app.state.store.preview(lab_id, name)
    return row and (row, _preview_url(connection.app.state.tokens, lab_id, name), rest)


@api.api_route(routes.PREVIEW_PROXY, methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
               include_in_schema=False)
async def preview_proxy(lab_id: str, name: str, path: str, request: Request, db=Depends(store)):
    target = _preview_target(request, lab_id, name, path)
    if target is None:
        _lab(db, await authenticate(request), lab_id)
        if (row := db.preview(lab_id, name)) is None:
            raise HTTPException(404, "Preview not found")
        target = row, routes.API_PREFIX + routes.PREVIEW.format(lab_id=lab_id, name=name) + "/", path
    return await previews.forward(request, *target)


@api.websocket(routes.PREVIEW_PROXY)
async def preview_socket(lab_id: str, name: str, path: str, socket: WebSocket):
    target = _preview_target(socket, lab_id, name, path)
    if target is None:
        await socket.close(1008)
        return
    await previews.forward_socket(socket, *target)


@api.get(routes.FILES)
async def list_files(lab_id: str, db=Depends(store), scope=Depends(authenticate)):
    lab = _lab(db, scope, lab_id)
    return Workspace(lab["workspace_path"]).list_files()


@api.get(routes.FILE)
async def read_file(lab_id: str, path: str, db=Depends(store), scope=Depends(authenticate)):
    lab = _lab(db, scope, lab_id)
    try:
        file = Workspace(lab["workspace_path"]).read_file(path)
    except FileNotFoundError:
        raise HTTPException(404, "File not found") from None
    except ValueError as error:
        raise HTTPException(400, str(error)) from None
    headers = {
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }
    ext = file.suffix.lower()
    if ext in {".html", ".htm"}:
        headers["Content-Security-Policy"] = (
            "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox; frame-ancestors 'self'"
        )
    elif ext == ".svg":
        headers["Content-Security-Policy"] = "sandbox; frame-ancestors 'self'"
    return FileResponse(file, headers=headers)


@api.get(routes.ACTIVITY)
async def list_activity(lab_id: str, limit: int = 30, db=Depends(store), scope=Depends(authenticate)):
    lab = _lab(db, scope, lab_id)
    return Workspace(lab["workspace_path"]).activity(limit=limit)


@api.get(routes.REQUESTS)
async def list_requests(db=Depends(store), scope=Depends(authenticate)):
    if scope.kind == "factory":
        return db.rows("SELECT * FROM request ORDER BY rowid")
    return db.rows("SELECT * FROM request WHERE lab_id = ? ORDER BY rowid", (scope.lab_id,))


@api.post(routes.LAB_REQUESTS, status_code=201)
async def create_request(lab_id: str, payload: RequestCreate, db=Depends(store), scope=Depends(authenticate)):
    lab = _lab(db, scope, lab_id)
    row = dict(id=uuid4().hex, lab_id=lab_id, agent_id=scope.agent_id or lab["pi_agent_id"],
               **payload.model_dump(), status="open", note=None)
    with db.transaction():
        db.insert("request", **row)
    return row


@api.post(routes.DECISION, dependencies=[Depends(factory_scope)])
async def decide_request(request_id: str, payload: RequestDecision, db=Depends(store)):
    row = _row(db, "request", request_id)
    if row["status"] != "open":
        raise HTTPException(409, "Request already decided")
    now = time.time()
    with db.transaction():
        db.update("request", request_id, **payload.model_dump())
        if payload.status == "approved":
            _grant(db, row["lab_id"], row["kind"], row["amount"], now, request_id=request_id)
        body = f"Your {row['kind']} request for ${row['amount']:g} was {payload.status}."
        if payload.note:
            body += f" {payload.note}"
        _message(db, row["agent_id"], "system", body, now)
    return {**row, **payload.model_dump()}


@module_pages.get(routes.MODULE_PAGE)
@module_pages.get(routes.MODULE_ASSET)
async def module_asset(lab_id: str, name: str, path: str = "", db=Depends(store), scope=Depends(authenticate)):
    lab = _lab(db, scope, lab_id)
    workspace = Workspace(lab["workspace_path"])
    try:
        directory = workspace.module_dir(name)
        if directory.resolve() != directory or directory.parent.resolve() != workspace.path / "modules":
            raise ValueError
        manifest_path = directory / "module.toml"
        if manifest_path.resolve() != manifest_path:
            raise ValueError
        with manifest_path.open("rb") as manifest:
            data = tomllib.load(manifest)
        if data["kind"] != "static":
            raise ValueError
        file = (directory / (path or data.get("entry", "index.html"))).resolve()
        if not file.is_relative_to(directory) or not file.is_file():
            raise ValueError
    except (ValueError, OSError, KeyError, RuntimeError, TypeError):
        raise HTTPException(404, "Static Module file not found") from None
    return FileResponse(file, headers={
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox; frame-ancestors 'self'",
    })

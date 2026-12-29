import asyncio
import json
import shutil
import time
import tomllib
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse

from labfactory import routes
from labfactory.api.auth import MODULE_COOKIE
from labfactory.api.models import (
    AgentCreate, ComputeUsageCreate, GrantCreate, LabCreate, LabPatch, MessageCreate, ModuleCreate,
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
    with db.transaction():
        db.update("agent", agent_id, state="closed")
    await request.app.state.scheduler.close_shell(agent_id)
    return {**agent, "state": "closed"}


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
    while True:
        offset = file.tell()
        line = file.readline()
        if not line.endswith("\n"):
            file.seek(offset)
            return
        yield json.loads(line)


@api.get(routes.EVENTS)
async def events(agent_id: str, request: Request, stream: bool = False, db=Depends(store),
                 scope=Depends(authenticate)):
    agent = _agent(db, scope, agent_id)
    lab = _lab(db, scope, agent["lab_id"])
    transcript = Workspace(lab["workspace_path"]).agent_dir(agent_id) / "transcript.jsonl"
    if not stream:
        with transcript.open(encoding="utf-8") as file:
            return list(_read_events(file))

    async def follow():
        with transcript.open(encoding="utf-8") as file:
            yield ": connected\n\n"
            while not await request.is_disconnected():
                for event in _read_events(file):
                    yield f"data: {json.dumps(event)}\n\n"
                if db.get("agent", agent_id)["state"] == "closed":
                    return
                await asyncio.sleep(0.2)

    return StreamingResponse(follow(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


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

import json
import os
import re
from pathlib import Path
from urllib.parse import quote

import click
import httpx
import uvicorn

from labfactory import routes
from labfactory.docs import DOC_ALIASES, DOCS


DEFAULT_DATA_DIR = Path("~/.labfactory")
DEFAULT_API = "http://127.0.0.1:8765"


def _data_dir():
    return Path(os.getenv("LF_DATA_DIR", str(DEFAULT_DATA_DIR))).expanduser()


def _api_url():
    return os.getenv("LF_API_URL", DEFAULT_API).rstrip("/")


def _token():
    if token := os.getenv("LF_TOKEN"):
        return token
    try:
        return (_data_dir() / "factory.token").read_text(encoding="ascii").strip()
    except OSError:
        raise click.ClickException("No Factory token. Start lf serve or set LF_TOKEN.") from None


def _id(value, variable):
    if ident := value or os.getenv(variable):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", ident):
            raise click.UsageError(f"Invalid identifier: {ident!r}")
        return ident
    raise click.UsageError(f"Pass an ID or set {variable}.")


def _lab(value):
    return _id(value, "LF_LAB_ID")


def _agent(value):
    return _id(value, "LF_AGENT_ID")


def _request(method, path, *, raw=False, **kwargs):
    headers = {"Authorization": f"Bearer {_token()}"}
    try:
        with httpx.Client(base_url=_api_url(), headers=headers, timeout=10) as client:
            response = client.request(method, routes.API_PREFIX + path, **kwargs)
    except httpx.RequestError as error:
        raise click.ClickException(f"Cannot reach Factory at {_api_url()}: {error}") from None
    if response.is_error:
        try:
            reason = response.json()["detail"]
        except (ValueError, KeyError):
            reason = response.reason_phrase
        if isinstance(reason, list):
            reason = "; ".join(f"{'.'.join(map(str, issue['loc']))}: {issue['msg']}" for issue in reason)
        raise click.ClickException(f"HTTP {response.status_code}: {reason}")
    return response.content if raw else response.json()


def _human(data, indent=""):
    if isinstance(data, dict):
        if not data:
            click.echo(f"{indent}None")
        for key, value in data.items():
            if isinstance(value, (dict, list)):
                click.echo(f"{indent}{key}:")
                _human(value, indent + "  ")
            elif value is not None:
                click.echo(f"{indent}{key}: {value}")
    elif isinstance(data, list):
        if not data:
            click.echo(f"{indent}None")
        for index, item in enumerate(data):
            if index and isinstance(item, dict):
                click.echo()
            _human(item, indent)
    else:
        click.echo(f"{indent}{data}")


def _print(data, as_json):
    if as_json or click.get_current_context().find_root().params["root_json"]:
        click.echo(json.dumps(data, ensure_ascii=False))
    else:
        _human(data)


def _call(as_json, method, path, **kwargs):
    _print(_request(method, path, **kwargs), as_json)


def _json_option(function):
    return click.option("--json", "as_json", is_flag=True, help="Output JSON.")(function)


def _lab_option(function):
    return click.option("--lab", "lab_id", help="Lab ID (defaults to LF_LAB_ID).")(function)


def _duration(value):
    if re.fullmatch(r"(\d+(?:\.\d+)?[smhdw])+", value):
        scales = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
        return sum(float(amount) * scales[unit] for amount, unit in re.findall(r"(\d+(?:\.\d+)?)([smhdw])", value))
    raise click.BadParameter("Use a duration such as 30m, 1h20m, or 10s.", param_hint="--in")


@click.group()
@click.option("--json", "root_json", is_flag=True, help="Output JSON.")
def main(root_json):
    """Control a local Lab Factory."""


@main.command()
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8765, type=click.IntRange(1, 65535), show_default=True)
@click.option("--data-dir", type=click.Path(path_type=Path), help="Defaults to LF_DATA_DIR or ~/.labfactory.")
@_json_option
def serve(host, port, data_dir, as_json):
    """Start the local Factory API and scheduler."""
    from labfactory.api import create_app

    data_dir = (data_dir or _data_dir()).expanduser()
    address = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
    if ":" in address:
        address = f"[{address}]"
    api_url = os.environ.get("LF_API_URL") or f"http://{address}:{port}"
    _print({"url": api_url, "data_dir": str(data_dir)}, as_json)
    uvicorn.run(create_app(data_dir, api_url=api_url), host=host, port=port,
                timeout_graceful_shutdown=2)  # open event streams never finish on their own


@main.group()
def provider():
    """List or connect providers."""


@provider.command("ls")
@_json_option
def provider_ls(as_json):
    _call(as_json, "GET", routes.PROVIDERS)


@provider.command("show")
@click.argument("name")
@_json_option
def provider_show(name, as_json):
    for item in _request("GET", routes.PROVIDERS):
        if item["name"] == name:
            _print(item, as_json)
            return
    raise click.ClickException(f"Provider not found: {name}")


@provider.command("connect")
@click.argument("name")
@click.option("--kind", required=True, type=click.Choice(["model", "compute", "tracking"]))
@click.option("--doc", default="")
@click.option("--env", "entries", multiple=True, help="Variable name to read, or NAME=VALUE (repeatable).")
@click.option("--prices", default="{}", help="JSON model/token prices in USD per million tokens.")
@_json_option
def provider_connect(name, kind, doc, entries, prices, as_json):
    name = _id(name, "")
    env = {}
    for entry in entries:
        key, equals, value = entry.partition("=")
        if not equals and key not in os.environ:
            raise click.ClickException(f"Environment variable not set: {key}")
        env[key] = value if equals else os.environ[key]
    try:
        prices = json.loads(prices)
    except ValueError:
        raise click.BadParameter("Expected a JSON price table.", param_hint="--prices") from None
    _call(as_json, "PUT", routes.PROVIDER.format(name=name), json=dict(kind=kind, doc=doc, env=env, prices=prices))


@main.group()
def lab():
    """Create, inspect or control Labs."""


@lab.command("ls")
@_json_option
def lab_ls(as_json):
    _call(as_json, "GET", routes.LABS)


@lab.command("create")
@click.argument("name")
@click.option("--harness", default="claude", type=click.Choice(["claude", "codex"]), show_default=True)
@click.option("--tokens", type=float, help="Initial token budget in USD.")
@click.option("--compute", type=float, help="Initial compute budget in USD.")
@_json_option
def lab_create(name, harness, tokens, compute, as_json):
    _call(as_json, "POST", routes.LABS, json=dict(name=name, harness=harness, tokens=tokens, compute=compute))


@lab.command("show")
@click.argument("lab_id", required=False)
@_json_option
def lab_show(lab_id, as_json):
    _call(as_json, "GET", routes.LAB.format(lab_id=_lab(lab_id)))


def _lab_state_command(name, state):
    @lab.command(name)
    @click.argument("lab_id", required=False)
    @_json_option
    def change_state(lab_id, as_json):
        _call(as_json, "PATCH", routes.LAB.format(lab_id=_lab(lab_id)), json={"state": state})


for _name, _state in (("pause", "paused"), ("resume", "active"), ("stop", "stopped")):
    _lab_state_command(_name, _state)


@lab.command("fund")
@click.argument("envelope", type=click.Choice(["tokens", "compute"]))
@click.argument("amount_usd", type=float)
@click.option("--starts-at", help="UTC timestamp or ISO 8601 datetime.")
@click.option("--rate-usd-per-day", type=float)
@_lab_option
@_json_option
def lab_fund(envelope, amount_usd, starts_at, rate_usd_per_day, lab_id, as_json):
    _call(as_json, "POST", routes.GRANTS.format(lab_id=_lab(lab_id)),
          json=dict(envelope=envelope, amount_usd=amount_usd, starts_at=starts_at, rate_usd_per_day=rate_usd_per_day))


@main.group()
def budget():
    """Inspect recorded budgets."""


@budget.command("show")
@click.argument("lab_id", required=False)
@_json_option
def budget_show(lab_id, as_json):
    _call(as_json, "GET", routes.GRANTS.format(lab_id=_lab(lab_id)))


@main.command("ls")
@click.argument("lab_id", required=False)
@_json_option
def agents(lab_id, as_json):
    """List agents in a Lab."""
    _call(as_json, "GET", routes.LAB_AGENTS.format(lab_id=_lab(lab_id)))


@main.group()
def bot():
    """Manage persistent Bots."""


@bot.command("spawn")
@click.argument("name")
@click.option("--role", default="")
@click.option("--harness", type=click.Choice(["claude", "codex"]))
@_lab_option
@_json_option
def bot_spawn(name, role, harness, lab_id, as_json):
    _call(as_json, "POST", routes.LAB_AGENTS.format(lab_id=_lab(lab_id)),
          json=dict(kind="bot", name=name, role=role, harness=harness))


@main.group()
def session():
    """Manage bounded Sessions."""


@session.command("spawn")
@click.argument("task")
@click.option("--name")
@click.option("--harness", type=click.Choice(["claude", "codex"]))
@_lab_option
@_json_option
def session_spawn(task, name, harness, lab_id, as_json):
    _call(as_json, "POST", routes.LAB_AGENTS.format(lab_id=_lab(lab_id)),
          json=dict(kind="session", name=name, task=task, harness=harness))


@main.command()
@click.argument("agent_id", required=False)
@_json_option
def show(agent_id, as_json):
    """Inspect an agent."""
    _call(as_json, "GET", routes.AGENT.format(agent_id=_agent(agent_id)))


@main.command()
@click.argument("agent_id", required=False)
@_json_option
def close(agent_id, as_json):
    """Close an agent."""
    _call(as_json, "POST", routes.AGENT_CLOSE.format(agent_id=_agent(agent_id)))


@main.command()
@click.argument("agent_id")
@_json_option
def cancel(agent_id, as_json):
    """Stop an agent's current turn and keep the agent.

    Its queued messages run next, so send a message before or after to redirect it.
    """
    _call(as_json, "POST", routes.AGENT_CANCEL.format(agent_id=_id(agent_id, "")))


@main.command()
@click.argument("target_and_message", nargs=-1, required=True, metavar="[AGENT] MESSAGE")
@_json_option
def send(target_and_message, as_json):
    """Send an agent a message."""
    if len(target_and_message) == 1:
        agent_id, body = None, target_and_message[0]
    elif len(target_and_message) == 2:
        agent_id, body = target_and_message
    else:
        raise click.UsageError("Provide a message, optionally preceded by an agent ID.")
    _call(as_json, "POST", routes.MESSAGES.format(agent_id=_agent(agent_id)), json={"body": body})


@main.command()
@click.argument("agent_id", required=False)
@click.option("--in", "delay", required=True, help="How long to wait (e.g. 30m).")
@click.option("--message", default="Scheduled wake.")
@_json_option
def wake(agent_id, delay, message, as_json):
    """Schedule a message to wake an agent."""
    _call(as_json, "POST", routes.MESSAGES.format(agent_id=_agent(agent_id)),
          json={"body": message, "delay_seconds": _duration(delay)})


@main.command()
@click.argument("agent_id", required=False)
@_json_option
def inbox(agent_id, as_json):
    """List queued messages for an agent."""
    _call(as_json, "GET", routes.MESSAGES.format(agent_id=_agent(agent_id)))


def _follow(agent_id, as_json):
    partial = False
    path = routes.API_PREFIX + routes.EVENTS.format(agent_id=agent_id)
    headers = {"Authorization": f"Bearer {_token()}"}
    try:
        with httpx.stream("GET", _api_url() + path, params={"stream": True}, headers=headers,
                          timeout=httpx.Timeout(10, read=60)) as response:
            if response.is_error:
                raise click.ClickException(f"HTTP {response.status_code}: {response.reason_phrase}")
            kind = None
            for line in response.iter_lines():
                field, _, value = line.partition(": ")
                if field == "event":
                    kind = value
                elif field == "data" and kind is None:
                    event = json.loads(value)
                    if as_json:
                        click.echo(value)
                    elif event["type"] == "delta":
                        partial = True
                        click.echo(event["text"], nl=False)
                    else:
                        if partial:
                            click.echo("\n")
                        if not (partial and event["type"] == "text"):
                            _human({key: item for key, item in event.items() if key != "turn_id"})
                            click.echo()
                        partial = False
                elif not line:
                    kind = None
    except httpx.RequestError as error:
        raise click.ClickException(f"Lost the Factory at {_api_url()}: {error}") from None


@main.command()
@click.argument("agent_id", required=False)
@click.option("-f", "--follow", is_flag=True, help="Stream events as they happen.")
@_json_option
def logs(agent_id, follow, as_json):
    """Read an agent transcript."""
    if follow:
        _follow(_agent(agent_id), as_json or click.get_current_context().find_root().params["root_json"])
    else:
        _call(as_json, "GET", routes.EVENTS.format(agent_id=_agent(agent_id)))


@main.command()
@click.argument("lab_id", required=False)
@_json_option
def usage(lab_id, as_json):
    """Show tracked spend and current budgets."""
    _call(as_json, "GET", routes.USAGE.format(lab_id=_lab(lab_id)))


@main.group()
def record():
    """Record external spend in the Lab usage ledger."""


@record.command("compute")
@click.argument("provider")
@click.argument("amount_usd", type=float)
@_lab_option
@_json_option
def record_compute(provider, amount_usd, lab_id, as_json):
    """Record compute spend for a connected provider."""
    _call(as_json, "POST", routes.USAGE.format(lab_id=_lab(lab_id)),
          json={"provider": provider, "amount_usd": amount_usd})


@main.group()
def module():
    """Manage Lab workspace Modules."""


@module.command("ls")
@click.argument("lab_id", required=False)
@_json_option
def module_ls(lab_id, as_json):
    _call(as_json, "GET", routes.MODULES.format(lab_id=_lab(lab_id)))


@module.command("add")
@click.argument("name")
@click.option("--title")
@click.option("--kind", type=click.Choice(["static", "url"]), default="static", show_default=True)
@click.option("--source", help="Entry file for a static Module, or URL for a URL Module.")
@click.option("--description")
@_lab_option
@_json_option
def module_add(name, title, kind, source, description, lab_id, as_json):
    _call(as_json, "POST", routes.MODULES.format(lab_id=_lab(lab_id)),
          json={"name": name, "title": title, "kind": kind, "description": description,
                ("entry" if kind == "static" else "url"): source})


@module.command("rm")
@click.argument("name")
@_lab_option
@_json_option
def module_rm(name, lab_id, as_json):
    _call(as_json, "DELETE", routes.MODULE.format(lab_id=_lab(lab_id), name=_id(name, "")))


@main.group()
def preview():
    """Show live web apps from this computer's ports in the Lab."""


@preview.command("ls")
@click.argument("lab_id", required=False)
@_json_option
def preview_ls(lab_id, as_json):
    """List previews and whether each port is answering."""
    _call(as_json, "GET", routes.PREVIEWS.format(lab_id=_lab(lab_id)))


@preview.command("add")
@click.argument("name")
@click.option("--port", required=True, type=click.IntRange(1, 65535), help="Port the app listens on at 127.0.0.1.")
@click.option("--keep-prefix", is_flag=True, help="Forward the full URL path, for apps started with a base path.")
@_lab_option
@_json_option
def preview_add(name, port, keep_prefix, lab_id, as_json):
    """Register a port, or point an existing name at a new one."""
    _call(as_json, "POST", routes.PREVIEWS.format(lab_id=_lab(lab_id)),
          json={"name": name, "port": port, "keep_prefix": keep_prefix})


@preview.command("rm")
@click.argument("name")
@_lab_option
@_json_option
def preview_rm(name, lab_id, as_json):
    """Unregister a preview. The app itself keeps running."""
    _call(as_json, "DELETE", routes.PREVIEW.format(lab_id=_lab(lab_id), name=_id(name, "")))


@main.group()
def files():
    """Browse files on the Lab workspace computer."""


@files.command("ls")
@click.argument("lab_id", required=False)
@_json_option
def files_ls(lab_id, as_json):
    """List files in the Lab workspace."""
    _call(as_json, "GET", routes.FILES.format(lab_id=_lab(lab_id)))


@files.command("cat")
@click.argument("path")
@_lab_option
@_json_option
def files_cat(path, lab_id, as_json):
    """Read a file from the Lab workspace."""
    encoded = "/".join(quote(part, safe="") for part in path.split("/"))
    content = _request("GET", routes.FILES.format(lab_id=_lab(lab_id)) + "/" + encoded, raw=True)
    if as_json or click.get_current_context().find_root().params["root_json"]:
        _print({"path": path, "content": content.decode("utf-8", errors="replace")}, True)
    else:
        click.echo(content.decode("utf-8", errors="replace"), nl=False)


@main.command()
@click.argument("lab_id", required=False)
@click.option("--limit", default=30, type=click.IntRange(1, 100), show_default=True)
@_json_option
def activity(lab_id, limit, as_json):
    """Show recent git commits on the Lab workspace."""
    _call(as_json, "GET", routes.ACTIVITY.format(lab_id=_lab(lab_id)), params={"limit": limit})


@main.group("request")
def requests():
    """File or decide tracking-only budget requests."""


@requests.command("ls")
@_json_option
def request_ls(as_json):
    _call(as_json, "GET", routes.REQUESTS)


@requests.command("budget")
@click.argument("kind", type=click.Choice(["tokens", "compute"]))
@click.argument("amount", type=float)
@click.option("--reason", required=True)
@_lab_option
@_json_option
def request_budget(kind, amount, reason, lab_id, as_json):
    _call(as_json, "POST", routes.LAB_REQUESTS.format(lab_id=_lab(lab_id)),
          json=dict(kind=kind, amount=amount, reason=reason))


def _request_decision_command(name, status):
    @requests.command(name)
    @click.argument("request_id")
    @click.option("--note")
    @_json_option
    def decide(request_id, note, as_json):
        _call(as_json, "POST", routes.DECISION.format(request_id=_id(request_id, "")),
              json={"status": status, "note": note})


_request_decision_command("approve", "approved")
_request_decision_command("deny", "denied")


@main.command()
@click.argument("topic", default="lf", type=click.Choice(DOC_ALIASES))
@_json_option
def docs(topic, as_json):
    """Read the Lab Factory documentation."""
    text = DOCS[DOC_ALIASES[topic]]
    if as_json or click.get_current_context().find_root().params["root_json"]:
        _print({"topic": topic, "text": text}, as_json)
    else:
        click.echo(text, nl=False)

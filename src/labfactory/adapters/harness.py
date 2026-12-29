import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class Turn:
    prompt: str
    workspace: Path
    role_file: Path
    resume_id: str | None = None
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Command:
    argv: tuple[str, ...]
    env: dict[str, str] = field(default_factory=dict)
    model: str | None = None


# `parse` maps one output line to normalized events:
#   session      {resume_id}                      the harness session to resume next turn
#   delta        {text}                           a fragment of assistant text still being written
#   text         {text}                           a complete assistant message; replaces its deltas
#   tool         {name, input, id?}               a tool call started
#   tool_result  {output, is_error, id?, name?, input?}
#   usage        {usage, model?, reported_cost_usd?, cumulative?}
#   notice       {message}                        a non-fatal warning
#   error        {message}                        the turn failed
# The scheduler alone decides when a turn ends, and records it as a `status` event.
class Harness(Protocol):
    def setup(self) -> tuple[tuple[str, ...], ...]: ...
    def command(self, turn: Turn) -> Command: ...
    def parse(self, line: str) -> list[dict]: ...


def _json_event(line):
    try:
        data = json.loads(line)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


OUTPUT_LIMIT = 8000


def _output(value):
    if isinstance(value, list):
        value = "\n".join(
            block["text"] if isinstance(block, dict) and isinstance(block.get("text"), str)
            else f"[{block.get('type', 'content')}]" if isinstance(block, dict) else str(block)
            for block in value
        )
    elif value is None:
        value = ""
    elif not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    if len(value) > OUTPUT_LIMIT:
        half = OUTPUT_LIMIT // 2
        value = f"{value[:half]}\n… {len(value) - 2 * half} characters omitted …\n{value[-half:]}"
    return value


def _present(**fields):
    return {key: value for key, value in fields.items() if value is not None}


def _prompt(turn):
    role = turn.role_file.relative_to(turn.workspace)
    return (
        f"The current directory is the Lab workspace. Read {role.as_posix()} for your role "
        "and docs/LF.md for Lab Factory commands before acting.\n\n"
        f"{turn.prompt}"
    )


class ClaudeCodeHarness:
    def __init__(self, *, model=None):
        self.model = model

    def setup(self):
        return (("npm", "install", "-g", "@anthropic-ai/claude-code"),)

    def command(self, turn):
        argv = ["claude", "-p", "--output-format", "stream-json", "--verbose",
                "--include-partial-messages", "--dangerously-skip-permissions"]
        if self.model:
            argv.extend(("--model", self.model))
        if turn.resume_id:
            argv.extend(("--resume", turn.resume_id))
        return Command((*argv, "--", _prompt(turn)), model=self.model)

    def parse(self, line):
        data = _json_event(line)
        match data.get("type"):
            case "system":
                if data.get("subtype") == "init" and data.get("session_id"):
                    return [{"type": "session", "resume_id": data["session_id"]}]
            case "stream_event":
                delta = (data.get("event") or {}).get("delta") or {}
                # Subagent fragments would interleave with the main message.
                if delta.get("type") == "text_delta" and delta.get("text") and not data.get("parent_tool_use_id"):
                    return [{"type": "delta", "text": delta["text"]}]
            case "user":
                blocks = (data.get("message") or {}).get("content")
                return [
                    {"type": "tool_result", **_present(id=block.get("tool_use_id")),
                     "output": _output(block.get("content")), "is_error": bool(block.get("is_error"))}
                    for block in (blocks if isinstance(blocks, list) else ())
                    if isinstance(block, dict) and block.get("type") == "tool_result"
                ]
            case "assistant":
                message = data.get("message") or {}
                blocks = message.get("content") or []
                events = [
                    {"type": "tool", **_present(id=block.get("id")), "name": block["name"], "input": block.get("input")}
                    for block in blocks if block.get("type") == "tool_use"
                ]
                content = "\n".join(block["text"] for block in blocks if block.get("type") == "text")
                if content:
                    events.append({"type": "text", "text": content})
                if message.get("model"):
                    events.append({"type": "usage", "usage": {}, "model": message["model"]})
                return events
            case "result":
                events = []
                if (usage := data.get("usage")) is not None:
                    event = {"type": "usage", "usage": usage}
                    if isinstance(data.get("total_cost_usd"), (float, int)):
                        event["reported_cost_usd"] = data["total_cost_usd"]
                    events.append(event)
                if data.get("is_error") or data.get("subtype", "success") != "success":
                    events.append({"type": "error", "message": data.get("result") or data.get("subtype")})
                if data.get("session_id"):
                    events.append({"type": "session", "resume_id": data["session_id"]})
                return events
            case "error":
                return [{"type": "error", "message": data.get("message") or "Harness error"}]
        return []


CODEX_TOOLS = {"command_execution", "mcp_tool_call", "file_change", "web_search"}
CODEX_RESULT_FIELDS = {"id", "type", "status", "aggregated_output", "exit_code", "result", "error"}


def _codex_tool(item, *, finished):
    call = {
        **_present(id=item.get("id")), "name": item["type"],
        "input": {key: value for key, value in item.items() if key not in CODEX_RESULT_FIELDS},
    }
    if not finished:
        return {"type": "tool", **call}
    output = next((item[key] for key in ("aggregated_output", "error", "result") if item.get(key)), None)
    return {"type": "tool_result", **call, "output": _output(output),
            "is_error": item.get("status") in {"failed", "declined"} or bool(item.get("exit_code"))}


class CodexHarness:
    def __init__(self, *, model=None, sandbox="workspace-write", network_access=False):
        self.model = model
        self.sandbox = sandbox
        self.network_access = network_access

    def setup(self):
        return (("npm", "install", "-g", "@openai/codex"),)

    def command(self, turn):
        argv = ["codex", "exec"]
        if turn.resume_id:
            argv.append("resume")
        # `resume` has no --sandbox flag, so both forms use the config key.
        argv.extend(("--json", "-c", f'sandbox_mode="{self.sandbox}"'))
        if self.network_access:
            argv.extend(("-c", "sandbox_workspace_write.network_access=true"))
        if self.model:
            argv.extend(("--model", self.model))
        argv.append("--")
        if turn.resume_id:
            argv.append(turn.resume_id)
        # Headless Codex reads CODEX_API_KEY only.
        key = turn.env.get("OPENAI_API_KEY")
        env = {"CODEX_API_KEY": key} if key and not turn.env.get("CODEX_API_KEY") else {}
        return Command((*argv, _prompt(turn)), env=env, model=self.model)

    def parse(self, line):
        data = _json_event(line)
        item = data.get("item") or {}
        match data.get("type"):
            case "thread.started":
                return [{"type": "session", "resume_id": data.get("thread_id")}]
            case "turn.completed":
                # Codex reports the running total of the thread, not of the turn.
                return [{"type": "usage", "usage": data.get("usage") or {}, "model": data.get("model"),
                         "cumulative": True}]
            case "item.started" if item.get("type") in CODEX_TOOLS:
                return [_codex_tool(item, finished=False)]
            case "item.completed":
                if item.get("type") == "agent_message":
                    return [{"type": "text", "text": item.get("text", "")}]
                if item.get("type") in CODEX_TOOLS:
                    return [_codex_tool(item, finished=True)]
                if item.get("type") == "error":
                    return [{"type": "notice", "message": item.get("message") or "Harness warning"}]
            case "error":
                # Also sent for retried connections; a fatal one is followed by turn.failed.
                return [{"type": "notice", "message": data.get("message") or "Harness warning"}]
            case "turn.failed":
                error = data.get("error")
                message = error.get("message") if isinstance(error, dict) else error
                return [{"type": "error", "message": message or "Harness error"}]
        return []

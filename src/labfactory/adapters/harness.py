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


@dataclass(frozen=True)
class Command:
    argv: tuple[str, ...]
    env: dict[str, str] = field(default_factory=dict)
    model: str | None = None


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
        return (
            ("npm", "install", "-g", "@anthropic-ai/claude-code", "@coreweave/forge-agent-lens-for-claude-code"),
            ("forge-agent-lens-for-claude-code", "install", "--non-interactive", "--source=local"),
        )

    def command(self, turn):
        argv = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--dangerously-skip-permissions"]
        if self.model:
            argv.extend(("--model", self.model))
        if turn.resume_id:
            argv.extend(("--resume", turn.resume_id))
        return Command((*argv, "--", _prompt(turn)), model=self.model)

    def parse(self, line):
        data = _json_event(line)
        match data.get("type"):
            case "assistant":
                message = data.get("message") or {}
                blocks = message.get("content") or []
                events = [
                    {"type": "tool", "name": block["name"], "input": block.get("input")}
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
                events.append({"type": "done", "resume_id": data.get("session_id")})
                return events
            case "error":
                return [{"type": "error", "message": data.get("message") or "Harness error"}]
        return []


class CodexHarness:
    def __init__(self, *, model=None, full_auto=True, trace=False, network_access=False):
        self.model = model
        self.full_auto = full_auto
        self.trace = trace
        self.network_access = network_access

    def setup(self):
        return (
            ("npm", "install", "-g", "@openai/codex", "@coreweave/forge-agent-lens-for-codex"),
            ("forge-agent-lens-for-codex", "install"),
        )

    def command(self, turn):
        argv = ["codex", "exec"]
        if turn.resume_id:
            argv.append("resume")
        argv.append("--json")
        if not turn.resume_id:
            argv.extend(("--full-auto",) if self.full_auto else ("--sandbox", "workspace-write"))
        if self.network_access:
            argv.extend(("-c", "sandbox_workspace_write.network_access=true"))
        if self.model:
            argv.extend(("--model", self.model))
        if turn.resume_id:
            argv.append(turn.resume_id)
        if self.trace:
            argv = ["forge-agent-lens-for-codex", "run", "--", *argv]
        return Command((*argv, _prompt(turn)), model=self.model)

    def parse(self, line):
        data = _json_event(line)
        match data.get("type"):
            case "thread.started":
                return [{"type": "done", "resume_id": data.get("thread_id")}]
            case "turn.completed":
                return [{"type": "usage", "usage": data.get("usage") or {}, "model": data.get("model")}]
            case "item.completed":
                item = data.get("item") or {}
                if item.get("type") == "agent_message":
                    return [{"type": "text", "text": item.get("text", "")}]
                if item.get("type") in {"command_execution", "mcp_tool_call", "file_change", "web_search"}:
                    return [{"type": "tool", "name": item["type"], "input": item}]
                if item.get("type") == "error":
                    return [{"type": "error", "message": item.get("message") or "Harness item error"}]
            case "turn.failed" | "error":
                return [{"type": "error", "message": data.get("error") or data.get("message") or "Harness error"}]
        return []

import asyncio
import json
import os
import shutil
from uuid import uuid4

import pytest

from labfactory.adapters.harness import ClaudeCodeHarness, CodexHarness, Turn
from labfactory.adapters.runner import AgentShell, TmuxRunner


def test_claude_command_and_events(tmp_path):
    adapter = ClaudeCodeHarness()
    turn = Turn("Hello", tmp_path, tmp_path / "agents/pi/BOT.md", "resume-id")
    argv = adapter.command(turn).argv
    assert argv[:-1] == ("claude", "-p", "--output-format", "stream-json", "--verbose",
                         "--include-partial-messages", "--dangerously-skip-permissions", "--resume", "resume-id", "--")
    assert "agents/pi/BOT.md" in argv[-1]
    assert adapter.setup() == (("npm", "install", "-g", "@anthropic-ai/claude-code"),)
    assistant = {"type": "assistant", "message": {"model": "model-a", "content": [
        {"type": "text", "text": "Hi"}, {"type": "tool_use", "name": "Bash", "input": {"command": "pwd"}}
    ]}}
    assert adapter.parse(json.dumps(assistant)) == [
        {"type": "tool", "name": "Bash", "input": {"command": "pwd"}},
        {"type": "text", "text": "Hi"}, {"type": "usage", "usage": {}, "model": "model-a"},
    ]
    result = {"type": "result", "subtype": "success", "session_id": "next",
              "usage": {"input_tokens": 10, "cache_read_input_tokens": 6}, "total_cost_usd": 0.01}
    assert adapter.parse(json.dumps(result)) == [
        {"type": "usage", "usage": result["usage"], "reported_cost_usd": 0.01},
        {"type": "session", "resume_id": "next"},
    ]
    assert adapter.parse('{"type":"result","is_error":true,"result":"denied"}')[0]["type"] == "error"
    assert adapter.parse("not structured output") == []


def test_claude_streams_text_and_tool_results():
    parse = lambda **data: ClaudeCodeHarness().parse(json.dumps(data))
    delta = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hel"}}
    assert parse(type="system", subtype="init", session_id="s") == [{"type": "session", "resume_id": "s"}]
    assert parse(type="stream_event", event=delta, parent_tool_use_id=None) == [{"type": "delta", "text": "Hel"}]
    assert parse(type="stream_event", event=delta, parent_tool_use_id="subagent") == []
    assert parse(type="stream_event", event={"type": "message_stop"}) == []
    assert parse(type="assistant", message={"content": [
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}
    ]}) == [{"type": "tool", "id": "t1", "name": "Bash", "input": {}}]
    assert parse(type="user", message={"content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "ok"}, {"type": "image"}]},
        {"type": "text", "text": "ignored"},
    ]}) == [{"type": "tool_result", "id": "t1", "output": "ok\n[image]", "is_error": False}]
    assert parse(type="user", message={"content": "plain"}) == []
    long = parse(type="user", message={"content": [{"type": "tool_result", "content": "x" * 50_000}]})[0]
    assert len(long["output"]) < 9000 and "characters omitted" in long["output"]


def test_codex_command_and_events(tmp_path):
    adapter = CodexHarness()
    role = tmp_path / "agents/pi/BOT.md"
    sandbox = ("--json", "-c", 'sandbox_mode="workspace-write"')
    assert adapter.command(Turn("Hi", tmp_path, role)).argv[:-1] == ("codex", "exec", *sandbox, "--")
    assert adapter.command(Turn("Hi", tmp_path, role, "id")).argv[:-1] == (
        "codex", "exec", "resume", *sandbox, "--", "id"
    )
    assert 'sandbox_mode="danger-full-access"' in CodexHarness(sandbox="danger-full-access").command(
        Turn("Hi", tmp_path, role)).argv
    assert adapter.command(Turn("Hi", tmp_path, role)).env == {}
    assert adapter.command(Turn("Hi", tmp_path, role, env={"OPENAI_API_KEY": "a"})).env == {"CODEX_API_KEY": "a"}
    assert adapter.command(
        Turn("Hi", tmp_path, role, env={"OPENAI_API_KEY": "a", "CODEX_API_KEY": "b"})).env == {}
    assert adapter.setup() == (("npm", "install", "-g", "@openai/codex"),)

    parse = lambda **data: adapter.parse(json.dumps(data))
    assert parse(type="thread.started", thread_id="id") == [{"type": "session", "resume_id": "id"}]
    assert parse(type="item.completed", item={"type": "agent_message", "text": "Hi"}) == [
        {"type": "text", "text": "Hi"}
    ]
    command = {"id": "item_1", "type": "command_execution", "command": "ls", "aggregated_output": "",
               "exit_code": None, "status": "in_progress"}
    call = {"id": "item_1", "name": "command_execution", "input": {"command": "ls"}}
    assert parse(type="item.started", item=command) == [{"type": "tool", **call}]
    assert parse(type="item.completed", item={
        **command, "aggregated_output": "nope\n", "exit_code": 2, "status": "failed",
    }) == [{"type": "tool_result", **call, "output": "nope\n", "is_error": True}]
    change = {"id": "item_2", "type": "file_change", "changes": [{"path": "a", "kind": "add"}], "status": "completed"}
    assert parse(type="item.completed", item=change) == [{
        "type": "tool_result", "id": "item_2", "name": "file_change", "input": {"changes": change["changes"]},
        "output": "", "is_error": False,
    }]
    assert parse(type="item.started", item={"id": "item_3", "type": "tool_call", "tool": "exec"}) == []
    usage = {"input_tokens": 30, "cached_input_tokens": 4, "cache_write_input_tokens": 2,
             "output_tokens": 12, "reasoning_output_tokens": 6}
    assert parse(type="turn.completed", usage=usage) == [
        {"type": "usage", "usage": usage, "model": None, "cumulative": True},
    ]
    assert parse(type="turn.failed", error={"message": "failed"}) == [{"type": "error", "message": "failed"}]
    assert parse(type="error", message="Reconnecting... 1/5")[0]["type"] == "notice"
    assert parse(type="item.completed", item={"type": "error", "message": "warning"})[0]["type"] == "notice"
    assert adapter.parse("{}") == adapter.parse("not json") == []


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
def test_tmux_runs_in_persistent_window_and_returns_lines_and_exit_code(tmp_path, monkeypatch):
    tmp_path = tmp_path.resolve()
    monkeypatch.setattr("labfactory.adapters.runner.tempfile.tempdir", str(tmp_path))
    async def scenario():
        runner = TmuxRunner(socket_name=f"lf-test-{uuid4().hex}", poll_interval=0.01)
        shell = await runner.open(AgentShell("pi", tmp_path))
        second = await runner.open(AgentShell("session", tmp_path))
        try:
            assert shell.pane_id != second.pane_id
            command = ("bash", "-c", 'printf "%s\\n%s" "$PWD" "$TEST_VALUE"; printf "boom\\n" >&2; exit 7')
            assert [line async for line in runner.run(shell, command, env={"TEST_VALUE": "a 'quoted' value"})] == [
                str(tmp_path), "a 'quoted' value", 7
            ]
            assert runner.last_stderr(shell) == "boom"
            assert [line async for line in runner.run(shell, ("true",))] == [0]
            prompt = "Let's measure it; keep $HOME literal."
            check = (
                "/bin/bash", "-c",
                'for file in "$PWD"/labfactory-turn-*/environment; do '
                'if [ -e "$file" ]; then exit 8; fi; done; printf "%s" "$1"',
                "--", prompt,
            )
            assert [line async for line in runner.run(shell, check, env={"PATH": ""})] == [prompt, 0]
        finally:
            await runner.close(second)
            await runner.close(shell)

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
def test_tmux_streams_and_cancels_without_losing_the_shell(tmp_path, monkeypatch):
    tmp_path = tmp_path.resolve()
    monkeypatch.setattr("labfactory.adapters.runner.tempfile.tempdir", str(tmp_path))

    def alive(name):
        try:
            os.kill(int((tmp_path / name).read_text()), 0)
        except ProcessLookupError:
            return False
        return True

    async def canceled(runner, shell, script):
        lines = []
        async for line in runner.run(shell, ("bash", "-c", script)):
            lines.append(line)
            if line == "ready":  # delivered while the command is still running
                task = asyncio.create_task(runner.cancel(shell))
        await task
        return lines

    async def scenario():
        runner = TmuxRunner(socket_name=f"lf-test-{uuid4().hex}", poll_interval=0.01, cancel_grace=0.5)
        shell = await runner.open(AgentShell("pi", tmp_path))
        try:
            await runner.cancel(shell)
            polite = "trap 'echo bye; exit 0' INT; echo ready; while :; do sleep 0.05; done"
            assert await canceled(runner, shell, polite) == ["ready", "bye", 0]

            # Ignores the interrupt; its attached child dies with it and its detached one does not.
            stubborn = (
                "trap '' INT; sleep 60 & echo $! > attached; "
                "(nohup sleep 60 > /dev/null 2>&1 & echo $! > detached); echo ready; while :; do sleep 0.05; done"
            )
            assert await canceled(runner, shell, stubborn) == ["ready", 137]
            for _ in range(100):
                if not alive("attached"):
                    break
                await asyncio.sleep(0.02)
            assert not alive("attached")
            assert alive("detached")
            os.kill(int((tmp_path / "detached").read_text()), 9)
            assert [line async for line in runner.run(shell, ("echo", "again"))] == ["again", 0]
            assert await runner.alive(shell)
        finally:
            await runner.close(shell)
        assert not await runner.alive(shell)

    asyncio.run(asyncio.wait_for(scenario(), 20))

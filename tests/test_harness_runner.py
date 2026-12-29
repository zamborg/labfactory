import asyncio
import json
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
                         "--dangerously-skip-permissions", "--resume", "resume-id", "--")
    assert "agents/pi/BOT.md" in argv[-1]
    assert any("@coreweave/forge-agent-lens-for-claude-code" in command for command in adapter.setup())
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
        {"type": "done", "resume_id": "next"},
    ]
    assert adapter.parse('{"type":"result","is_error":true,"result":"denied"}')[0]["type"] == "error"
    assert adapter.parse("not structured output") == []


def test_codex_command_and_events(tmp_path):
    adapter = CodexHarness()
    role = tmp_path / "agents/pi/BOT.md"
    assert adapter.command(Turn("Hi", tmp_path, role)).argv[:-1] == ("codex", "exec", "--json", "--full-auto")
    assert adapter.command(Turn("Hi", tmp_path, role, "id")).argv[:-1] == (
        "codex", "exec", "resume", "--json", "id"
    )
    assert CodexHarness(full_auto=False).command(Turn("Hi", tmp_path, role)).argv[:-1] == (
        "codex", "exec", "--json", "--sandbox", "workspace-write"
    )
    assert any("@coreweave/forge-agent-lens-for-codex" in command for command in adapter.setup())
    assert adapter.parse('{"type":"thread.started","thread_id":"id"}') == [{"type": "done", "resume_id": "id"}]
    assert adapter.parse('{"type":"item.completed","item":{"type":"agent_message","text":"Hi"}}') == [
        {"type": "text", "text": "Hi"}
    ]
    usage = {"input_tokens": 30, "cached_input_tokens": 4, "cache_write_input_tokens": 2,
             "output_tokens": 12, "reasoning_output_tokens": 6}
    assert adapter.parse(json.dumps({"type": "turn.completed", "usage": usage})) == [
        {"type": "usage", "usage": usage, "model": None}
    ]
    assert adapter.parse('{"type":"turn.failed","error":{"message":"failed"}}')[0]["type"] == "error"
    assert adapter.parse("{}") == []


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

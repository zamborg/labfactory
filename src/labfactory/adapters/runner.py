import asyncio
import os
import re
import shlex
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Protocol


@dataclass(frozen=True)
class AgentShell:
    agent_id: str
    workspace: Path
    env: dict[str, str] | None = None


@dataclass(frozen=True)
class TmuxShell:
    pane_id: str
    agent: AgentShell


class Runner(Protocol):
    async def open(self, agent: AgentShell): ...
    def run(self, shell, argv: tuple[str, ...], *, env: dict[str, str] | None = None) -> AsyncIterator[str | int]:
        ...
    async def close(self, shell) -> None: ...


class TmuxRunner:
    def __init__(self, *, session="labfactory", socket_name=None, poll_interval=0.05):
        self.session = session
        self.tmux = ["tmux"] if socket_name is None else ["tmux", "-L", socket_name]
        self.poll_interval = poll_interval
        self._open_lock = asyncio.Lock()
        self._last_stderr = {}

    def last_stderr(self, shell):
        return self._last_stderr.get(shell.pane_id, "")

    async def _command(self, *args, check=True):
        process = await asyncio.create_subprocess_exec(
            *self.tmux, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        output, error = await process.communicate()
        if check and process.returncode:
            raise RuntimeError(error.decode(errors="replace").strip())
        return process.returncode, output.decode(errors="replace").strip()

    async def open(self, agent):
        async with self._open_lock:
            status, _ = await self._command("has-session", "-t", f"={self.session}", check=False)
            if status:
                args = ("new-session", "-d", "-s", self.session, "-n", agent.agent_id)
            else:
                args = ("new-window", "-d", "-t", f"{self.session}:", "-n", agent.agent_id)
            _, pane = await self._command(
                *args, "-P", "-F", "#{pane_id}", "-c", str(agent.workspace), "/bin/bash --noprofile --norc"
            )
            return TmuxShell(pane, agent)

    async def run(self, shell, argv, *, env=None):
        entries = {"PATH": os.environ.get("PATH", os.defpath), **(shell.agent.env or {}), **(env or {})}
        if not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) for key in entries):
            raise ValueError("Invalid shell environment variable name")
        with tempfile.TemporaryDirectory(prefix="labfactory-turn-") as tmp:
            root = Path(tmp)
            script, output, err_file, done, env_file = (
                root / name for name in ("turn.sh", "stdout", "stderr", "exit", "environment")
            )
            output.touch()
            err_file.touch()
            q = shlex.quote
            fd = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as environment:
                for key, value in entries.items():
                    environment.write(f"export {key}={q(value)}\n")
            script.write_text(
                "#!/bin/bash\n"
                f"source {q(str(env_file))}\n"
                'env_status="$?"\n'
                f'if command -p rm -f -- {q(str(env_file))} && [ "$env_status" -eq 0 ] '
                f"&& cd -- {q(str(shell.agent.workspace))}; then\n"
                f"  {shlex.join(argv)} < /dev/null 2> {q(str(err_file))} | command -p tee {q(str(output))}\n"
                '  status="${PIPESTATUS[0]}"\n'
                "else\n  status=125\nfi\n"
                f'printf "%s\\n" "$status" > {q(str(root / "exit.tmp"))}\n'
                f"command -p mv -- {q(str(root / 'exit.tmp'))} {q(str(done))}\n",
                encoding="utf-8",
            )
            # The tmux command line carries only the private script path, not provider values.
            launch = f"/bin/bash {q(str(script))}"
            await self._command("send-keys", "-t", shell.pane_id, "-l", launch)
            await self._command("send-keys", "-t", shell.pane_id, "Enter")
            pending = b""
            ticks = 0
            with output.open("rb") as stream:
                while True:
                    finished = done.exists()
                    pending += stream.read()
                    *lines, pending = pending.split(b"\n")
                    for line in lines:
                        yield line.decode(errors="replace")
                    if finished:
                        if pending:
                            yield pending.decode(errors="replace")
                        self._last_stderr[shell.pane_id] = err_file.read_text(encoding="utf-8", errors="replace")[-2000:].strip()
                        yield int(done.read_text(encoding="utf-8"))
                        return
                    if ticks % 20 == 0:
                        _, panes = await self._command("list-panes", "-a", "-F", "#{pane_id}", check=False)
                        if shell.pane_id not in panes.splitlines():
                            raise RuntimeError("Agent tmux window exited before reporting a turn status")
                    ticks += 1
                    await asyncio.sleep(self.poll_interval)

    async def close(self, shell):
        self._last_stderr.pop(shell.pane_id, None)
        await self._command("kill-pane", "-t", shell.pane_id, check=False)

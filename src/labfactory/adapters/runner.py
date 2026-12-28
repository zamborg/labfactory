import asyncio
import errno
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
            script, output, done, env_pipe = (
                root / name for name in ("turn.sh", "stdout", "exit", "environment")
            )
            output.touch()
            os.mkfifo(env_pipe, 0o600)
            q = shlex.quote
            exports = "".join(f"export {key}={q(value)}\n" for key, value in entries.items()).encode()
            script.write_text(
                "#!/bin/bash\n"
                f"if source {q(str(env_pipe))} && cd -- {q(str(shell.agent.workspace))}; then\n"
                f"  {shlex.join(argv)} < /dev/null | /usr/bin/tee {q(str(output))}\n"
                '  status="${PIPESTATUS[0]}"\n'
                "else\n  status=125\nfi\n"
                f'printf "%s\\n" "$status" > {q(str(root / "exit.tmp"))}\n'
                f"/usr/bin/mv -- {q(str(root / 'exit.tmp'))} {q(str(done))}\n",
                encoding="utf-8",
            )
            # The tmux command line carries only the private script path, not provider values.
            launch = f"/bin/bash {q(str(script))}"
            await self._command("send-keys", "-t", shell.pane_id, "-l", launch)
            await self._command("send-keys", "-t", shell.pane_id, "Enter")
            pending = b""
            ticks = 0
            writer = None
            try:
                with output.open("rb") as stream:
                    while True:
                        if exports and writer is None:
                            try:
                                writer = os.open(env_pipe, os.O_WRONLY | os.O_NONBLOCK)
                            except OSError as error:
                                if error.errno != errno.ENXIO:
                                    raise
                        if writer is not None:
                            try:
                                exports = exports[os.write(writer, exports):]
                            except BlockingIOError:
                                pass
                            if not exports:
                                os.close(writer)
                                writer = None
                        finished = done.exists()
                        pending += stream.read()
                        *lines, pending = pending.split(b"\n")
                        for line in lines:
                            yield line.decode(errors="replace")
                        if finished:
                            if pending:
                                yield pending.decode(errors="replace")
                            yield int(done.read_text(encoding="utf-8"))
                            return
                        if ticks % 20 == 0:
                            _, panes = await self._command("list-panes", "-a", "-F", "#{pane_id}", check=False)
                            if shell.pane_id not in panes.splitlines():
                                raise RuntimeError("Agent tmux window exited before reporting a turn status")
                        ticks += 1
                        await asyncio.sleep(self.poll_interval)
            finally:
                if writer is not None:
                    os.close(writer)

    async def close(self, shell):
        await self._command("kill-pane", "-t", shell.pane_id, check=False)

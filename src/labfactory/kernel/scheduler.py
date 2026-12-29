import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from uuid import uuid4

from labfactory.adapters.harness import Turn
from labfactory.adapters.runner import AgentShell
from labfactory.kernel.tracker import Tracker
from labfactory.kernel.workspace import Workspace


logger = logging.getLogger(__name__)
DELTA_INTERVAL = 0.15
SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", re.IGNORECASE)


@dataclass
class ActiveTurn:
    task: asyncio.Task | None = None
    shell: object = None  # set while the harness command runs
    canceled_by: str | None = None
    finished: bool = False


def _redact(value, secrets):
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[REDACTED]")
        return value
    if isinstance(value, dict):
        return {key: _redact(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item, secrets) for item in value]
    return value


class TurnLog:
    """Appends one turn's events to the transcript, batching text fragments."""

    def __init__(self, workspace, agent_id, turn_id):
        self.workspace = workspace
        self.agent_id = agent_id
        self.turn_id = turn_id
        self.secrets = ()
        self._delta = ""
        self._timer = None

    def emit(self, event):
        if event["type"] == "delta":
            self._delta += event["text"]
            if self._timer is None:
                self._timer = asyncio.get_running_loop().call_later(DELTA_INTERVAL, self.flush)
            return
        self.flush()
        self._append(event)

    def flush(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._delta:
            text, self._delta = self._delta, ""
            self._append({"type": "delta", "text": text})

    def _append(self, event):
        self.workspace.append_event(
            self.agent_id, {**_redact(event, self.secrets), "turn_id": self.turn_id}
        )


class Scheduler:
    def __init__(self, store, runner, harnesses, *, agent_env=None, poll_interval=0.2):
        self.store = store
        self.runner = runner
        self.harnesses = harnesses
        self.tracker = Tracker(store)
        self.agent_env = agent_env or (lambda agent: {})
        self.poll_interval = poll_interval
        self._shells = {}
        self._tasks = set()
        self._turns = {}
        self._commit_locks = {}
        self._stopping = False

    def poll(self, *, now=None):
        now = time.time() if now is None else now
        agents = self.store.rows(
            """SELECT agent.*, lab.workspace_path FROM agent JOIN lab ON lab.id = agent.lab_id
               WHERE agent.state = 'idle' AND lab.state = 'active'
               AND EXISTS (SELECT 1 FROM message WHERE to_agent_id = agent.id
                           AND turn_id IS NULL AND deliver_at <= ?)""",
            (now,),
        )
        tasks = []
        for agent in agents:
            turn_id = uuid4().hex
            with self.store.transaction():
                messages = self.store.rows(
                    """SELECT * FROM message WHERE to_agent_id = ? AND turn_id IS NULL
                       AND deliver_at <= ? ORDER BY deliver_at, rowid""",
                    (agent["id"], now),
                )
                self.store.update("agent", agent["id"], state="running")
                self.store.insert(
                    "turn", id=turn_id, agent_id=agent["id"], started_at=now, status="running"
                )
                self.store.execute(
                    "UPDATE message SET turn_id = ? WHERE to_agent_id = ? "
                    "AND turn_id IS NULL AND deliver_at <= ?",
                    (turn_id, agent["id"], now),
                )
            active = self._turns[agent["id"]] = ActiveTurn()
            task = active.task = asyncio.create_task(self._run_turn(agent, turn_id, messages, active))
            self._tasks.add(task)
            task.add_done_callback(self._task_done)
            tasks.append(task)
        return tasks

    def _task_done(self, task):
        self._tasks.discard(task)
        if not task.cancelled() and (error := task.exception()):
            logger.error("Could not finish turn work", exc_info=error)

    async def run_once(self, *, now=None):
        await asyncio.gather(*self.poll(now=now))

    def recover(self):
        """Settle turns that a killed server left running, so that their agents can run again."""
        now = time.time()
        for turn in self.store.rows(
            """SELECT turn.id, turn.agent_id, agent.state, agent.kind, lab.workspace_path
               FROM turn JOIN agent ON agent.id = turn.agent_id JOIN lab ON lab.id = agent.lab_id
               WHERE turn.status = 'running'"""
        ):
            TurnLog(Workspace(turn["workspace_path"]), turn["agent_id"], turn["id"]).emit(
                {"type": "error", "message": "The Factory stopped during this turn. Send a message to continue."}
            )
            with self.store.transaction():
                self.store.update("turn", turn["id"], status="failed", ended_at=now)
                if turn["state"] == "running":
                    self.store.update("agent", turn["agent_id"], state="idle")
                    if turn["kind"] == "session":
                        self._report(turn["agent_id"], now,
                                     "Session was interrupted by a Factory restart. "
                                     "Send it a message to continue, or close it.")

    async def serve(self):
        try:
            self.recover()
            while True:
                self.poll()
                await asyncio.sleep(self.poll_interval)
        finally:
            await self.shutdown()

    async def shutdown(self):
        self._stopping = True
        shells, self._shells = self._shells, {}
        await asyncio.gather(*(self.runner.close(shell) for shell in shells.values()))
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def close_shell(self, agent_id):
        shell = self._shells.pop(agent_id, None)
        if shell is not None:
            await self.runner.close(shell)

    async def cancel(self, agent_id, by, *, timeout=8.0):
        """Stop an agent's current turn and wait for it to settle. False if none is running."""
        turn = self._turns.get(agent_id)
        if turn is None or turn.finished:
            return False
        first, turn.canceled_by = turn.canceled_by is None, turn.canceled_by or by
        if first and turn.shell is not None:
            interrupt = asyncio.create_task(self.runner.cancel(turn.shell))
            self._tasks.add(interrupt)
            interrupt.add_done_callback(self._task_done)
        await asyncio.wait({turn.task}, timeout=timeout)
        return True

    def _report(self, agent_id, at, body):
        """Message the nearest owner that is still open, falling back to the Lab's PI."""
        agent = self.store.get("agent", agent_id)
        owner = self.store.get("agent", agent["parent_id"]) if agent["parent_id"] else None
        while owner and owner["state"] == "closed":
            owner = self.store.get("agent", owner["parent_id"]) if owner["parent_id"] else None
        owner_id = owner["id"] if owner else self.store.get("lab", agent["lab_id"])["pi_agent_id"]
        self.store.insert(
            "message", id=uuid4().hex, to_agent_id=owner_id, deliver_at=at, turn_id=None,
            body=body, **{"from": agent_id},
        )

    def _turn_usage(self, agent, total):
        """Split a harness's running thread total into this turn's share."""
        previous = {}
        if agent["harness_session_id"]:
            rows = self.store.rows(
                """SELECT usage FROM turn WHERE agent_id = ? AND usage IS NOT NULL AND usage != '{}'
                   ORDER BY started_at DESC, rowid DESC LIMIT 1""", (agent["id"],)
            )
            if rows:
                previous = json.loads(rows[0]["usage"])
                previous = previous.get("thread_total", previous)
        return {
            key: max(0, value - (previous.get(key) or 0)) if isinstance(value, (int, float)) else value
            for key, value in total.items()
        }

    async def _run_turn(self, agent, turn_id, messages, active):
        try:
            await self._execute(agent, turn_id, messages, active)
        finally:
            if self._turns.get(agent["id"]) is active:
                del self._turns[agent["id"]]

    async def _execute(self, agent, turn_id, messages, active):
        agent_id = agent["id"]
        workspace = Workspace(agent["workspace_path"])
        resume_id = agent["harness_session_id"]
        usage, model, final_text = {}, None, ""
        reported_cost_usd = None
        failed, failure = False, ""

        log = TurnLog(workspace, agent_id, turn_id)
        emit = log.emit

        try:
            env = {}
            for values in self.store.provider_environments().values():
                env.update(values)
            env.update(self.agent_env(agent))
            log.secrets = sorted(
                (value for name, value in env.items() if SECRET_NAME.search(name) and len(value) >= 8),
                key=len, reverse=True,
            )
            for message in messages:
                emit({"type": "message", "from": message["from"], "text": message["body"]})
            emit({"type": "status", "status": "running"})
            harness = self.harnesses[agent["harness"]]
            prompt = "\n\n".join(f'From {message["from"]}:\n{message["body"]}' for message in messages)
            command = harness.command(Turn(
                prompt, workspace.path, workspace.agent_dir(agent_id) / "BOT.md", resume_id, env
            ))
            model = command.model
            if agent_id in self._shells and not await self.runner.alive(self._shells[agent_id]):
                await self.close_shell(agent_id)
            if agent_id not in self._shells:
                self._shells[agent_id] = await self.runner.open(AgentShell(agent_id, workspace.path))
            if (self._stopping or self.store.get("agent", agent_id)["state"] == "closed"
                    or self.store.get("lab", agent["lab_id"])["state"] != "active"):
                await self.close_shell(agent_id)
                raise RuntimeError("Agent or Lab was stopped")
            env.update(command.env)
            exit_code = None
            if active.canceled_by is None:
                active.shell = self._shells[agent_id]
                async for output in self.runner.run(active.shell, command.argv, env=env):
                    if isinstance(output, int):
                        exit_code = output
                        active.finished = True
                        continue
                    for event in harness.parse(output):
                        if event["type"] == "error" and active.canceled_by is not None:
                            continue  # the harness reporting its own interruption
                        if event.pop("cumulative", False):
                            usage["thread_total"] = event["usage"]
                            event["usage"] = self._turn_usage(agent, event["usage"])
                        emit(event)
                        match event["type"]:
                            case "text":
                                final_text = event["text"]
                            case "usage":
                                usage.update(event["usage"])
                                model = event.get("model") or model
                                if "reported_cost_usd" in event:
                                    reported_cost_usd = event["reported_cost_usd"]
                            case "session":
                                resume_id = event["resume_id"]
                            case "error":
                                failed, failure = True, event["message"]
            if exit_code != 0 and active.canceled_by is None:
                failed = True
                detail = ""
                if (get_stderr := getattr(self.runner, "last_stderr", None)) and agent_id in self._shells:
                    detail = get_stderr(self._shells[agent_id])
                    for values in self.store.provider_environments().values():
                        for secret in values.values():
                            if secret and len(secret) > 4:
                                detail = detail.replace(secret, "[REDACTED]")
                    detail = detail[-600:].strip()
                msg = f"Turn exited with status {exit_code}" + (f"\n{detail}" if detail else "")
                failure = failure or msg
                emit({"type": "error", "message": msg})
        except Exception as error:
            await self.close_shell(agent_id)
            failed = active.canceled_by is None
            if failed:
                failure = f"Could not run turn ({type(error).__name__})"
                emit({"type": "error", "message": failure})
        active.finished = True
        canceled = active.canceled_by is not None
        if canceled:
            failed = False
            emit({"type": "canceled", "by": active.canceled_by})
        status = "canceled" if canceled else "failed" if failed else "completed"
        emit({"type": "status", "status": status})

        try:
            async with self._commit_locks.setdefault(agent["lab_id"], asyncio.Lock()):
                await asyncio.to_thread(workspace.commit, f"Turn {turn_id}")
        except Exception as error:
            failed, status = True, "failed"
            failure = f"Could not commit workspace ({type(error).__name__})"
            emit({"type": "error", "message": failure})

        ended = time.time()
        is_session = agent["kind"] == "session"
        with self.store.transaction():
            self.tracker.record_turn(
                agent, turn_id, usage, model, at=ended, status=status,
                reported_cost_usd=reported_cost_usd,
            )
            current = self.store.get("agent", agent_id)
            # A Session closes once its inbox is empty. A canceled one waits to be redirected.
            pending = self.store.rows(
                "SELECT 1 FROM message WHERE to_agent_id = ? AND turn_id IS NULL LIMIT 1", (agent_id,)
            )
            finished = is_session and not canceled and not pending
            closed = current["state"] == "closed" or finished
            self.store.update(
                "agent", agent_id, state="closed" if closed else "idle", harness_session_id=resume_id,
            )
            last = f"\n\nIts last message:\n{final_text}" if final_text else ""
            if canceled:
                if is_session and not closed and not pending and active.canceled_by != agent["parent_id"]:
                    self._report(agent_id, ended, "Session was canceled before it finished. "
                                 f"Send it a message to continue, or close it.{last}")
            elif is_session and (finished or closed):
                if failed and current["state"] == "closed":
                    failure = "it was closed before it finished"
                self._report(agent_id, ended, f"Session failed: {failure}{last}" if failed
                             else final_text or "Session closed without a final message.")
        if closed:
            await self.close_shell(agent_id)

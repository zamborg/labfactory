import asyncio
import logging
import time
from uuid import uuid4

from labfactory.adapters.harness import Turn
from labfactory.adapters.runner import AgentShell
from labfactory.kernel.tracker import Tracker
from labfactory.kernel.workspace import Workspace


logger = logging.getLogger(__name__)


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
            task = asyncio.create_task(self._run_turn(agent, turn_id, messages))
            self._tasks.add(task)
            task.add_done_callback(self._task_done)
            tasks.append(task)
        return tasks

    def _task_done(self, task):
        self._tasks.discard(task)
        if not task.cancelled() and (error := task.exception()):
            logger.error("Could not finalize a turn", exc_info=error)

    async def run_once(self, *, now=None):
        await asyncio.gather(*self.poll(now=now))

    async def serve(self):
        try:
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

    async def _run_turn(self, agent, turn_id, messages):
        agent_id = agent["id"]
        workspace = Workspace(agent["workspace_path"])
        resume_id = agent["harness_session_id"]
        usage, model, final_text = {}, None, ""
        reported_cost_usd = None
        failed = False

        def emit(event):
            workspace.append_event(agent_id, {**event, "turn_id": turn_id})

        try:
            for message in messages:
                emit({"type": "message", "from": message["from"], "text": message["body"]})
            harness = self.harnesses[agent["harness"]]
            prompt = "\n\n".join(f'From {message["from"]}:\n{message["body"]}' for message in messages)
            command = harness.command(Turn(
                prompt, workspace.path, workspace.agent_dir(agent_id) / "BOT.md", resume_id
            ))
            model = command.model
            if agent_id not in self._shells:
                self._shells[agent_id] = await self.runner.open(AgentShell(agent_id, workspace.path))
            if (self._stopping or self.store.get("agent", agent_id)["state"] == "closed"
                    or self.store.get("lab", agent["lab_id"])["state"] != "active"):
                await self.close_shell(agent_id)
                raise RuntimeError("Agent or Lab was stopped")
            env = {}
            for values in self.store.provider_environments().values():
                env.update(values)
            env.update(self.agent_env(agent))
            env.update(command.env)
            exit_code = None
            async for output in self.runner.run(self._shells[agent_id], command.argv, env=env):
                if isinstance(output, int):
                    exit_code = output
                    continue
                for event in harness.parse(output):
                    emit(event)
                    match event["type"]:
                        case "text":
                            final_text = event["text"]
                        case "usage":
                            usage.update(event["usage"])
                            model = event.get("model") or model
                            if "reported_cost_usd" in event:
                                reported_cost_usd = event["reported_cost_usd"]
                        case "done":
                            resume_id = event.get("resume_id") or resume_id
                        case "error":
                            failed = True
            if exit_code != 0:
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
                emit({"type": "error", "message": msg})
        except Exception as error:
            failed = True
            emit({"type": "error", "message": f"Could not run turn ({type(error).__name__})"})

        try:
            async with self._commit_locks.setdefault(agent["lab_id"], asyncio.Lock()):
                await asyncio.to_thread(workspace.commit, f"Turn {turn_id}")
        except Exception as error:
            failed = True
            emit({"type": "error", "message": f"Could not commit workspace ({type(error).__name__})"})

        ended = time.time()
        is_session = agent["kind"] == "session"
        with self.store.transaction():
            self.tracker.record_turn(
                agent, turn_id, usage, model, at=ended, status="failed" if failed else "completed",
                reported_cost_usd=reported_cost_usd,
            )
            current = self.store.get("agent", agent_id)
            self.store.update(
                "agent", agent_id, state="closed" if is_session or current["state"] == "closed" else "idle",
                harness_session_id=resume_id,
            )
            if is_session and agent["parent_id"]:
                self.store.insert(
                    "message", id=uuid4().hex, to_agent_id=agent["parent_id"],
                    deliver_at=ended, turn_id=None, body=final_text or (
                        "Session failed without a final message." if failed
                        else "Session closed without a final message."
                    ), **{"from": agent_id},
                )
        if is_session or current["state"] == "closed":
            await self.close_shell(agent_id)

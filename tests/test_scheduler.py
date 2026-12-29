import asyncio
import json

from labfactory.adapters.harness import Command
from labfactory.kernel.scheduler import Scheduler


class FakeHarness:
    def __init__(self):
        self.turns = []

    def command(self, turn):
        self.turns.append(turn)
        return Command(("fake",), model="example")

    def parse(self, line):
        return [json.loads(line)]


class FakeRunner:
    def __init__(self):
        self.opened = []
        self.closed = []
        self.runs = []
        self.exit_code = 0

    async def open(self, agent):
        self.opened.append(agent)
        return agent

    async def run(self, shell, argv, *, env=None):
        self.runs.append((shell, argv, env))
        for event in (
            {"type": "text", "text": "Final report"},
            {"type": "usage", "usage": {"input_tokens": 200}},
            {"type": "session", "resume_id": "next"},
        ):
            yield json.dumps(event)
        yield self.exit_code

    async def alive(self, shell):
        return getattr(self, "is_alive", True)

    def last_stderr(self, shell):
        return getattr(self, "stderr_text", "")

    async def close(self, shell):
        self.closed.append(shell.agent_id)


def message(store, ident, agent, deliver_at, body):
    store.insert("message", id=ident, to_agent_id=agent, body=body, deliver_at=deliver_at,
                 **{"from": "human"})


def test_scheduler_drains_due_messages_reuses_shell_and_commits_each_turn(factory):
    store, workspace = factory
    harness, runner = FakeHarness(), FakeRunner()
    scheduler = Scheduler(store, runner, {"fake": harness}, agent_env=lambda agent: {"AGENT": agent["id"]})

    async def scenario():
        with store.transaction():
            message(store, "first", "pi", 1, "First")
            message(store, "second", "pi", 2, "Second")
            message(store, "timer", "pi", 4, "Timer")
            store.put_provider("models", "model", {"TEST_VAR": "dummy"}, "", {"example": {"input_tokens": 5}})
            store.update("lab", "lab", state="paused")
        await scheduler.run_once(now=3)
        assert not runner.runs
        with store.transaction():
            store.update("lab", "lab", state="active")
        await scheduler.run_once(now=3)
        assert len(runner.runs) == 1
        assert runner.runs[0][2] == {"TEST_VAR": "dummy", "AGENT": "pi"}
        assert harness.turns[0].prompt == "From human:\nFirst\n\nFrom human:\nSecond"
        assert harness.turns[0].role_file == workspace.agent_dir("pi") / "BOT.md"
        assert store.get("message", "first")["turn_id"] == store.get("message", "second")["turn_id"]
        assert store.get("message", "timer")["turn_id"] is None
        assert store.get("agent", "pi")["state"] == "idle"
        assert scheduler.tracker.spent("lab")["tokens"] == 0.001
        await scheduler.run_once(now=3)
        assert len(runner.runs) == 1
        await scheduler.run_once(now=4)
        assert len(runner.runs) == 2
        assert len(runner.opened) == 1
        assert harness.turns[1].resume_id == "next"
        assert workspace._git("rev-list", "--count", "HEAD").strip() == "2"
        assert workspace._git("status", "--porcelain") == ""
        assert len(store.rows("SELECT * FROM usage")) == 2
        await scheduler.shutdown()

    asyncio.run(scenario())
    assert runner.closed == ["pi"]


def test_session_can_report_to_parent_session_even_on_exit_error(factory):
    store, workspace = factory
    runner = FakeRunner()
    runner.exit_code = 3
    runner.stderr_text = "auth failed with secret-token-value"
    scheduler = Scheduler(store, runner, {"fake": FakeHarness()})
    with store.transaction():
        store.put_provider("secret", "model", {"API_KEY": "secret-token-value"}, "")
        for agent_id, parent_id in (("parent", "pi"), ("child", "parent")):
            workspace.create_agent(agent_id, agent_id)
            store.insert("agent", id=agent_id, lab_id="lab", kind="session", parent_id=parent_id,
                         name=agent_id, harness="fake", state="idle")
        message(store, "work", "child", 1, "Log a run")
    asyncio.run(scheduler.run_once(now=2))
    assert store.get("agent", "child")["state"] == "closed"
    assert runner.closed == ["child"]
    assert store.rows("SELECT status FROM turn") == [{"status": "failed"}]
    assert store.rows('SELECT "from", body, turn_id FROM message WHERE to_agent_id = "parent"') == [
        {"from": "child", "turn_id": None, "body": "Session failed: Turn exited with status 3\n"
         "auth failed with [REDACTED]\n\nIts last message:\nFinal report"}
    ]
    transcript = (workspace.agent_dir("child") / "transcript.jsonl").read_text()
    assert "Turn exited with status 3" in transcript
    assert "auth failed with [REDACTED]" in transcript
    assert "secret-token-value" not in transcript


def test_scheduler_records_reported_spend_from_usage_event(factory):
    store, _ = factory

    class ReportingHarness(FakeHarness):
        def parse(self, line):
            events = super().parse(line)
            for event in events:
                if event["type"] == "usage":
                    event["reported_cost_usd"] = 0.025
            return events

    with store.transaction():
        message(store, "work", "pi", 1, "Run a turn")
    scheduler = Scheduler(store, FakeRunner(), {"fake": ReportingHarness()})
    asyncio.run(scheduler.run_once(now=2))
    assert scheduler.tracker.spent("lab")["tokens"] == 0.025


class BlockingRunner(FakeRunner):
    """Streams its events, then waits for a cancel."""

    def __init__(self, *events):
        super().__init__()
        self.events = events
        self.waiting = asyncio.Event()
        self.interrupted = asyncio.Event()

    async def run(self, shell, argv, *, env=None):
        self.runs.append((shell, argv, env))
        for event in self.events:
            yield json.dumps(event)
        self.waiting.set()
        await self.interrupted.wait()
        yield json.dumps({"type": "error", "message": "interrupted"})
        yield 130

    async def cancel(self, shell):
        self.interrupted.set()


def transcript(workspace, agent_id):
    return [json.loads(line) for line in (workspace.agent_dir(agent_id) / "transcript.jsonl").read_text().splitlines()]


def test_events_reach_the_transcript_during_the_turn_and_cancel_runs_the_next_message(factory):
    store, workspace = factory

    async def scenario():
        runner = BlockingRunner(
            {"type": "session", "resume_id": "thread"}, {"type": "delta", "text": "Hel"}, {"type": "delta", "text": "lo"},
        )
        harness = FakeHarness()
        scheduler = Scheduler(store, runner, {"fake": harness}, agent_env=lambda agent: {"LF_TOKEN": "token-value-1"})
        with store.transaction():
            message(store, "first", "pi", 1, "Print token-value-1")
        assert not await scheduler.cancel("pi", "human")
        turn = scheduler.poll(now=2)[0]
        await runner.waiting.wait()
        await asyncio.sleep(0.3)
        live = transcript(workspace, "pi")
        assert [event["type"] for event in live] == ["message", "status", "session", "delta"]
        assert live[0]["text"] == "Print [REDACTED]"
        assert live[-1]["text"] == "Hello"
        with store.transaction():
            message(store, "second", "pi", 3, "Do this instead")
        assert await scheduler.cancel("pi", "human")
        assert turn.done()
        assert not await scheduler.cancel("pi", "human")
        assert [event for event in transcript(workspace, "pi")[4:]] == [
            {"type": "canceled", "by": "human", "turn_id": live[0]["turn_id"]},
            {"type": "status", "status": "canceled", "turn_id": live[0]["turn_id"]},
        ]
        assert store.rows("SELECT status FROM turn") == [{"status": "canceled"}]
        assert store.get("agent", "pi")["state"] == "idle"

        scheduler.runner = FakeRunner()
        await scheduler.run_once(now=4)
        assert harness.turns[-1].resume_id == "thread"
        assert "Do this instead" in harness.turns[-1].prompt
        assert len(runner.opened) == 1 and not scheduler.runner.opened
        assert transcript(workspace, "pi")[-1]["status"] == "completed"
        assert workspace._git("status", "--porcelain") == ""

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_cancel_before_the_harness_starts_and_canceled_session_stays_open(factory):
    store, workspace = factory
    workspace.create_agent("child", "child")
    with store.transaction():
        store.insert("agent", id="child", lab_id="lab", kind="session", parent_id="pi", name="child",
                     harness="fake", state="idle")
        message(store, "work", "child", 1, "Work")
        store.update("lab", "lab", state="active")

    async def scenario():
        runner = FakeRunner()
        scheduler = Scheduler(store, runner, {"fake": FakeHarness()})
        scheduler.poll(now=2)
        assert await scheduler.cancel("child", "human")
        assert runner.runs == []
        assert store.get("agent", "child")["state"] == "idle"
        assert "canceled before it finished" in store.rows("SELECT body FROM message WHERE to_agent_id = 'pi'")[0]["body"]

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_cumulative_usage_is_split_between_turns(factory):
    store, workspace = factory
    totals = iter(({"input_tokens": 100, "output_tokens": 10}, {"input_tokens": 250, "output_tokens": 30}))

    class CumulativeHarness(FakeHarness):
        def parse(self, line):
            events = super().parse(line)
            for event in events:
                if event["type"] == "usage":
                    event.update(usage=next(totals), cumulative=True)
            return events

    scheduler = Scheduler(store, FakeRunner(), {"fake": CumulativeHarness()})
    for at in (1, 2):
        with store.transaction():
            message(store, str(at), "pi", at, "Go")
        asyncio.run(scheduler.run_once(now=at))
    assert [event["usage"] for event in transcript(workspace, "pi") if event["type"] == "usage"] == [
        {"input_tokens": 100, "output_tokens": 10}, {"input_tokens": 150, "output_tokens": 20},
    ]
    assert scheduler.tracker.tokens("lab") == {"input": 250, "output": 30, "total": 280}


def test_recover_settles_turns_left_by_a_killed_server(factory):
    store, workspace = factory
    with store.transaction():
        store.insert("turn", id="lost", agent_id="pi", started_at=1, status="running")
        store.update("agent", "pi", state="running")
    Scheduler(store, FakeRunner(), {}).recover()
    assert store.get("agent", "pi")["state"] == "idle"
    assert store.get("turn", "lost")["status"] == "failed"
    assert "Factory stopped" in transcript(workspace, "pi")[-1]["message"]


def add_session(store, workspace, agent_id, parent_id, **fields):
    workspace.create_agent(agent_id, agent_id)
    store.insert("agent", **{"id": agent_id, "lab_id": "lab", "kind": "session", "parent_id": parent_id,
                             "name": agent_id, "harness": "fake", "state": "idle", **fields})


def test_session_drains_its_inbox_before_it_reports_and_closes(factory):
    store, workspace = factory
    with store.transaction():
        add_session(store, workspace, "child", "pi")
        message(store, "work", "child", 1, "Work")

    class CorrectedRunner(FakeRunner):
        async def run(self, shell, argv, *, env=None):
            if not self.runs:
                with store.transaction():
                    message(store, "correction", "child", 2, "Correction")
            async for item in super().run(shell, argv, env=env):
                yield item

    harness, runner = FakeHarness(), CorrectedRunner()
    scheduler = Scheduler(store, runner, {"fake": harness})
    asyncio.run(scheduler.run_once(now=1))
    assert store.get("agent", "child")["state"] == "idle"
    assert store.rows("SELECT 1 FROM message WHERE to_agent_id = 'pi'") == []
    asyncio.run(scheduler.run_once(now=2))
    assert "Correction" in harness.turns[1].prompt
    assert store.get("agent", "child")["state"] == "closed"
    assert store.rows("SELECT body FROM message WHERE to_agent_id = 'pi'") == [{"body": "Final report"}]


def test_late_report_goes_to_the_nearest_open_owner(factory):
    store, workspace = factory
    with store.transaction():
        add_session(store, workspace, "bot", "pi", kind="bot")
        add_session(store, workspace, "parent", "bot", state="closed")
        add_session(store, workspace, "child", "parent")
        add_session(store, workspace, "orphan", None)
        message(store, "one", "child", 1, "Work")
        message(store, "two", "orphan", 1, "Work")
    scheduler = Scheduler(store, FakeRunner(), {"fake": FakeHarness()})
    asyncio.run(scheduler.run_once(now=1))
    assert store.rows('SELECT "from", to_agent_id FROM message WHERE turn_id IS NULL ORDER BY "from"') == [
        {"from": "child", "to_agent_id": "bot"}, {"from": "orphan", "to_agent_id": "pi"},
    ]


def test_dead_shell_is_replaced_and_a_crashed_one_is_dropped(factory):
    store, _ = factory
    runner = FakeRunner()
    scheduler = Scheduler(store, runner, {"fake": FakeHarness()})

    async def turn(at):
        with store.transaction():
            message(store, str(at), "pi", at, "Go")
        await scheduler.run_once(now=at)
        return store.rows("SELECT status FROM turn ORDER BY rowid DESC LIMIT 1")[0]["status"]

    async def scenario():
        assert await turn(1) == "completed"
        runner.is_alive = False
        assert await turn(2) == "completed"
        assert (len(runner.opened), runner.closed) == (2, ["pi"])
        runner.is_alive = True

        async def crash(shell, argv, *, env=None):
            raise RuntimeError("pane exited")
            yield

        runner.run = crash
        assert await turn(3) == "failed"
        del runner.run
        assert await turn(4) == "completed"
        assert (len(runner.opened), runner.closed) == (3, ["pi", "pi"])

    asyncio.run(scenario())

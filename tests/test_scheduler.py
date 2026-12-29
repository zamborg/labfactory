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
            {"type": "done", "resume_id": "next"},
        ):
            yield json.dumps(event)
        yield self.exit_code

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
        {"from": "child", "body": "Final report", "turn_id": None}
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

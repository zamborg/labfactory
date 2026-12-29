import pytest

from labfactory.kernel.tracker import Tracker


def test_grants_include_fixed_allocations_and_elapsed_refills(factory):
    store, _ = factory
    tracker = Tracker(store)
    assert tracker.budget("lab", at=0) == {"tokens": 0, "compute": 0}
    with store.transaction():
        for grant_id, envelope, amount, starts, rate in (
            ("1", "tokens", 2, 0, None), ("2", "tokens", 4, 43200, 6),
            ("3", "compute", 8, 0, 4), ("4", "compute", 999, 86401, None),
        ):
            store.insert(
                "grant", id=grant_id, lab_id="lab", envelope=envelope, amount_usd=amount,
                starts_at=starts, rate_usd_per_day=rate,
            )
    assert tracker.budget("lab", at=86400) == {"tokens": 9, "compute": 12}


def test_tracker_prices_by_model_and_preserves_usage_without_price(factory):
    store, _ = factory
    tracker = Tracker(store)
    with store.transaction():
        store.put_provider("models", "model", {}, "", {"example": {"input_tokens": 3, "output_tokens": 15}})
        store.put_provider("machine", "compute", {}, "")
        for turn_id in ("priced", "unknown"):
            store.insert("turn", id=turn_id, agent_id="pi", started_at=1, status="running")
        agent = store.get("agent", "pi")
        assert tracker.record_turn(
            agent, "priced", {"input_tokens": 500, "output_tokens": 100}, "example", at=2, status="completed"
        ) == pytest.approx(0.003)
        assert tracker.record_turn(
            agent, "unknown", {"input_tokens": 27}, None, at=3, status="failed"
        ) == 0
    tracker.record_compute("lab", "machine", 1.5, at=4)
    assert tracker.spent("lab") == {"tokens": pytest.approx(0.003), "compute": 1.5}
    assert tracker.spent("lab", agent_id="pi")["compute"] == 0
    assert tracker.tokens("lab") == {"input": 527, "output": 100, "total": 627}
    assert tracker.tokens("lab", agent_id="pi") == {"input": 527, "output": 100, "total": 627}
    assert store.get("turn", "unknown")["usage"] == '{"input_tokens": 27}'
    assert len(store.rows("SELECT * FROM usage")) == 3


def test_reported_cost_falls_back_only_without_matching_prices(factory):
    store, _ = factory
    tracker = Tracker(store)
    usage = {"input_tokens": 500}
    with store.transaction():
        store.put_provider("models", "model", {}, "", {
            "priced": {"input_tokens": 4}, "free": {"input_tokens": 0},
        })
        store.insert("turn", id="reported", agent_id="pi", started_at=1, status="running")
        assert tracker.record_turn(
            store.get("agent", "pi"), "reported", usage, "unlisted",
            at=2, status="completed", reported_cost_usd=0.025,
        ) == pytest.approx(0.025)
    assert store.get("turn", "reported")["cost_usd"] == pytest.approx(0.025)
    assert tracker.spent("lab")["tokens"] == pytest.approx(0.025)
    assert tracker.cost(usage, "priced", reported_cost_usd=0.025) == pytest.approx(0.002)
    assert tracker.cost(usage, "free", reported_cost_usd=0.025) == 0
    assert tracker.cost(usage, "unlisted") == 0

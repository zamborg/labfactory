import json
import time
from uuid import uuid4


class Tracker:
    def __init__(self, store):
        self.store = store

    def cost(self, usage, model=None, *, reported_cost_usd=None):
        tables = self.store.price_tables()
        rates = next((table[model] for table in tables if model in table), None)
        if rates is None:
            return 0.0 if reported_cost_usd is None else reported_cost_usd
        return sum(usage.get(field, 0) * rate for field, rate in rates.items()) / 1_000_000

    def record_turn(self, agent, turn_id, usage, model, *, at, status, reported_cost_usd=None):
        cost = self.cost(usage, model, reported_cost_usd=reported_cost_usd)
        self.store.update(
            "turn", turn_id, ended_at=at, status=status, usage=json.dumps(usage), cost_usd=cost
        )
        self.store.insert(
            "usage", id=uuid4().hex, lab_id=agent["lab_id"], agent_id=agent["id"],
            envelope="tokens", amount_usd=cost, at=at, turn_id=turn_id, provider=None,
        )
        return cost

    def record_compute(self, lab_id, provider, amount_usd, *, agent_id=None, at=None):
        with self.store.transaction():
            self.store.insert(
                "usage", id=uuid4().hex, lab_id=lab_id, agent_id=agent_id,
                envelope="compute", amount_usd=amount_usd, at=time.time() if at is None else at,
                turn_id=None, provider=provider,
            )

    def budget(self, lab_id, *, at=None):
        now = time.time() if at is None else at
        budget = {"tokens": 0.0, "compute": 0.0}
        for row in self.store.rows(
            'SELECT * FROM "grant" WHERE lab_id = ? AND starts_at <= ?', (lab_id, now)
        ):
            days = (now - row["starts_at"]) / 86400
            budget[row["envelope"]] += row["amount_usd"] + days * (row["rate_usd_per_day"] or 0)
        return budget

    def spent(self, lab_id, *, agent_id=None):
        sql = "SELECT envelope, SUM(amount_usd) AS total FROM usage WHERE lab_id = ?"
        args = (lab_id,)
        if agent_id is not None:
            sql += " AND agent_id = ?"
            args += (agent_id,)
        totals = {"tokens": 0.0, "compute": 0.0}
        totals.update({
            row["envelope"]: row["total"]
            for row in self.store.rows(sql + " GROUP BY envelope", args)
        })
        return totals

    def tokens(self, lab_id, *, agent_id=None):
        sql = (
            "SELECT turn.usage FROM turn JOIN agent ON agent.id = turn.agent_id "
            "WHERE agent.lab_id = ? AND turn.usage IS NOT NULL"
        )
        args = (lab_id,)
        if agent_id is not None:
            sql += " AND turn.agent_id = ?"
            args += (agent_id,)
        input_tokens = 0
        output_tokens = 0
        for row in self.store.rows(sql, args):
            try:
                usage = json.loads(row["usage"])
            except (TypeError, ValueError):
                continue
            if not isinstance(usage, dict):
                continue
            input_tokens += int(usage.get("input_tokens") or 0)
            input_tokens += int(usage.get("cache_creation_input_tokens") or 0)
            input_tokens += int(usage.get("cache_read_input_tokens") or 0)
            output_tokens += int(usage.get("output_tokens") or 0)
        return {"input": input_tokens, "output": output_tokens, "total": input_tokens + output_tokens}

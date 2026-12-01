"""Integer micro-USD reservations with durable, pessimistic usage accounting."""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path

from .store import StagedActionStore


@dataclass(frozen=True)
class Ceilings:
    monthly_usd: str
    daily_usd: str
    job_usd: str
    job_seconds: int
    input_usd_per_million: str
    output_usd_per_million: str

    def __post_init__(self):
        for field in ("monthly_usd", "daily_usd", "job_usd",
                      "input_usd_per_million", "output_usd_per_million"):
            amount = Decimal(str(getattr(self, field)))
            if not amount.is_finite() or amount <= 0 or amount * 1_000_000 != int(amount * 1_000_000):
                raise ValueError("invalid ceiling or token rate")
        if type(self.job_seconds) is not int or self.job_seconds <= 0:
            raise ValueError("invalid wall-clock ceiling")

    @classmethod
    def load(cls, policy):
        return cls(**json.loads((Path(policy) / "ceilings.json").read_text()))

    def micros(self, field):
        return int(Decimal(str(getattr(self, field))) * 1_000_000)


class SpendLedger:
    def __init__(self, path):
        self.store = StagedActionStore(path)
        with self.store._write() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS spend (
                attempt_key TEXT PRIMARY KEY, job_id TEXT NOT NULL,
                day TEXT NOT NULL, month TEXT NOT NULL, reserved INTEGER NOT NULL,
                charged INTEGER, seconds INTEGER NOT NULL, usage_json TEXT,
                input_rate TEXT NOT NULL, output_rate TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS waiting_jobs (
                job_id TEXT PRIMARY KEY, reason TEXT NOT NULL)""")

    def reserve(self, key, job, amount, seconds, ceilings, now=None, connection=None):
        if connection is None:
            with self.store._write() as db:
                return self.reserve(key, job, amount, seconds, ceilings, now, db)
        db = connection
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("timezone required")
        day = now.astimezone(timezone.utc).date().isoformat()
        month = day[:7]
        if type(amount) is not int or amount <= 0 or type(seconds) is not int or seconds <= 0:
            raise ValueError("positive integer reservation required")
        prior = db.execute("SELECT * FROM spend WHERE attempt_key=?", (key,)).fetchone()
        if prior:
            if (prior["job_id"], prior["reserved"], prior["seconds"]) != (job, amount, seconds):
                raise ValueError("attempt reservation mismatch")
            return True
        reason = None
        for column, value, cap in (("job_id", job, ceilings.micros("job_usd")),
                                   ("day", day, ceilings.micros("daily_usd")),
                                   ("month", month, ceilings.micros("monthly_usd"))):
            used = db.execute("SELECT COALESCE(SUM(COALESCE(charged,reserved)),0) FROM spend WHERE "
                              + column + "=?", (value,)).fetchone()[0]
            if used + amount > cap:
                reason = "spend_ceiling"
        used_seconds = db.execute("SELECT COALESCE(SUM(seconds),0) FROM spend WHERE job_id=?", (job,)).fetchone()[0]
        if seconds + used_seconds > ceilings.job_seconds:
            reason = "wall_clock_ceiling"
        if reason:
            db.execute("INSERT OR REPLACE INTO waiting_jobs VALUES (?,?)", (job, reason))
            return False
        db.execute("INSERT INTO spend VALUES (?,?,?,?,?,NULL,?,NULL,?,?)",
                   (key, job, day, month, amount, seconds,
                    str(ceilings.input_usd_per_million), str(ceilings.output_usd_per_million)))
        db.execute("DELETE FROM waiting_jobs WHERE job_id=?", (job,))
        return True

    def reconcile(self, key, usage, elapsed_seconds):
        # Only trusted provider read-back may call this; never expose it on a socket.
        if (set(usage) != {"input_tokens", "output_tokens"}
                or any(type(n) is not int or n < 0 for n in usage.values())
                or type(elapsed_seconds) is not int or elapsed_seconds < 0):
            raise ValueError("invalid provider usage")
        encoded = json.dumps(usage, sort_keys=True)
        with self.store._write() as db:
            row = db.execute("SELECT * FROM spend WHERE attempt_key=?", (key,)).fetchone()
            if row is None:
                raise ValueError("unknown reservation")
            if row["charged"] is not None:
                if row["usage_json"] != encoded or row["seconds"] != elapsed_seconds:
                    raise ValueError("usage already reconciled")
                return row["charged"]
            cost = (Decimal(row["input_rate"]) * usage["input_tokens"]
                    + Decimal(row["output_rate"]) * usage["output_tokens"])
            charged = int(cost.to_integral_value(rounding="ROUND_CEILING"))
            db.execute("UPDATE spend SET charged=?,seconds=?,usage_json=? WHERE attempt_key=?",
                       (charged, elapsed_seconds, encoded, key))
            return charged

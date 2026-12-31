"""Offline evidence for the 'retry semantics' and 'duplicate job protection' gates.

The shipped ``JobStore``, ``Worker`` and table definitions run unchanged on in-memory SQLite with
a manual clock; only PostgreSQL spelling is translated. Locks, RLS and concurrent duplicates need
a real PostgreSQL and stay in ``tests/runtime/test_jobs.py``.
"""

from __future__ import annotations

import importlib
import json
import re
import sqlite3
import sys
import types
import unittest
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import check  # noqa: E402

SCHEMA = json.loads((ROOT / "schema" / "job-execution.v1.schema.json").read_text(encoding="utf-8"))
START = 1_800_000_000
INTERNAL_COLUMNS = {"lease_token", "lease_owner", "fingerprint", "idempotency_key", "operation"}


def _load_runtime() -> tuple[Any, Any, Any]:
    """Import store, worker and migrations without the third-party packages (absent in this CI job)."""

    def stub(name: str, **attributes: Any) -> types.ModuleType:
        module = types.ModuleType(name)
        module.__dict__.update(attributes)
        return module

    stubs = {
        "platform_workflow": stub("platform_workflow", __path__=[str(ROOT / "src" / "platform_workflow")]),
        "platform_backend_core": stub("platform_backend_core", Migration=None),
        "psycopg": stub("psycopg", __path__=[]),
        "psycopg.rows": stub("psycopg.rows", dict_row=None),
        "psycopg.types": stub("psycopg.types", __path__=[]),
        "psycopg.types.json": stub("psycopg.types.json", Jsonb=json.dumps),
    }
    with mock.patch.dict(sys.modules):
        for name in [name for name in sys.modules if name.startswith("platform_workflow.")]:
            del sys.modules[name]
        sys.modules.update(stubs)
        store, worker, migrations = (
            importlib.import_module(f"platform_workflow.{name}") for name in ("store", "worker", "migrations")
        )
    return store, worker, migrations


store, worker, migrations = _load_runtime()


def _to_sqlite(sql: str) -> str:
    for pattern, replacement in (
        (r"::\w+", ""),
        (r"FOR UPDATE( SKIP LOCKED)?", ""),
        (r"=ANY\(%s\)", " IN (SELECT value FROM json_each(%s))"),
        (r"interval '1 second'", "1"),
        (r"\bLEAST\(", "min("),
        (r"DEFAULT (\w+\(\))", r"DEFAULT (\1)"),
        (r"%s", "?"),
    ):
        sql = re.sub(pattern, replacement, sql)
    return sql


def _parameter(value: Any) -> Any:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, list):
        return json.dumps([_parameter(item) for item in value])
    return value


def _column(name: str, value: Any) -> Any:
    if value is None:
        return None
    if name in {"id", "job_id", "workspace_id", "lease_token"}:
        return UUID(value)
    if name in {"payload", "result"}:
        return json.loads(value)
    return value


class SqliteDatabase:
    """Stands in for ``platform_backend_core.Database``; ``now`` is the database clock in seconds."""

    def __init__(self) -> None:
        self.now = START
        self._rows: list[dict[str, Any]] = []
        self._connection = sqlite3.connect(":memory:", isolation_level=None)
        self._add_functions()
        for statement in migrations.SQL.split(";"):
            if statement.strip().startswith(("CREATE TABLE", "CREATE INDEX")):
                self._connection.execute(_to_sqlite(statement))

    def _add_functions(self) -> None:
        create = self._connection.create_function
        create("clock_timestamp", 0, lambda: self.now)
        create("gen_random_uuid", 0, lambda: str(uuid4()))
        create("octet_length", 1, lambda text: None if text is None else len(text.encode()), deterministic=True)
        create("power", 2, pow, deterministic=True)
        create("hashtextextended", 2, lambda text, seed: 0)
        create("pg_advisory_xact_lock", 1, lambda key: None)

    def close(self) -> None:
        self._connection.close()

    @contextmanager
    def transaction(self, workspace: UUID):
        self._connection.execute("BEGIN")
        try:
            yield self
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        self._connection.execute("COMMIT")

    @contextmanager
    def cursor(self, row_factory: Any = None):
        yield self

    def execute(self, sql: str, parameters: tuple[Any, ...] = ()) -> None:
        cursor = self._connection.execute(_to_sqlite(sql), [_parameter(value) for value in parameters])
        names = [column[0] for column in cursor.description or ()]
        self._rows = [{name: _column(name, value) for name, value in zip(names, row)} for row in cursor.fetchall()]

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[dict[str, Any]]:
        return self._rows


class JobExecutionCase(unittest.TestCase):
    def setUp(self) -> None:
        self.database = SqliteDatabase()
        self.addCleanup(self.database.close)
        self.store = store.JobStore(self.database)
        self.principal = types.SimpleNamespace(
            workspace=uuid4(), scopes=frozenset({"jobs:read", "jobs:write", "jobs:work"})
        )
        self.calls: list[dict[str, Any]] = []

    def enqueue(self, key: str = "invoice-1", **changes: Any) -> dict[str, Any]:
        request: dict[str, Any] = {"queue": "default", "job_type": "echo", "payload": {"x": 1}, **changes}
        return self.store.enqueue(self.principal, key=key, **request)

    def run_once(self, *, fail: bool = False) -> bool:
        def handler(payload: dict[str, Any]) -> dict[str, Any]:
            self.calls.append(payload)
            if fail:
                raise RuntimeError("provider failure")
            return {"ok": True}

        return worker.Worker(self.store, self.principal, {"echo": handler}, owner="offline").run_once()

    def job(self, job_id: UUID) -> dict[str, Any]:
        """Read the job and require its public form to match job-execution.v1."""

        row = self.store.get(self.principal, job_id)
        public = {name: value for name, value in row.items() if name not in INTERNAL_COLUMNS}
        for name in ("id", "workspace_id"):
            public[name] = str(public[name])
        for name in ("run_at", "lease_until", "created_at", "updated_at"):
            if public[name] is not None:
                public[name] = datetime.fromtimestamp(public[name], UTC).isoformat()
        self.assertEqual(check.validate_schema(public, SCHEMA, SCHEMA), [])
        return row


class RetryTests(JobExecutionCase):
    def test_retry_delay_is_exponential_and_bounded(self):
        policy = SCHEMA["x-retry-policy"]
        job_id = self.enqueue(max_attempts=15)["id"]
        delays = []
        for attempt in range(1, 15):
            self.assertTrue(self.run_once(fail=True))
            job = self.job(job_id)
            self.assertEqual((job["status"], job["attempts"]), ("queued", attempt))
            delays.append(job["run_at"] - self.database.now)
            self.database.now = job["run_at"] - 1
            self.assertFalse(self.run_once(), "retried before its delay passed")
            self.database.now = job["run_at"]
        self.assertEqual(delays, [min(policy["max_delay_seconds"], policy["factor"] ** n) for n in range(1, 15)])
        self.assertEqual(delays[:3], [2, 4, 8])
        self.assertEqual(delays[-3:], [3600, 3600, 3600])

    def test_retry_stops_as_dead_after_max_attempts(self):
        job_id = self.enqueue()["id"]
        max_attempts = SCHEMA["properties"]["max_attempts"]["default"]
        for _ in range(max_attempts):
            self.assertTrue(self.run_once(fail=True))
            self.database.now += 3600
        job = self.job(job_id)
        self.assertEqual((job["status"], job["attempts"]), ("dead", max_attempts))
        self.assertEqual(job["error_code"], "handler_failed")
        self.database.now += 365 * 86400
        self.assertFalse(self.run_once())
        self.assertEqual(len(self.calls), max_attempts)
        attempts = self.store.attempts(self.principal, job_id)
        self.assertEqual([row["outcome"] for row in attempts], ["failed"] * max_attempts)

    def test_retry_can_succeed_and_then_stops(self):
        job_id = self.enqueue()["id"]
        self.run_once(fail=True)
        self.database.now += 2
        self.assertTrue(self.run_once())
        self.assertEqual(self.job(job_id)["status"], "succeeded")
        self.database.now += 86400
        self.assertFalse(self.run_once())
        self.assertEqual(len(self.calls), 2)

    def test_retry_max_attempts_is_limited_to_the_schema_range(self):
        limits = SCHEMA["properties"]["max_attempts"]
        for value in (limits["minimum"] - 1, limits["maximum"] + 1):
            with self.subTest(value=value), self.assertRaises(store.InvalidInput):
                self.enqueue(max_attempts=value)
        for value in (limits["minimum"], limits["maximum"]):
            self.assertEqual(self.enqueue(f"limit-{value}", max_attempts=value)["max_attempts"], value)


class DuplicateTests(JobExecutionCase):
    def test_duplicate_key_creates_one_execution(self):
        first = self.enqueue()
        self.assertEqual(self.enqueue()["id"], first["id"])
        self.assertEqual(len(self.store.list(self.principal)), 1)
        self.assertTrue(self.run_once())
        self.assertFalse(self.run_once())
        self.assertEqual(self.enqueue()["status"], "succeeded")  # a late duplicate does not run it again
        self.assertFalse(self.run_once())
        self.assertEqual(self.calls, [{"x": 1}])
        self.assertEqual(len(self.store.attempts(self.principal, first["id"])), 1)
        self.assertEqual(self.job(first["id"])["status"], "succeeded")

    def test_duplicate_key_with_another_payload_conflicts(self):
        self.enqueue()
        with self.assertRaises(store.Conflict):
            self.enqueue(payload={"x": 2})
        self.assertEqual([row["payload"] for row in self.store.list(self.principal)], [{"x": 1}])

    def test_duplicate_payload_with_another_key_is_a_new_job(self):
        self.assertNotEqual(self.enqueue("invoice-1")["id"], self.enqueue("invoice-2")["id"])
        self.assertEqual(len(self.store.list(self.principal)), 2)


if __name__ == "__main__":
    unittest.main()

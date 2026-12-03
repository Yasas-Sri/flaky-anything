"""SQLite store at <root>/.flaky-anything/runs.db: trials, per-test outcomes, failure signatures."""

import json
import sqlite3
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from types import TracebackType

from pydantic import BaseModel

from flaky_anything.config import TrialConfig
from flaky_anything.errors import FlakyAnythingError
from flaky_anything.runner import STATE_DIR, TrialResult
from flaky_anything.trial_plugin import NodeResult

SCHEMA_VERSION = 1
SCHEMA = """
CREATE TABLE trials (
    trial_id TEXT PRIMARY KEY,
    config_id TEXT NOT NULL,
    config_json TEXT NOT NULL,
    started_at TEXT NOT NULL,
    duration REAL NOT NULL,
    status TEXT NOT NULL,
    stderr_tail TEXT NOT NULL,
    collection_errors TEXT NOT NULL
);
CREATE INDEX trials_config ON trials(config_id);
CREATE TABLE signatures (
    id TEXT PRIMARY KEY,
    exc_type TEXT NOT NULL,
    normalized_frames TEXT NOT NULL,
    sample_longrepr TEXT NOT NULL
);
CREATE TABLE outcomes (
    trial_id TEXT NOT NULL REFERENCES trials(trial_id),
    nodeid TEXT NOT NULL,
    outcome TEXT NOT NULL,
    phase TEXT NOT NULL,
    duration REAL NOT NULL,
    longrepr TEXT,
    signature_id TEXT REFERENCES signatures(id),
    PRIMARY KEY (trial_id, nodeid)
);
CREATE INDEX outcomes_nodeid ON outcomes(nodeid);
"""
# Added after v1 shipped; IF NOT EXISTS lets v1 stores gain it without a version bump.
DIAGNOSES = """
CREATE TABLE IF NOT EXISTS diagnoses (nodeid TEXT PRIMARY KEY, diagnosis_json TEXT NOT NULL);
"""


class Signature(BaseModel):
    id: str
    exc_type: str
    normalized_frames: str
    sample_longrepr: str


class Store:
    def __init__(self, project_root: Path) -> None:
        path = project_root / STATE_DIR / "runs.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.execute("PRAGMA foreign_keys = ON")
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            with self.conn:
                self.conn.executescript(SCHEMA)
                self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        elif version != SCHEMA_VERSION:
            self.conn.close()
            raise FlakyAnythingError(
                f"{path} has schema version {version}, expected {SCHEMA_VERSION}",
                hint=f"delete {path} (it only caches past trials) and re-run",
            )
        with self.conn:
            self.conn.executescript(DIAGNOSES)

    def __enter__(self) -> "Store":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self.conn.close()

    def save_trial(
        self, result: TrialResult, signatures: Mapping[str, Signature] | None = None
    ) -> None:
        """Persist a trial. `signatures` maps nodeid -> signature of that test's failure."""
        signatures = signatures or {}
        with self.conn:
            self.conn.execute(
                "INSERT INTO trials VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    result.trial_id,
                    result.config.config_id,
                    result.config.canonical_json(),
                    result.started_at.isoformat(),
                    result.duration,
                    result.status,
                    result.stderr_tail,
                    json.dumps(result.collection_errors),
                ),
            )
            for sig in signatures.values():
                self.conn.execute(
                    "INSERT OR IGNORE INTO signatures VALUES (?, ?, ?, ?)",
                    (sig.id, sig.exc_type, sig.normalized_frames, sig.sample_longrepr),
                )
            self.conn.executemany(
                "INSERT INTO outcomes VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        result.trial_id,
                        r.nodeid,
                        r.outcome,
                        r.phase,
                        r.duration,
                        r.longrepr,
                        signatures[r.nodeid].id if r.nodeid in signatures else None,
                    )
                    for r in result.results
                ],
            )

    def load_trial(self, trial_id: str) -> TrialResult:
        row = self.conn.execute(
            "SELECT config_json, started_at, duration, status, stderr_tail, collection_errors "
            "FROM trials WHERE trial_id = ?",
            (trial_id,),
        ).fetchone()
        if row is None:
            raise FlakyAnythingError(f"no trial {trial_id!r} in the store")
        config_json, started_at, duration, status, stderr_tail, collection_errors = row
        outcomes = self.conn.execute(
            "SELECT nodeid, outcome, phase, duration, longrepr FROM outcomes "
            "WHERE trial_id = ? ORDER BY rowid",
            (trial_id,),
        ).fetchall()
        return TrialResult(
            trial_id=trial_id,
            config=TrialConfig.model_validate_json(config_json),
            started_at=datetime.fromisoformat(started_at),
            duration=duration,
            status=status,
            stderr_tail=stderr_tail,
            collection_errors=json.loads(collection_errors),
            results=[
                NodeResult(nodeid=n, outcome=o, phase=p, duration=d, longrepr=lr)
                for n, o, p, d, lr in outcomes
            ],
        )

    def config(self, config_id: str) -> TrialConfig:
        row = self.conn.execute(
            "SELECT config_json FROM trials WHERE config_id = ? LIMIT 1", (config_id,)
        ).fetchone()
        if row is None:
            raise FlakyAnythingError(
                f"no config {config_id!r} in the store", hint="run `flaky-anything hunt` first"
            )
        return TrialConfig.model_validate_json(row[0])

    def failing_config_ids(self, nodeid: str) -> list[str]:
        """Config ids of trials in which `nodeid` failed, oldest first, without repeats."""
        rows = self.conn.execute(
            "SELECT t.config_id FROM outcomes o JOIN trials t ON t.trial_id = o.trial_id "
            "WHERE o.nodeid = ? AND o.outcome IN ('failed', 'timeout', 'error') "  # hunt.FAILING
            "ORDER BY t.rowid",
            (nodeid,),
        ).fetchall()
        return list(dict.fromkeys(r[0] for r in rows))

    def passing_config_ids(self, nodeid: str) -> list[str]:
        """Config ids of trials in which `nodeid` passed, oldest first, without repeats."""
        rows = self.conn.execute(
            "SELECT t.config_id FROM outcomes o JOIN trials t ON t.trial_id = o.trial_id "
            "WHERE o.nodeid = ? AND o.outcome = 'passed' ORDER BY t.rowid",
            (nodeid,),
        ).fetchall()
        return list(dict.fromkeys(r[0] for r in rows))

    def failing_trial(self, config_id: str, nodeid: str) -> TrialResult | None:
        """Oldest trial of `config_id` in which `nodeid` failed (results are in run order)."""
        row = self.conn.execute(
            "SELECT t.trial_id FROM outcomes o JOIN trials t ON t.trial_id = o.trial_id "
            "WHERE t.config_id = ? AND o.nodeid = ? "
            "AND o.outcome IN ('failed', 'timeout', 'error') ORDER BY t.rowid LIMIT 1",
            (config_id, nodeid),
        ).fetchone()
        return None if row is None else self.load_trial(row[0])

    def save_diagnosis(self, nodeid: str, diagnosis_json: str) -> None:
        """Latest diagnosis of `nodeid` (a re-diagnosis replaces it; its trials stay)."""
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO diagnoses VALUES (?, ?)", (nodeid, diagnosis_json)
            )

    def load_diagnosis(self, nodeid: str) -> str | None:
        row = self.conn.execute(
            "SELECT diagnosis_json FROM diagnoses WHERE nodeid = ?", (nodeid,)
        ).fetchone()
        return None if row is None else str(row[0])

    def diagnoses(self) -> list[str]:
        """Every stored diagnosis (JSON), by node id."""
        rows = self.conn.execute("SELECT diagnosis_json FROM diagnoses ORDER BY nodeid")
        return [str(r[0]) for r in rows]

    def signature_of(self, trial_id: str, nodeid: str) -> Signature | None:
        row = self.conn.execute(
            "SELECT s.id, s.exc_type, s.normalized_frames, s.sample_longrepr FROM outcomes o "
            "JOIN signatures s ON s.id = o.signature_id WHERE o.trial_id = ? AND o.nodeid = ?",
            (trial_id, nodeid),
        ).fetchone()
        if row is None:
            return None
        return Signature(
            id=row[0], exc_type=row[1], normalized_frames=row[2], sample_longrepr=row[3]
        )

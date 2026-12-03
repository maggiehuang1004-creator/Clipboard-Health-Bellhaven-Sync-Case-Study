"""SQLite ledger: runs, proposals, decisions and an audit trail.

This is what makes re-runs safe. Every proposal has a fingerprint derived from
the change it proposes (not from when it was proposed). A run may only INSERT a
fingerprint it has never seen; anything a reviewer already approved or rejected
is left alone, so a decision is never asked twice.

Proposal status
    pending     waiting for a reviewer
    applied     approved and written to the CRM
    rejected    reviewer said no; never proposed again while the facts are the same
    failed      approved, but the CRM write did not complete; can be retried
    superseded  still pending when a later run stopped producing it (the world changed)
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

OPEN_STATUSES = ("pending", "failed")
DECIDED_STATUSES = ("applied", "rejected")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    trigger TEXT,
    stats_json TEXT,
    locations_json TEXT,
    findings_json TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    subject TEXT NOT NULL,
    grp TEXT NOT NULL,
    exclusive_group TEXT,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    confidence REAL NOT NULL,
    recommendation TEXT NOT NULL,
    ops_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    status TEXT NOT NULL,
    created_run_id INTEGER,
    last_seen_run_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT,
    decision_note TEXT,
    result_json TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_proposals_status ON proposals(status);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    proposal_id INTEGER,
    run_id INTEGER,
    event TEXT NOT NULL,
    detail_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_proposal ON audit_log(proposal_id);
"""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def _row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    data = dict(row)
    for key in list(data):
        if key.endswith("_json"):
            raw = data.pop(key)
            data[key[:-5]] = json.loads(raw) if raw else None
    return data


class Store:
    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_SCHEMA)
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # ------------------------------------------------------------------ audit
    def audit(self, event: str, *, proposal_id: int | None = None, run_id: int | None = None,
              detail: Any = None, commit: bool = True) -> None:
        self.db.execute(
            "INSERT INTO audit_log (ts, proposal_id, run_id, event, detail_json) VALUES (?,?,?,?,?)",
            (now(), proposal_id, run_id, event, json.dumps(detail) if detail is not None else None),
        )
        if commit:
            self.db.commit()

    def audit_for(self, proposal_id: int) -> list[dict]:
        rows = self.db.execute("SELECT * FROM audit_log WHERE proposal_id=? ORDER BY id", (proposal_id,))
        return [_row(r) for r in rows]

    def recent_audit(self, limit: int = 200) -> list[dict]:
        rows = self.db.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))
        return [_row(r) for r in rows]

    # ------------------------------------------------------------------ runs
    def start_run(self, trigger: str) -> int:
        cur = self.db.execute("INSERT INTO runs (started_at, status, trigger) VALUES (?,?,?)",
                              (now(), "running", trigger))
        self.db.commit()
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, *, status: str, stats: dict | None = None, locations: list | None = None,
                   findings: dict | None = None, error: str | None = None) -> None:
        self.db.execute(
            "UPDATE runs SET finished_at=?, status=?, stats_json=?, locations_json=?, findings_json=?, error=? "
            "WHERE id=?",
            (now(), status, json.dumps(stats) if stats is not None else None,
             json.dumps(locations) if locations is not None else None,
             json.dumps(findings) if findings is not None else None, error, run_id),
        )
        self.db.commit()

    def last_run(self, *, ok_only: bool = False) -> dict | None:
        sql = "SELECT * FROM runs" + (" WHERE status='ok'" if ok_only else "") + " ORDER BY id DESC LIMIT 1"
        return _row(self.db.execute(sql).fetchone())

    def runs(self, limit: int = 30) -> list[dict]:
        rows = self.db.execute(
            "SELECT id, started_at, finished_at, status, trigger, stats_json, error FROM runs "
            "ORDER BY id DESC LIMIT ?", (limit,))
        return [_row(r) for r in rows]

    # ------------------------------------------------------------------ proposals
    def sync_proposals(self, drafts: Iterable, run_id: int) -> dict:
        """Reconcile this run's drafts with the ledger. Returns counts for the run summary."""
        stats = {"new": 0, "still_pending": 0, "reopened": 0, "already_applied": 0,
                 "already_rejected": 0, "superseded": 0}
        seen: set[str] = set()
        stamp = now()
        with self.db:  # one transaction: a crash mid-run leaves the ledger untouched
            for draft in drafts:
                fingerprint = draft.fingerprint
                if fingerprint in seen:
                    continue
                seen.add(fingerprint)
                existing = self.db.execute("SELECT id, status FROM proposals WHERE fingerprint=?",
                                           (fingerprint,)).fetchone()
                payload = (draft.kind, draft.subject, draft.group, draft.exclusive_group, draft.title, draft.summary,
                           draft.confidence, draft.recommendation, json.dumps(draft.ops), json.dumps(draft.evidence))
                if existing is None:
                    cur = self.db.execute(
                        "INSERT INTO proposals (kind, subject, grp, exclusive_group, title, summary, confidence, "
                        "recommendation, ops_json, evidence_json, fingerprint, status, created_run_id, "
                        "last_seen_run_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        payload + (fingerprint, "pending", run_id, run_id, stamp, stamp))
                    self.audit("proposed", proposal_id=int(cur.lastrowid), run_id=run_id,
                               detail={"title": draft.title}, commit=False)
                    stats["new"] += 1
                elif existing["status"] in DECIDED_STATUSES:
                    # Already decided by a human. Never ask again; just note that we saw it.
                    self.db.execute("UPDATE proposals SET last_seen_run_id=? WHERE id=?", (run_id, existing["id"]))
                    stats["already_" + existing["status"]] += 1
                else:
                    reopened = existing["status"] == "superseded"
                    # A failed proposal may be half-applied, so its recorded ops and progress are kept as they are.
                    if existing["status"] == "failed":
                        self.db.execute("UPDATE proposals SET last_seen_run_id=? WHERE id=?",
                                        (run_id, existing["id"]))
                    else:
                        self.db.execute(
                            "UPDATE proposals SET kind=?, subject=?, grp=?, exclusive_group=?, title=?, summary=?, "
                            "confidence=?, recommendation=?, ops_json=?, evidence_json=?, status='pending', "
                            "last_seen_run_id=?, updated_at=?, error=NULL WHERE id=?",
                            payload + (run_id, stamp, existing["id"]))
                    if reopened:
                        self.audit("reopened", proposal_id=existing["id"], run_id=run_id,
                                   detail={"reason": "produced again by a later run"}, commit=False)
                        stats["reopened"] += 1
                    else:
                        stats["still_pending"] += 1
            stale = self.db.execute("SELECT id, fingerprint FROM proposals WHERE status='pending'").fetchall()
            for row in stale:
                if row["fingerprint"] not in seen:
                    self.db.execute("UPDATE proposals SET status='superseded', updated_at=? WHERE id=?",
                                    (stamp, row["id"]))
                    self.audit("superseded", proposal_id=row["id"], run_id=run_id,
                               detail={"reason": "no longer produced by the pipeline"}, commit=False)
                    stats["superseded"] += 1
        return stats

    def get(self, proposal_id: int) -> dict | None:
        return _row(self.db.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone())

    def by_fingerprints(self, fingerprints: Iterable[str]) -> dict[str, dict]:
        out = {}
        for fingerprint in fingerprints:
            row = self.db.execute("SELECT id, fingerprint, status, kind, title FROM proposals WHERE fingerprint=?",
                                  (fingerprint,)).fetchone()
            if row:
                out[fingerprint] = dict(row)
        return out

    def list(self, statuses: Iterable[str] | None = None, kind: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM proposals", []
        clauses = []
        if statuses:
            statuses = list(statuses)
            clauses.append("status IN (%s)" % ",".join("?" * len(statuses)))
            args += statuses
        if kind:
            clauses.append("kind=?")
            args.append(kind)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY grp, id"
        return [_row(r) for r in self.db.execute(sql, args)]

    def counts(self) -> dict[str, int]:
        rows = self.db.execute("SELECT status, COUNT(*) AS n FROM proposals GROUP BY status")
        return {r["status"]: r["n"] for r in rows}

    def update(self, proposal_id: int, **fields: Any) -> None:
        if "result" in fields:
            fields["result_json"] = json.dumps(fields.pop("result"))
        fields["updated_at"] = now()
        assignments = ", ".join(f"{key}=?" for key in fields)
        self.db.execute(f"UPDATE proposals SET {assignments} WHERE id=?", (*fields.values(), proposal_id))
        self.db.commit()

    def open_in_exclusive_group(self, exclusive_group: str, except_id: int) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM proposals WHERE exclusive_group=? AND id<>? AND status IN ('pending','failed')",
            (exclusive_group, except_id))
        return [_row(r) for r in rows]

import json
import logging
import os
import shutil
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Any, Dict, List, Optional
from app.config import settings

logger = logging.getLogger("job-manager")


class JobManager:
    """Persistent SQLite WAL job & batch store (zero-drop across restarts)."""

    def __init__(self, db_path: Optional[str] = None):
        self._lock = Lock()
        data_dir = settings.get_writable_data_dir()
        self.db_path = db_path or os.path.join(data_dir, "jobs.db")
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_db(self):
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS jobs (
                        id TEXT PRIMARY KEY,
                        job_type TEXT NOT NULL DEFAULT 'legacy',
                        payload TEXT,
                        status TEXT NOT NULL DEFAULT 'pending',
                        progress INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        result TEXT,
                        error TEXT
                    )
                """)
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_jobs_status_created
                    ON jobs (status, created_at)
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS batches (
                        id TEXT PRIMARY KEY,
                        job_ids TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                """)
                conn.commit()
            finally:
                conn.close()

    def create_job(self, job_type: str = "legacy", payload: Optional[Dict[str, Any]] = None) -> str:
        job_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        payload_json = json.dumps(payload) if payload is not None else None
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO jobs (id, job_type, payload, status, progress, created_at, updated_at, result, error)
                    VALUES (?, ?, ?, 'pending', 0, ?, ?, NULL, NULL)
                    """,
                    (job_id, job_type, payload_json, now, now),
                )
                conn.commit()
            finally:
                conn.close()
        logger.debug(f"Job created: {job_id} ({job_type})")
        return job_id

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
                if not row:
                    return None
                return self._row_to_dict(row)
            finally:
                conn.close()

    def _row_to_dict(self, row: sqlite3.Row) -> Dict[str, Any]:
        result_val = json.loads(row["result"]) if row["result"] else None
        return {
            "id": row["id"],
            "job_type": row["job_type"],
            "status": row["status"],
            "progress": row["progress"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "result": result_val,
            "error": row["error"],
        }

    def claim_next_pending_job(self) -> Optional[Dict[str, Any]]:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status = 'pending' AND payload IS NOT NULL
                    ORDER BY created_at ASC
                    LIMIT 1
                    """
                ).fetchone()
                if not row:
                    return None
                cur = conn.execute(
                    "UPDATE jobs SET status = 'processing', progress = 10, updated_at = ? WHERE id = ? AND status = 'pending'",
                    (now, row["id"]),
                )
                conn.commit()
                if cur.rowcount == 0:
                    return None
                return {
                    "id": row["id"],
                    "job_type": row["job_type"],
                    "payload": json.loads(row["payload"]),
                    "created_at": row["created_at"],
                }
            finally:
                conn.close()

    def recover_interrupted_jobs(self) -> int:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    UPDATE jobs SET status = 'pending', progress = 0, updated_at = ?
                    WHERE status = 'processing' AND payload IS NOT NULL
                    """,
                    (now,),
                )
                conn.commit()
                if cur.rowcount:
                    logger.info(f"Recovered {cur.rowcount} interrupted job(s) -> pending")
                return cur.rowcount
            finally:
                conn.close()

    def update_job(
        self,
        job_id: str,
        status: str,
        progress: int = 0,
        result: Optional[Any] = None,
        error: Optional[str] = None,
    ):
        now = datetime.now(timezone.utc).isoformat()
        result_json = json.dumps(result) if result is not None else None
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?,
                        progress = ?,
                        updated_at = ?,
                        result = COALESCE(?, result),
                        error = COALESCE(?, error)
                    WHERE id = ?
                    """,
                    (status, progress, now, result_json, error, job_id),
                )
                conn.commit()
            finally:
                conn.close()
        logger.debug(f"Job updated: {job_id} -> {status} ({progress}%)")

    def create_batch(self, job_ids: List[str]) -> str:
        batch_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO batches (id, job_ids, created_at, updated_at) VALUES (?, ?, ?, ?)",
                    (batch_id, json.dumps(job_ids), now, now),
                )
                conn.commit()
            finally:
                conn.close()
        return batch_id

    def get_batch(self, batch_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                b_row = conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
                if not b_row:
                    return None
                job_ids = json.loads(b_row["job_ids"])
                items = []
                counts = {"pending": 0, "processing": 0, "completed": 0, "failed": 0}
                for jid in job_ids:
                    j_row = conn.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone()
                    if j_row:
                        d = self._row_to_dict(j_row)
                        st = d["status"]
                        counts[st] = counts.get(st, 0) + 1
                        items.append(d)
                total = len(job_ids)
                finished = counts["completed"] + counts["failed"]
                if finished < total:
                    batch_status = "processing" if (counts["processing"] > 0 or finished > 0) else "pending"
                elif counts["failed"] == 0:
                    batch_status = "completed"
                elif counts["completed"] == 0:
                    batch_status = "failed"
                else:
                    batch_status = "partial"
                progress = int((finished / total) * 100) if total > 0 else 100
                return {
                    "batch_id": batch_id,
                    "status": batch_status,
                    "progress": progress,
                    "total": total,
                    "counts": counts,
                    "created_at": b_row["created_at"],
                    "items": items,
                }
            finally:
                conn.close()

    def get_stats(self) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status").fetchall()
                breakdown = {r["status"]: r["cnt"] for r in rows}
                total = sum(breakdown.values())
                return {"total_jobs": total, "status_breakdown": breakdown}
            finally:
                conn.close()

    def cleanup_expired_jobs(self, max_age_hours: Optional[int] = None) -> int:
        ttl = max_age_hours if max_age_hours is not None else settings.job_ttl_hours
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=ttl)).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                expired_rows = conn.execute(
                    "SELECT id, payload FROM jobs WHERE status IN ('completed', 'failed') AND created_at < ?",
                    (cutoff,),
                ).fetchall()
                for r in expired_rows:
                    if r["payload"]:
                        try:
                            p = json.loads(r["payload"])
                            tdir = p.get("temp_dir")
                            if tdir and os.path.isdir(tdir):
                                shutil.rmtree(tdir, ignore_errors=True)
                        except Exception:
                            pass
                cur = conn.execute(
                    "DELETE FROM jobs WHERE status IN ('completed', 'failed') AND created_at < ?",
                    (cutoff,),
                )
                conn.execute("DELETE FROM batches WHERE created_at < ?", (cutoff,))
                conn.commit()
                return cur.rowcount
            finally:
                conn.close()


job_manager = JobManager()

"""SQLite 持久化层（时刻表缓存、票价缓存、任务）。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS stations (
    station_code TEXT PRIMARY KEY,
    station_name TEXT NOT NULL,
    city_code TEXT,
    city_name TEXT
);
CREATE TABLE IF NOT EXISTS leg_cache (
    from_code TEXT NOT NULL,
    to_code TEXT NOT NULL,
    travel_date TEXT NOT NULL,
    fetched_at REAL NOT NULL,
    legs_json TEXT NOT NULL,
    PRIMARY KEY (from_code, to_code, travel_date)
);
CREATE TABLE IF NOT EXISTS price_cache (
    train_no TEXT NOT NULL,
    from_station_no TEXT NOT NULL,
    to_station_no TEXT NOT NULL,
    seat_types TEXT NOT NULL,
    dep_date TEXT NOT NULL,
    fetched_at REAL NOT NULL,
    prices_json TEXT NOT NULL,
    PRIMARY KEY (train_no, from_station_no, to_station_no, seat_types, dep_date)
);
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    stage TEXT,
    label TEXT,
    done INTEGER DEFAULT 0,
    total INTEGER DEFAULT 0,
    params_json TEXT,
    result_json TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
"""


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._local = threading.local()
        self._write_lock = threading.Lock()

    def init(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._write_lock:
            conn = self._connect()
            conn.executescript(_SCHEMA)
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.execute("SELECT 1")
                return conn
            except sqlite3.Error:
                self._local.conn = None
        conn = sqlite3.connect(str(self.path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        self._local.conn = conn
        return conn

    def ping(self) -> bool:
        try:
            self._connect().execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            self._local.conn = None

    # ------------------------------------------------------------------
    # 站点
    # ------------------------------------------------------------------
    def replace_stations(self, stations: list[dict[str, Any]]) -> None:
        rows = [
            (s["code"], s["name"], s.get("city_code", ""), s.get("city", ""))
            for s in stations
        ]
        with self._write_lock:
            conn = self._connect()
            with conn:
                conn.execute("DELETE FROM stations")
                conn.executemany(
                    "INSERT OR REPLACE INTO stations(station_code, station_name, city_code, city_name) "
                    "VALUES (?, ?, ?, ?)",
                    rows,
                )

    def load_stations(self) -> list[dict[str, Any]]:
        cur = self._connect().execute(
            "SELECT station_code, station_name, city_code, city_name FROM stations"
        )
        return [
            {
                "name": row["station_name"],
                "code": row["station_code"],
                "city": row["city_name"] or "",
                "city_code": row["city_code"] or "",
            }
            for row in cur.fetchall()
        ]

    # ------------------------------------------------------------------
    # 车次缓存
    # ------------------------------------------------------------------
    def get_legs(
        self, from_code: str, to_code: str, travel_date: str, ttl_hours: float
    ) -> Optional[list[dict[str, Any]]]:
        row = self._connect().execute(
            "SELECT fetched_at, legs_json FROM leg_cache "
            "WHERE from_code = ? AND to_code = ? AND travel_date = ?",
            (from_code, to_code, travel_date),
        ).fetchone()
        if row is None:
            return None
        if ttl_hours <= 0 or time.time() - row["fetched_at"] > ttl_hours * 3600:
            return None
        try:
            data = json.loads(row["legs_json"])
        except (ValueError, TypeError):
            return None
        return data if isinstance(data, list) else None

    def put_legs(
        self, from_code: str, to_code: str, travel_date: str, legs: list[dict[str, Any]]
    ) -> None:
        payload = json.dumps(legs, ensure_ascii=False)
        now = time.time()
        with self._write_lock:
            conn = self._connect()
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO leg_cache"
                    "(from_code, to_code, travel_date, fetched_at, legs_json) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (from_code, to_code, travel_date, now, payload),
                )

    # ------------------------------------------------------------------
    # 票价缓存
    # ------------------------------------------------------------------
    def get_price(
        self,
        train_no: str,
        from_station_no: str,
        to_station_no: str,
        seat_types: str,
        dep_date: str,
        ttl_minutes: float,
    ) -> Optional[dict[str, Any]]:
        row = self._connect().execute(
            "SELECT fetched_at, prices_json FROM price_cache "
            "WHERE train_no = ? AND from_station_no = ? AND to_station_no = ? "
            "AND seat_types = ? AND dep_date = ?",
            (train_no, from_station_no, to_station_no, seat_types, dep_date),
        ).fetchone()
        if row is None:
            return None
        if ttl_minutes <= 0 or time.time() - row["fetched_at"] > ttl_minutes * 60:
            return None
        try:
            data = json.loads(row["prices_json"])
        except (ValueError, TypeError):
            return None
        return data if isinstance(data, dict) else None

    def put_price(
        self,
        train_no: str,
        from_station_no: str,
        to_station_no: str,
        seat_types: str,
        dep_date: str,
        prices: dict[str, Any],
    ) -> None:
        payload = json.dumps(prices, ensure_ascii=False)
        now = time.time()
        with self._write_lock:
            conn = self._connect()
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO price_cache"
                    "(train_no, from_station_no, to_station_no, seat_types, dep_date, fetched_at, prices_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (train_no, from_station_no, to_station_no, seat_types, dep_date, now, payload),
                )

    def clear_caches(self) -> dict[str, int]:
        """清空所有线路的直达车次缓存与票价缓存。"""
        with self._write_lock:
            conn = self._connect()
            with conn:
                leg_count = conn.execute("SELECT COUNT(*) FROM leg_cache").fetchone()[0]
                price_count = conn.execute("SELECT COUNT(*) FROM price_cache").fetchone()[0]
                conn.execute("DELETE FROM leg_cache")
                conn.execute("DELETE FROM price_cache")
        return {"leg_cache_entries": int(leg_count), "price_cache_entries": int(price_count)}

    # ------------------------------------------------------------------
    # 任务
    # ------------------------------------------------------------------
    def create_job(self, job_id: str, params: dict[str, Any]) -> None:
        now = time.time()
        with self._write_lock:
            conn = self._connect()
            with conn:
                conn.execute(
                    "INSERT INTO jobs(job_id, status, stage, label, done, total, params_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        job_id,
                        "queued",
                        "排队",
                        "等待前一个查询完成",
                        0,
                        1,
                        json.dumps(params, ensure_ascii=False),
                        now,
                        now,
                    ),
                )

    def update_job(self, job_id: str, **fields: Any) -> None:
        allowed = {"status", "stage", "label", "done", "total", "result_json", "error"}
        sets, values = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            sets.append(f"{key} = ?")
            values.append(value)
        if not sets:
            return
        sets.append("updated_at = ?")
        values.append(time.time())
        values.append(job_id)
        with self._write_lock:
            conn = self._connect()
            with conn:
                conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE job_id = ?", values)

    def finish_job(self, job_id: str, result: dict[str, Any]) -> None:
        self.update_job(
            job_id,
            status="done",
            stage="完成",
            label="查询完成",
            done=1,
            total=1,
            result_json=json.dumps(result, ensure_ascii=False),
            error=None,
        )

    def fail_job(self, job_id: str, error: str) -> None:
        self.update_job(job_id, status="error", error=error)

    def mark_interrupted_jobs(self) -> int:
        now = time.time()
        with self._write_lock:
            conn = self._connect()
            with conn:
                cur = conn.execute(
                    "UPDATE jobs SET status = 'error', error = ?, updated_at = ? "
                    "WHERE status IN ('queued', 'running')",
                    ("服务重启中断", now),
                )
                return cur.rowcount or 0

    def get_job(self, job_id: str, include_result: bool = False) -> Optional[dict[str, Any]]:
        row = self._connect().execute(
            "SELECT job_id, status, stage, label, done, total, params_json, "
            + ("result_json, " if include_result else "")
            + "error, created_at, updated_at FROM jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            return None
        job = dict(row)
        try:
            job["params"] = json.loads(job.pop("params_json") or "{}")
        except (ValueError, TypeError):
            job["params"] = {}
        if include_result:
            raw = job.pop("result_json", None)
            try:
                job["result"] = json.loads(raw) if raw else None
            except (ValueError, TypeError):
                job["result"] = None
        return job

    def count_pending_jobs(self) -> int:
        row = self._connect().execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE status IN ('queued', 'running')"
        ).fetchone()
        return int(row["n"]) if row else 0

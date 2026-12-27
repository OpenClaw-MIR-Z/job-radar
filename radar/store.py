"""SQLite 存储层：去重、增量判定、运行审计、推送幂等。

去重契约（唯一真源）：
    主键 = jobs.job_id（数据源稳定 ID）
    兜底 = security_id；两者皆空时用 sha1(title|company|city) 合成，标 synthetic=1
    命中已有行 → 只更新 last_seen_at / seen_count / is_active
    未命中     → INSERT，first_seen_at = last_seen_at = now，即「新增」
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

CST = timezone(timedelta(hours=8))

# 老库升级用：缺 fit_* 列时幂等补齐（索引必须在补列之后建）
_MIGRATE_COLUMNS: list[tuple[str, str]] = [
    ("fit_score", "INTEGER"),
    ("fit_tier", "TEXT"),
    ("fit_track", "TEXT"),
    ("fit_role", "TEXT"),
    ("fit_reason", "TEXT"),
    ("fit_flags", "TEXT"),
]


def now_iso() -> str:
    return datetime.now(CST).isoformat(timespec="seconds")


def today_str() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d")


def labels_of(raw: dict[str, Any]) -> str:
    """把数据源各形态的标签字段归一成「、」分隔的一串。

    不同来源可能给 labels（字符串/数组）或 skills / tags；不归一的话
    analyze 的子领域打标会白丢这类关键词。
    """
    v = raw.get("labels")
    if isinstance(v, str) and v.strip():
        return v.strip()
    if isinstance(v, list) and v:
        return "、".join(str(x).strip() for x in v if str(x).strip())

    parts: list[str] = []
    for key in ("skills", "job_labels", "tags"):
        x = raw.get(key)
        if isinstance(x, list):
            parts.extend(str(i).strip() for i in x if str(i).strip())
        elif isinstance(x, str) and x.strip():
            parts.append(x.strip())

    seen: set[str] = set()
    out: list[str] = []
    for p in parts:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return "、".join(out)


def _text(v: Any) -> str:
    """任意输入归一成去空白字符串：None → ''，list/tuple → 「、」拼接。"""
    if v is None:
        return ""
    if isinstance(v, (list, tuple)):
        return "、".join(str(x).strip() for x in v if str(x).strip())
    return str(v).strip()


class Store:
    def __init__(self, db_path: Path, schema_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.path = db_path
        self.conn = sqlite3.connect(str(db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(schema_path.read_text(encoding="utf-8"))
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(jobs)")}
        for name, decl in _MIGRATE_COLUMNS:
            if name not in cols:
                self.conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {decl}")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_fit ON jobs(fit_tier, fit_score)"
        )

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()

    # ── 运行账 ────────────────────────────────────────────────
    def start_run(self, run_id: str, trigger: str, tasks_total: int) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO collect_runs"
            "(run_id,trigger,status,started_at,tasks_total) VALUES(?,?,?,?,?)",
            (run_id, trigger, "running", now_iso(), tasks_total),
        )
        self.conn.commit()

    def finish_run(self, run_id: str, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(
            f"UPDATE collect_runs SET {cols}, finished_at=? WHERE run_id=?",
            (*fields.values(), now_iso(), run_id),
        )
        self.conn.commit()

    def log_task(self, run_id: str, task: dict[str, Any], **fields: Any) -> None:
        row = {
            "run_id": run_id,
            "query": task["query"],
            "city": task["city"],
            "page": task["page"],
            "started_at": now_iso(),
            **fields,
        }
        cols = ", ".join(row.keys())
        marks = ", ".join("?" for _ in row)
        self.conn.execute(
            f"INSERT OR REPLACE INTO task_log({cols}) VALUES({marks})", tuple(row.values())
        )
        self.conn.commit()

    # ── 职位 upsert ───────────────────────────────────────────
    def upsert_jobs(self, items: Iterable[dict[str, Any]],
                    source: dict[str, Any]) -> tuple[int, int, list[str]]:
        """返回 (见到数, 新增数, 新增 job_key 列表)。

        所有文本字段先归一（None→''、list→「、」拼接）；已入库岗位的
        描述字段在非空时更新，不再只更新 4 个字段。
        """
        seen = 0
        new_keys: list[str] = []
        for raw in items:
            seen += 1
            raw = raw if isinstance(raw, dict) else {}
            job_id = _text(raw.get("job_id"))
            security_id = _text(raw.get("security_id"))
            job_key = job_id or security_id
            synthetic = 0
            if not job_key:
                basis = f"{_text(raw.get('title'))}|{_text(raw.get('company'))}|{_text(raw.get('city'))}"
                job_key = "sha1:" + hashlib.sha1(basis.encode("utf-8")).hexdigest()[:16]
                synthetic = 1

            row = {
                "title": _text(raw.get("title")),
                "company": _text(raw.get("company")),
                "salary_raw": _text(raw.get("salary")),
                "city": _text(raw.get("city")),
                "district": _text(raw.get("district")),
                "business_district": _text(raw.get("business_district")),
                "experience": _text(raw.get("experience")),
                "education": _text(raw.get("education")),
                "labels": labels_of(raw),
                "benefits": _text(raw.get("benefits")) or _text(raw.get("welfare")),
                "employment_type": _text(raw.get("employment_type") or raw.get("job_type")),
                "company_scale": _text(raw.get("company_scale") or raw.get("scale")),
                "company_stage": _text(raw.get("company_stage") or raw.get("stage")),
                "industry": _text(raw.get("industry")),
                "address": _text(raw.get("address")),
            }
            exists = self.conn.execute(
                "SELECT 1 FROM jobs WHERE job_id=?", (job_key,)
            ).fetchone()

            if exists:
                sets = ", ".join(f"{k}=COALESCE(NULLIF(?, ''), {k})" for k in row)
                self.conn.execute(
                    f"UPDATE jobs SET last_seen_at=?, seen_count=seen_count+1, is_active=1,"
                    f" raw_json=?, {sets} WHERE job_id=?",
                    (now_iso(), json.dumps(raw, ensure_ascii=False),
                     *row.values(), job_key),
                )
            else:
                ts = now_iso()
                self.conn.execute(
                    """INSERT INTO jobs(
                        job_id, security_id, job_key, title, company, salary_raw, city,
                        district, business_district, experience, education, labels, benefits,
                        employment_type, company_scale, company_stage, industry, address,
                        first_seen_at, last_seen_at, seen_count, is_active,
                        source_query, source_city, raw_json, synthetic
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,1,?,?,?,?)""",
                    (
                        job_key, security_id, job_key,
                        row["title"], row["company"], row["salary_raw"], row["city"],
                        row["district"], row["business_district"], row["experience"],
                        row["education"], row["labels"], row["benefits"],
                        row["employment_type"], row["company_scale"], row["company_stage"],
                        row["industry"], row["address"],
                        ts, ts, source.get("query", ""), source.get("city", ""),
                        json.dumps(raw, ensure_ascii=False), synthetic,
                    ),
                )
                new_keys.append(job_key)
        self.conn.commit()
        return seen, len(new_keys), new_keys

    # ── 查询 ──────────────────────────────────────────────────
    def all_jobs(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM jobs").fetchall()

    def jobs_first_seen_since(self, since_iso: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM jobs WHERE first_seen_at >= ?"
            " ORDER BY COALESCE(fit_score,0) DESC",
            (since_iso,),
        ).fetchall()

    def jobs_new_and_undetailed(self, limit: int) -> list[sqlite3.Row]:
        """补 JD 的优先级：只看求职 fit 达标的（S/A/B），按 fit 分排。"""
        return self.conn.execute(
            "SELECT * FROM jobs WHERE detail_status='not_requested' AND security_id != ''"
            " AND fit_tier IN ('S','A','B') AND COALESCE(fit_track,'') != 'reject'"
            " ORDER BY COALESCE(fit_score,0) DESC LIMIT ?",
            (limit,),
        ).fetchall()

    def apply_analysis(self, job_id: str, fields: dict[str, Any]) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE jobs SET {cols} WHERE job_id=?", (*fields.values(), job_id))
        self.conn.commit()

    def set_detail(self, job_id: str, description: str, address: str, status: str) -> None:
        self.conn.execute(
            "UPDATE jobs SET description=?, address=COALESCE(NULLIF(?,''),address),"
            " detail_status=? WHERE job_id=?",
            (description, address, status, job_id),
        )
        self.conn.commit()

    def count_active(self) -> int:
        return int(self.conn.execute(
            "SELECT COUNT(*) c FROM jobs WHERE is_active=1"
        ).fetchone()["c"])

    def count_active_ai(self) -> int:
        return int(self.conn.execute(
            "SELECT COUNT(*) c FROM jobs WHERE is_active=1 AND fit_track='ai'"
        ).fetchone()["c"])

    # ── 推送幂等 ──────────────────────────────────────────────
    def push_already_done(self, date: str, digest_hash: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM push_log WHERE push_date=? AND digest_hash=? AND status='ok'",
            (date, digest_hash),
        ).fetchone()

    def record_push(self, date: str, digest_hash: str, status: str,
                    chunks: int, detail: str = "") -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO push_log(push_date,digest_hash,pushed_at,status,chunk_count,detail)"
            " VALUES(?,?,?,?,?,?)",
            (date, digest_hash, now_iso(), status, chunks, detail),
        )
        self.conn.commit()

    # ── 维护 ──────────────────────────────────────────────────
    def deactivate_stale(self, days: int = 3) -> int:
        """连续 N 天未再出现 → 判定下架。"""
        cutoff = (datetime.now(CST) - timedelta(days=days)).isoformat(timespec="seconds")
        cur = self.conn.execute(
            "UPDATE jobs SET is_active=0 WHERE last_seen_at < ? AND is_active=1", (cutoff,)
        )
        self.conn.commit()
        return cur.rowcount

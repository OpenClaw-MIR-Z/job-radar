"""调度状态：城市轮转游标 + 数据源熔断冷却闸。

两块都是为「失败之后不把系统拖垮」设计的：

1) 任务游标（scheduler_state.json）
   任务矩阵是「关键词(外层) × 城市(内层)」。如果单轮被限流/风控截断，
   固定顺序会让尾部任务被系统性饿死。把「完整矩阵里的扁平下标」持久化，
   每轮按实际成功数环形推进，长期覆盖就均匀了。
   与「关键词按 tm_yday 逐日轮转」是两个正交维度。

2) 熔断冷却闸（risk_cooldown.json）
   数据源返回环境级风控（code=37 ENVIRONMENT_RISK）时，写一个冷却到
   未来的闸门；到期前直接跳过采集（不打请求、不发日报）。
   理由很实际：这类风控和登录态无关，继续撞只会给账号加分。
   要立刻重试：run --force；想清掉：cooldown --clear。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

CST = timezone(timedelta(hours=8))

DEFAULTS: dict[str, Any] = {
    "task_offset": 0,
    "runs_total": 0,
    "last_run_at": "",
    "last_offset": 0,
    "last_done": 0,
    "last_stop_reason": "",
    "n_tasks_total": 0,
}


# ── 城市轮转游标 ───────────────────────────────────────────────
def path_for(root: Path) -> Path:
    """状态文件与 db 同目录，便于整体备份/迁移。"""
    return root / "data" / "scheduler_state.json"


def load(p: Path) -> dict[str, Any]:
    data: dict[str, Any] = dict(DEFAULTS)
    try:
        if p.exists():
            loaded = json.loads(p.read_text(encoding="utf-8") or "{}")
            if isinstance(loaded, dict):
                data.update(loaded)
                data["task_offset"] = int(data.get("task_offset", 0) or 0)
    except Exception:  # noqa: BLE001
        # 状态文件损坏不该阻塞采集：退回默认值，下一轮自会重写。
        pass
    return data


def save(p: Path, data: dict[str, Any]) -> None:
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)   # 原子替换，避免半截文件
    except Exception:  # noqa: BLE001
        pass


def advance(offset: int, done: int, total_tasks: int) -> int:
    """按实际成功数推进游标（环形，在完整任务矩阵里数）。

    done 用成功数而非尝试数：被打断的那个任务不算完成，下一轮从它开始。
    """
    if total_tasks <= 0:
        return 0
    return (int(offset) + max(0, int(done))) % int(total_tasks)


def record(p: Path, cur: dict[str, Any], *, offset: int, done: int,
           total_tasks: int, stop_reason: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {
        "task_offset": advance(offset, done, total_tasks),
        "runs_total": int(cur.get("runs_total", 0)) + 1,
        "last_run_at": datetime.now(CST).isoformat(timespec="seconds"),
        "last_offset": int(offset),
        "last_done": int(done),
        "last_stop_reason": stop_reason,
        "n_tasks_total": int(total_tasks),
    }
    save(p, out)
    return out


# ── 熔断冷却闸 ──────────────────────────────────────────────────
RISK_FILE = "risk_cooldown.json"


def risk_path_for(root: Path) -> Path:
    return root / "data" / RISK_FILE


def risk_load(p: Path) -> dict[str, Any]:
    try:
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8") or "{}")
            return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        pass
    return {}


def risk_set(p: Path, *, hours: float, code: str, message: str = "") -> dict[str, Any]:
    now = datetime.now(CST)
    until = now + timedelta(hours=float(hours))
    data = {
        "set_at": now.isoformat(timespec="seconds"),
        "cooldown_until": until.isoformat(timespec="seconds"),
        "hours": float(hours),
        "code": code,
        "message": (message or "")[:240],
    }
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return data


def risk_active(p: Path) -> tuple[bool, dict[str, Any]]:
    """(是否仍在冷却期内, 明细)。"""
    d = risk_load(p)
    raw = str(d.get("cooldown_until") or "")
    if not raw:
        return False, {}
    try:
        until = datetime.fromisoformat(raw)
        if until.tzinfo is None:
            until = until.replace(tzinfo=CST)
    except ValueError:
        return False, {}
    now = datetime.now(CST)
    if now < until:
        return True, {**d, "remain_hours": round((until - now).total_seconds() / 3600, 1)}
    return False, d


def risk_clear(p: Path) -> None:
    try:
        p.unlink()
    except OSError:
        pass

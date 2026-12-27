"""日报生成 + 长消息分片 + 推送。

日报回答一个问题：**今天该投哪几条 + 为什么 + 有什么坑**。
分三层：今日必投（fit S/A）→ 边缘候选（B）→ 保底（非 AI 运营线），
最后附采集状态（有没有被熔断、覆盖了几个任务）。

推送目标默认是企业微信群机器人 markdown：
    - 单条 content 上限约 4096 字节（UTF-8），超长会被拒 → 按行边界主动分片
    - 只支持有限子集：**加粗**、> 引用、<font color="info|comment|warning">着色</font>
    - 不支持表格、代码块、标题层级 → 用引用行和加粗模拟结构
不想接企业微信也行：build_digest() 的输出就是普通 Markdown 文本，自己接别的推送。
"""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

CST = timezone(timedelta(hours=8))
_MAX_BYTES = 4000
# 多片推送时每片尾部追加 "— i/total —" 注释；分片预算先扣掉这部分字节
_SUFFIX_RESERVE = 64


def _post_json(url: str, payload: dict[str, Any], timeout: int = 20) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return {"errcode": -1, "errmsg": f"HTTP {e.code}: {e.read()[:200]!r}"}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return {"errcode": -1, "errmsg": f"{type(e).__name__}: {e}"}


def _split_line_by_bytes(line: str, max_bytes: int) -> list[str]:
    """按字符边界切超长行，保证每片 UTF-8 字节数 ≤ max_bytes（不会劈开多字节字符）。"""
    parts: list[str] = []
    buf: list[str] = []
    size = 0
    for ch in line:
        b = len(ch.encode("utf-8"))
        if size + b > max_bytes and buf:
            parts.append("".join(buf))
            buf, size = [], 0
        buf.append(ch)
        size += b
    if buf:
        parts.append("".join(buf))
    return parts or [""]


def chunk_markdown(text: str, max_bytes: int = _MAX_BYTES) -> list[str]:
    """按行边界分片，保证每片 UTF-8 字节数不超限；超长行按字符边界切。"""
    if max_bytes <= 0:
        raise ValueError("max_bytes must be > 0")
    chunks: list[str] = []
    current: list[str] = []
    current_bytes = 0

    for line in text.split("\n"):
        line_bytes = len(line.encode("utf-8")) + 1
        if line_bytes > max_bytes:
            if current:
                chunks.append("\n".join(current))
                current, current_bytes = [], 0
            chunks.extend(_split_line_by_bytes(line, max_bytes))
            continue
        if current_bytes + line_bytes > max_bytes:
            chunks.append("\n".join(current))
            current, current_bytes = [], 0
        current.append(line)
        current_bytes += line_bytes

    if current:
        chunks.append("\n".join(current))
    return chunks


# ─────────────────────────────────────────────────────────────
# 日报正文
# ─────────────────────────────────────────────────────────────
def _fmt_salary(lo: Any, hi: Any, months: Any) -> str:
    if not lo and not hi:
        return "面议"
    lo_k, hi_k = int((lo or 0) // 1000), int((hi or 0) // 1000)
    base = f"{lo_k}-{hi_k}K" if lo_k != hi_k else f"{hi_k}K"
    return f"{base}·{months}薪" if months else base


def _flags_of(row: Any) -> list[str]:
    try:
        v = json.loads(row["fit_flags"] or "[]")
        return [str(x) for x in v] if isinstance(v, list) else []
    except (TypeError, ValueError, KeyError, IndexError):
        return []


def _flag_tail(row: Any, limit: int = 3) -> str:
    fl = _flags_of(row)
    if not fl:
        return ""
    return " ⚠" + " / ".join(fl[:limit])


def _circuit_line(run_info: dict[str, Any]) -> str:
    """熔断标注行（无熔断时返回空串）。

    本轮被风控提前打断时必须显式说明：否则「新增 N 条」看着像跑完整了一轮，
    实际只覆盖了部分任务。
    """
    info = run_info or {}
    if "熔断" not in str(info.get("stop_reason", "") or ""):
        return ""
    return (f"> ⚠️ <font color=\"warning\">本轮因数据源风控提前结束"
            f"（覆盖 {info.get('tasks_ok', 0)}/{info.get('tasks_total', 0)} 个任务）"
            f"</font>，未覆盖部分由下轮自动补上")


def build_digest(store: Any, cfg: Any, run_info: dict[str, Any]) -> str:
    """生成 Markdown 日报。"""
    top_n = min(int(cfg.get("push.top_n", 8)), 8)
    since_24h = (datetime.now(CST) - timedelta(days=1)).isoformat(timespec="seconds")
    today = datetime.now(CST).strftime("%Y-%m-%d")

    new_jobs = store.jobs_first_seen_since(since_24h)
    ai_total = store.count_active_ai()

    ai_new = [j for j in new_jobs if j["fit_track"] == "ai"]
    must_all = [j for j in ai_new if j["fit_tier"] in ("S", "A")]
    must = must_all[:top_n]
    edge = [j for j in ai_new if j["fit_tier"] == "B"][:3]
    fallback = [j for j in new_jobs
                if j["fit_track"] == "fallback" and j["fit_tier"] in ("S", "A", "B")][:2]

    lines: list[str] = []
    lines.append(f"**求职雷达 · 日报 {today}**")
    lines.append(
        f"> 新增 {len(new_jobs)} 条 · 今日必投(S/A) "
        f"<font color=\"warning\">{len(must_all)}</font> 条 · "
        f"边缘(B) {sum(1 for j in ai_new if j['fit_tier'] == 'B')} 条 · "
        f"保底(非AI运营) {len(fallback)} 条 · 在招 AI 向岗位存量 {ai_total}"
    )

    _cline = _circuit_line(run_info)
    if _cline:
        lines.append(_cline)

    # ── ① 今日必投（fit S/A）────────────────────────────────
    if must:
        lines.append("")
        lines.append(f"**<font color=\"warning\">🔥 今日必投 Top {len(must)}（共 {len(must_all)} 条 S/A）</font>**")
        for j in must:
            flags = _flags_of(j)
            lines.append(
                f"> **[{j['fit_tier']}·{j['fit_score']}] {j['title']}**\n"
                f"> {j['company']} · {j['city']}{('·' + j['district']) if j['district'] else ''} · "
                f"{_fmt_salary(j['salary_min'], j['salary_max'], j['salary_months'])} · "
                f"{j['experience'] or '不限'}/{j['education'] or '不限'}\n"
                f"> <font color=\"comment\">{j['fit_reason'] or ''}</font>"
                + (f"\n> <font color=\"warning\">⚠ {' / '.join(flags)}</font>" if flags else "")
            )
    elif new_jobs:
        lines.append("")
        lines.append("> <font color=\"comment\">今日无 fit S/A 必投岗（新增里可能全是边缘/保底/不匹配）</font>")

    # ── ② 边缘候选（fit B）──────────────────────────────────
    if edge:
        lines.append("")
        lines.append(f"**边缘候选（B）{len(edge)} 条**")
        for j in edge:
            lines.append(
                f"> [B·{j['fit_score']}] {j['title']} · {j['company']} · {j['city']} · "
                f"{_fmt_salary(j['salary_min'], j['salary_max'], j['salary_months'])} · "
                f"{j['experience'] or '不限'}/{j['education'] or '不限'}{_flag_tail(j, 2)}"
            )

    # ── ③ 保底（非 AI 运营线）────────────────────────────────
    if fallback:
        lines.append("")
        lines.append(f"**保底：非AI运营线 {len(fallback)} 条**")
        for j in fallback:
            lines.append(
                f"> [{j['fit_tier']}·{j['fit_score']}] {j['title']} · {j['company']} · {j['city']} · "
                f"{_fmt_salary(j['salary_min'], j['salary_max'], j['salary_months'])} · "
                f"{j['experience'] or '不限'}/{j['education'] or '不限'}{_flag_tail(j, 1)}"
            )

    # ── ④ 采集状态 ──────────────────────────────────────────
    lines.append("")
    lines.append("**采集状态**")
    lines.append(
        f"> 任务 {run_info.get('tasks_ok', 0)}/{run_info.get('tasks_total', 0)} 成功 · "
        f"失败 {run_info.get('tasks_failed', 0)} · "
        f"补全 JD {run_info.get('details_fetched', 0)} 条 · "
        f"耗时 {run_info.get('elapsed', '-')}\n"
        f"> <font color=\"comment\">{run_info.get('stop_reason', '正常结束')}</font>"
    )
    return "\n".join(lines)


def build_empty_digest(cfg: Any, run_info: dict[str, Any]) -> str:
    today = datetime.now(CST).strftime("%Y-%m-%d")
    _cline = _circuit_line(run_info)
    tail = "(空跑回执,但本轮被风控打断)" if _cline else "(空跑回执,调度正常)"
    lines = [
        f"**求职雷达 · 日报 {today}**",
        f"> 本轮无新增岗位。<font color=\"comment\">{tail}</font>",
        f"> 任务 {run_info.get('tasks_ok', 0)}/{run_info.get('tasks_total', 0)} 成功 · "
        f"耗时 {run_info.get('elapsed', '-')}",
    ]
    if _cline:
        lines.append(_cline)
    return "\n".join(lines)


def build_circuit_alert(code: str, message: str, run_id: str) -> str:
    return (
        "**⚠️ 求职雷达 · 采集已熔断**\n"
        f"> 错误码 <font color=\"warning\">{code}</font>\n"
        f"> {message}\n"
        f"> 已立即中止本轮，未做任何重试规避。\n"
        f"> <font color=\"comment\">run_id={run_id}｜需人工确认账号状态后再决定是否恢复调度</font>"
    )


# ─────────────────────────────────────────────────────────────
# 推送
# ─────────────────────────────────────────────────────────────
def push_markdown(webhook: str, markdown: str, max_bytes: int = _MAX_BYTES) -> dict[str, Any]:
    """分片推送。返回 {ok, chunks, results}。

    分片体按 (max_bytes - 尾注预留) 切，保证加上 "— i/total —" 后每片仍 ≤ max_bytes。
    已知限制：多片中途失败时，已发出的片不会撤回；重跑会重新发（无跨片幂等）。
    """
    if not webhook:
        return {"ok": False, "chunks": 0, "results": [], "error": "未配置 webhook"}
    budget = max(1, int(max_bytes) - _SUFFIX_RESERVE)
    chunks = chunk_markdown(markdown, budget)
    results = []
    total = len(chunks)
    for i, c in enumerate(chunks, 1):
        content = c if total == 1 else f"{c}\n<font color=\"comment\">— {i}/{total} —</font>"
        r = _post_json(webhook, {"msgtype": "markdown", "markdown": {"content": content}})
        results.append(r)
        if r.get("errcode") != 0:
            return {"ok": False, "chunks": total, "results": results,
                    "error": f"第{i}片失败: {r.get('errmsg')}"}
    return {"ok": True, "chunks": total, "results": results}


def digest_hash(markdown: str) -> str:
    return hashlib.sha256(markdown.encode("utf-8")).hexdigest()[:16]

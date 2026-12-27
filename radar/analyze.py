"""结构化抽取：薪资解析 + AI 子领域打标 + 职级判定。

这一层只负责「把原始岗位变成可比的结构化字段」，不做取舍判断。
所有词表在 config.json 的 analyze.* 段。
"""

from __future__ import annotations

import re
from typing import Any

_SALARY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[-~]\s*(\d+(?:\.\d+)?)\s*([Kk万Ww])")
_SALARY_SINGLE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([Kk万Ww])")
_MONTHS_RE = re.compile(r"[·・\*xX×]\s*(\d{2})\s*薪")
_DAILY_RE = re.compile(r"(\d+)\s*[-~]\s*(\d+)\s*元?\s*/?\s*[天日]")
_WORKDAYS_PER_MONTH = 21.75


# ─────────────────────────────────────────────────────────────
# 薪资归一化
# ─────────────────────────────────────────────────────────────
def parse_salary(raw: str) -> tuple[int | None, int | None, int | None, str]:
    """把 "25-50K·16薪" / "1.5-2.5万" / "300-500元/天" 归一为 (月薪下限, 上限, 月数, 计薪方式)。

    返回单位为「元/月」。无法解析时返回 (None, None, None, "unknown")。
    十六薪之类的「月数」单独保留 —— 只按 12 个月算会低估真实年包。
    """
    if not raw or "面议" in raw:
        return None, None, None, "negotiable"

    months_m = _MONTHS_RE.search(raw)
    months = int(months_m.group(1)) if months_m else None

    daily = _DAILY_RE.search(raw)
    if daily:
        lo = round(int(daily.group(1)) * _WORKDAYS_PER_MONTH)
        hi = round(int(daily.group(2)) * _WORKDAYS_PER_MONTH)
        return lo, hi, None, "daily"

    m = _SALARY_RE.search(raw)
    if m:
        lo_v, hi_v, unit = float(m.group(1)), float(m.group(2)), m.group(3).lower()
        scale = 1000 if unit == "k" else 10000
        return round(lo_v * scale), round(hi_v * scale), months, "monthly"

    m = _SALARY_SINGLE_RE.search(raw)
    if m:
        v, unit = float(m.group(1)), m.group(2).lower()
        scale = 1000 if unit == "k" else 10000
        val = round(v * scale)
        return val, val, months, "monthly"

    return None, None, months, "unknown"


# ─────────────────────────────────────────────────────────────
# 子领域 / 职级
# ─────────────────────────────────────────────────────────────
def tag_subdomain(row: dict[str, Any], subdomains: dict[str, list[str]]) -> tuple[str | None, float]:
    """返回 (子领域, 置信度)。标题命中权重高于标签，标签高于 JD 正文。"""
    title = (row.get("title") or "").lower()
    labels = (row.get("labels") or "").lower()
    body = (row.get("description") or "").lower()

    hits: dict[str, float] = {}
    for name, keywords in subdomains.items():
        score = 0.0
        for kw in keywords:
            k = kw.lower()
            if k in title:
                score += 3.0
            elif k in labels:
                score += 2.0
            elif k in body:
                score += 1.0
        if score > 0:
            hits[name] = score

    if not hits:
        generic = ["算法", "ai", "人工智能", "machine learning", "深度学习", "模型", "大模型"]
        if any(g in title or g in labels for g in generic):
            return "其他AI", 0.3
        return None, 0.0

    best = max(hits.items(), key=lambda kv: kv[1])
    total = sum(hits.values())
    confidence = round(min(1.0, 0.4 + 0.15 * (best[1] / max(total, 1)) * 2 + 0.05 * best[1]), 2)
    return best[0], min(confidence, 0.99)


def tag_seniority(row: dict[str, Any], rules: list[dict[str, Any]]) -> str:
    hay = f"{row.get('title','')} {row.get('experience','')}".lower()
    for rule in rules:
        for pat in rule.get("patterns", []):
            if pat.lower() in hay:
                return rule["level"]
    return "中级"


def analyze_job(row: dict[str, Any], cfg: Any) -> dict[str, Any]:
    """单岗位结构化。返回待写库的字段 dict。"""
    subdomains = cfg.get("analyze.ai_subdomains", {})
    seniority_rules = cfg.get("analyze.seniority_rules", [])

    subdomain, confidence = tag_subdomain(row, subdomains)
    seniority = tag_seniority(row, seniority_rules)
    lo, hi, months, pay_type = parse_salary(row.get("salary_raw") or "")

    return {
        "salary_min": lo,
        "salary_max": hi,
        "salary_months": months,
        "pay_type": pay_type,
        "ai_subdomain": subdomain,
        "ai_confidence": confidence,
        "seniority": seniority,
    }

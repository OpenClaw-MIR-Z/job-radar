"""个人求职匹配评分（fit）。

把一条岗位（标题 / 标签 / JD / 薪资 / 学历 / 经验 / 公司规模 / 城市）换算成
一个 0~100 的可解释匹配分，并给出等级、赛道、岗位族与风险标记。
口径全部配置化（config.json → fit.*），改词表不改代码。

三段式：
    1) 硬门槛（命中即 reject，C 级，不进「今日必投」）
       - 排除词：合伙人 / 创业 / 销售 / 培训 / 兼职 / 实习 / 外包 / 驻场 …
       - 学历：硕士 / 博士
       - 薪资：月薪下限 < salary_edge_floor（记「边缘」，封顶 B）
       - 岗位族：技术研发 / 销售渠道
    2) 正向加权：岗位族 base + AI 相关 + 0→1 信号 + 经验 + 学历 + 薪资
                   + 可迁移运营信号 + 平台 + 城市
    3) 风险扣分并打标（fit_flags）：本科门槛（封顶 A）、底薪含提成、小微公司、
       薪资面议 / 边缘、非目标城市（封顶 B）、认不出岗位族（封顶 B）

输出字段：
    fit_score  0~100
    fit_tier   S >= 80 | A >= 66 | B >= 52 | 其余 C
    fit_track  ai（主赛道）| fallback（非 AI 保底）| reject（不符合）| other
    fit_role   岗位族中文标签
    fit_reason 可解释的加分拆解，如 "AI落地/交付35 · AI15 · 经验不限10 · … = 89"
    fit_flags  JSON 数组：风险 / 待确认项

权重背后的示例画像（config.json 的 fit.* 按此设定，换人改配置即可）：
    非科班、约 10 年运营 / 管理 / 筹建经验、会自己搭 AI 工具；
    目标：底薪 >= 20K、接受 0→1 早期业务；主战场深圳，其次广州、珠海。

设计取舍：
    - 规则打分而不是 LLM 打分：要的是可复现、可回归、零成本；
    - 先硬门槛再加权：避免「高薪 + 名企」把一个不看学历的销售岗顶进 S；
    - 封顶（cap）而非扣分：本科门槛卡不死人，但必须让它在永远排不到 S。
"""

from __future__ import annotations

import json
from typing import Any

from radar import analyze

_TIER_ORDER = {"S": 4, "A": 3, "B": 2, "C": 1}


def _lower(v: Any) -> str:
    return str(v or "").lower()


def _hit(patterns: list[str], text: str) -> list[str]:
    return [p for p in patterns if _lower(p) and _lower(p) in text]


def _tier(score: int, cap: str | None, tiers: dict[str, int]) -> str:
    if score >= int(tiers.get("S", 80)):
        t = "S"
    elif score >= int(tiers.get("A", 66)):
        t = "A"
    elif score >= int(tiers.get("B", 52)):
        t = "B"
    else:
        t = "C"
    if cap and _TIER_ORDER[cap] < _TIER_ORDER[t]:
        t = cap
    return t


def classify_role(title: str, cfg: Any) -> tuple[str, int]:
    """按标题判岗位族，返回 (中文标签, base)。顺序敏感，见 config.fit.role_families。"""
    t = _lower(title)
    ai_kw = [_lower(k) for k in (cfg.get("fit.ai_keywords") or [])]
    has_ai = any(k and k in t for k in ai_kw)
    for fam in cfg.get("fit.role_families") or []:
        if fam.get("needs_ai") and not has_ai:
            continue
        veto = fam.get("veto_patterns") or []
        if veto and any(_lower(v) in t for v in veto):
            continue
        for p in fam.get("patterns") or []:
            if _lower(p) in t:
                return str(fam.get("label") or fam.get("key")), int(fam.get("base", 0))
    return "其他", int(cfg.get("fit.other_base", 6))


def _reject(role: str, reason: str, flags: list[str]) -> dict[str, Any]:
    return {
        "fit_score": 0,
        "fit_tier": "C",
        "fit_track": "reject",
        "fit_role": role,
        "fit_reason": f"不符合: {reason}",
        "fit_flags": json.dumps(flags, ensure_ascii=False),
    }


def score(row: dict[str, Any], cfg: Any) -> dict[str, Any]:
    """单岗位求职匹配评分。row 为 jobs 表一行（dict）。"""
    title = str(row.get("title") or "")
    labels = str(row.get("labels") or "")
    benefits = str(row.get("benefits") or "")
    desc = str(row.get("description") or "")
    t_title = title.lower()
    t_jd = " ".join([title, labels, desc]).lower()
    t_card = " ".join([title, labels, benefits]).lower()

    role, role_base = classify_role(title, cfg)
    tiers = cfg.get("fit.tiers") or {"S": 80, "A": 66, "B": 52}
    w = cfg.get("fit.weights") or {}
    flags: list[str] = []

    # ── 硬门槛 1：排除词 / 雇佣类型 ────────────────────────────
    if str(row.get("employment_type") or "") in ("兼职", "实习"):
        return _reject(role, f"雇佣类型为{row.get('employment_type')}", flags)

    hit_title = _hit(cfg.get("fit.exclude_title") or [], t_title)
    if hit_title:
        return _reject(role, f"标题命中排除词「{hit_title[0]}」", [f"排除词:{hit_title[0]}"])

    hit_any = _hit(cfg.get("fit.exclude_any") or [], t_jd)
    if hit_any:
        return _reject(role, f"内容命中排除词「{hit_any[0]}」", [f"排除词:{hit_any[0]}"])

    # ── 硬门槛 2：岗位族（技术研发 / 销售渠道）─────────────────
    if role == "技术研发":
        return _reject(role, "技术研发岗（算法/研发/研究员），非目标能力结构", ["技术岗"])
    if role == "销售/渠道":
        return _reject(role, "销售/渠道岗，不是 AI 产品/运营/交付", ["销售岗"])

    # ── 硬门槛 3：学历 ────────────────────────────────────────
    edu = str(row.get("education") or "").strip()
    reject_edu = [e.lower() for e in (cfg.get("fit.reject_education") or [])]
    if any(e and e in edu.lower() for e in reject_edu):
        return _reject(role, f"学历要求{edu}", [f"学历:{edu}"])
    edu_pts_map = w.get("edu") or {}
    edu_pts = int(edu_pts_map.get(edu, w.get("edu_default", 5)))
    cap: str | None = None
    if "本科" in edu:
        cap = "A"
        flags.append("本科门槛(可争取)")

    # ── 硬门槛 4：薪资 ────────────────────────────────────────
    lo = row.get("salary_min")
    hi = row.get("salary_max")
    months = row.get("salary_months")
    if lo is None:
        lo, hi, months, _ = analyze.parse_salary(str(row.get("salary_raw") or ""))
    floor = int(cfg.get("fit.salary_floor", 20000))
    edge_floor = int(cfg.get("fit.salary_edge_floor", 18000))
    salary_map = w.get("salary") or {}
    salary_pts = 0
    if lo is None:
        salary_pts = int(salary_map.get("negotiable", 6))
        flags.append("薪资面议需确认")
    elif lo < edge_floor:
        return _reject(role, f"薪资下限 {lo // 1000}K < {edge_floor // 1000}K", [f"薪资不达标:{lo // 1000}K"])
    elif lo < floor:
        salary_pts = int(salary_map.get("edge", 4))
        cap = "B" if cap != "B" else cap
        flags.append(f"薪资下限{lo // 1000}K差{floor // 1000 - lo // 1000}K")
    elif lo >= 30000:
        salary_pts = int(salary_map.get("gte_30000", 14))
    elif lo >= 25000:
        salary_pts = int(salary_map.get("gte_25000", 12))
    else:
        salary_pts = int(salary_map.get("gte_20000", 10))
    if months and int(months) >= 14:
        salary_pts += int(w.get("months_ge_14", 2))

    # ── 正向加权 ──────────────────────────────────────────────
    parts: list[str] = [f"{role}{role_base}"]
    total = role_base

    # AI 相关：标题命中权重高于标签/简介
    ai_kw = [_lower(k) for k in (cfg.get("fit.ai_keywords") or [])]
    if any(k and k in t_title for k in ai_kw):
        ai_pts = int(w.get("ai_title", 15))
        parts.append(f"AI{ai_pts}")
    elif any(k and k in t_jd for k in ai_kw):
        ai_pts = int(w.get("ai_other", 8))
        parts.append(f"AI(标签/简介){ai_pts}")
    else:
        ai_pts = 0
    total += ai_pts

    # 0→1 信号
    z_pts = 0
    z_hits = _hit(cfg.get("fit.zero_to_one_patterns") or [], t_jd)
    if z_hits:
        zs = w.get("zero_to_one") or [8, 12]
        z_pts = int(zs[1]) if len(z_hits) >= 2 else int(zs[0])
        parts.append(f"0→1({z_hits[0]}){z_pts}")
    total += z_pts

    # 经验
    exp = str(row.get("experience") or "").strip()
    exp_pts = int((w.get("exp") or {}).get(exp, w.get("exp_default", 5)))
    parts.append(f"{exp or '经验未知'}{exp_pts}")
    total += exp_pts

    # 学历
    parts.append(f"{edu or '学历未知'}{edu_pts}")
    total += edu_pts

    # 薪资
    if lo is not None:
        parts.append(f"薪资{lo // 1000}-{(hi or lo) // 1000}K{salary_pts}")
    else:
        parts.append(f"薪资面议{salary_pts}")
    total += salary_pts

    # 可迁移的运营/流程/管理信号
    tr_hits = _hit(cfg.get("fit.transferable_patterns") or [], t_jd)
    tr_pts = min(int(w.get("transferable_cap", 8)),
                 len(tr_hits) * int(w.get("transferable_per_hit", 2)))
    if tr_pts:
        parts.append(f"运营可迁移({tr_hits[0]}){tr_pts}")
    total += tr_pts

    # 平台 / 稳定性
    scale = str(row.get("company_scale") or "")
    stage = str(row.get("company_stage") or "")
    pmap = w.get("platform") or {}
    p_pts = 0
    if any(s and s in scale for s in (cfg.get("fit.big_scales") or [])):
        p_pts += int(pmap.get("big", 4))
    elif any(s and s in scale for s in (cfg.get("fit.mid_scales") or [])):
        p_pts += int(pmap.get("mid", 2))
    elif any(s and s in scale for s in (cfg.get("fit.small_scales") or [])):
        p_pts += int(pmap.get("small", 1))
    if "上市" in stage:
        p_pts += int(pmap.get("listed", 2))
    p_pts = min(int(pmap.get("cap", 5)), p_pts)
    if p_pts:
        parts.append(f"平台{scale or stage}{p_pts}")
    total += p_pts

    # ── 城市 ──────────────────────────────────────────────────
    city = str(row.get("city") or "")
    target_cities = cfg.get("fit.target_cities") or {}
    c_pts = int(target_cities.get(city, w.get("city_default", 0)))
    if c_pts:
        parts.append(f"{city}{c_pts}")
    elif city:
        flags.append(f"非重点城市({city})")
        if cap is None or _TIER_ORDER["B"] < _TIER_ORDER[cap]:
            cap = "B"   # 非目标城市封顶 B（只作参考，不进必投）
    total += c_pts

    # ── 风险扣分 ──────────────────────────────────────────────
    comm_hits = _hit(cfg.get("fit.commission_patterns") or [], t_card)
    if comm_hits:
        total += int(w.get("risk_commission", -4))
        flags.append("底薪含提成需确认")
    if any(s and s in scale for s in (cfg.get("fit.micro_scales") or [])):
        total += int(w.get("risk_micro", -3))
        flags.append(f"小微公司({scale})")

    track = "ai" if role.startswith("AI") else ("fallback" if role == "运营保底" else "other")
    if track == "fallback":
        flags.append("非AI保底(运营线)")
    if track == "other" and (cap is None or _TIER_ORDER["B"] < _TIER_ORDER[cap]):
        cap = "B"   # 认不出岗位族的（如被截断的标题）封顶 B
    if track == "other" and role == "其他":
        track = "other"

    # 注意：分数保留原始加权值（上限 100），封顶只作用在等级上。
    # 这样「A·100」读作「加权分 100、因本科门槛封顶 A」，同档内仍可按分数排序。
    score_v = max(0, min(100, total))
    tier = _tier(score_v, cap, tiers)

    return {
        "fit_score": score_v,
        "fit_tier": tier,
        "fit_track": track,
        "fit_role": role,
        "fit_reason": " · ".join(parts) + f" = {score_v}",
        "fit_flags": json.dumps(flags, ensure_ascii=False),
    }

#!/usr/bin/env python3
"""半自动复核：人工翻页抄录的岗位 JSON → fit 评分 → Markdown 报告 / 企微摘要。

背景：主采集器碰到平台风控（ENVIRONMENT_RISK code 37）会熔断并进入冷却期。
冷却期内不自动发请求，改由人用日常浏览器翻页，把卡片抄成 JSON，再用同一套
`radar.fit.score` 口径出报告 —— 评分逻辑一行不改，口径不会漂。

输入格式（一个 JSON 对应一个城市 / 一屏）：
{
  "date": "2026-12-28",
  "source": "招聘平台 · 手动翻页 · 深圳 · 关键词「大模型产品经理」",
  "note": "可选说明",
  "jobs": [
    {"title": "...", "company": "...", "salary_raw": "30-50K·16薪",
     "experience": "经验不限", "education": "学历不限", "city": "深圳"}
  ]
}

用法：
  python3 scripts/manual_review.py fixtures/manual_sample.json
  python3 scripts/manual_review.py today/*.json --out report.md
  python3 scripts/manual_review.py today/*.json --compare yesterday/*.json --out report.md
  python3 scripts/manual_review.py today/*.json --push
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from radar import fit, report  # noqa: E402
from radar.config import load  # noqa: E402

TIERS = ("S", "A", "B", "C")
REQUIRED = ("title", "company")


def collect_files(paths: list[str]) -> list[Path]:
    """展开文件 / 目录参数，按文件名排序。"""
    files: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            files.extend(sorted(p.glob("*.json")))
        elif p.is_file():
            files.append(p)
        else:
            raise FileNotFoundError(f"输入不存在: {raw}")
    if not files:
        raise ValueError("没有找到任何输入 JSON")
    return files


def load_batches(files: list[Path]) -> list[dict[str, Any]]:
    """读入并校验每个 JSON；缺字段直接报错，不静默跳过。"""
    batches: list[dict[str, Any]] = []
    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise ValueError(f"{f} 不是合法 JSON: {e}") from e
        jobs = data.get("jobs")
        if not isinstance(jobs, list) or not jobs:
            raise ValueError(f"{f} 缺少非空的 jobs 数组")
        for i, job in enumerate(jobs, 1):
            if not isinstance(job, dict):
                raise ValueError(f"{f} 第 {i} 条不是对象")
            for key in REQUIRED:
                if not str(job.get(key) or "").strip():
                    raise ValueError(f"{f} 第 {i} 条岗位缺字段 {key}")
        batches.append({
            "path": str(f),
            "date": str(data.get("date") or ""),
            "source": str(data.get("source") or ""),
            "note": str(data.get("note") or ""),
            "jobs": jobs,
        })
    return batches


def score_batches(batches: list[dict[str, Any]], cfg: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """对每条岗位套 fit.score，按分数降序；返回 (rows, notes)。"""
    rows: list[dict[str, Any]] = []
    notes: list[str] = []
    for b in batches:
        for job in b["jobs"]:
            row = dict(job)
            row.update(fit.score(row, cfg))
            rows.append(row)
        if b["note"]:
            notes.append(b["note"])
    rows.sort(key=lambda r: (-int(r.get("fit_score") or 0), str(r.get("city") or ""), str(r.get("title") or "")))
    return rows, notes


def _key(row: dict[str, Any]) -> tuple[str, str]:
    """对比键：标题/公司去空白 + 转小写（容忍「AI 产品经理」与「AI产品经理」这类写法差）。"""
    norm = lambda s: re.sub(r"\s+", "", str(s or "")).lower()  # noqa: E731
    return (norm(row.get("title")), norm(row.get("company")))


def compare_rows(rows: list[dict[str, Any]], prev_rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按 (title, company) 比对：返回 (新进, 掉出)。"""
    cur = {_key(r): r for r in rows}
    prev = {_key(r): r for r in prev_rows}
    new = [r for k, r in cur.items() if k not in prev]
    gone = [r for k, r in prev.items() if k not in cur]
    new.sort(key=lambda r: -int(r.get("fit_score") or 0))
    gone.sort(key=lambda r: -int(r.get("fit_score") or 0))
    return new, gone


def _flags(row: dict[str, Any]) -> list[str]:
    raw = row.get("fit_flags")
    if isinstance(raw, list):
        return [str(x) for x in raw]
    try:
        return [str(x) for x in json.loads(raw or "[]")]
    except (TypeError, ValueError):
        return []


def reject_bucket(row: dict[str, Any]) -> str:
    """把拒绝 / C 级原因归成可读类目（只用于报告统计）。"""
    reason = str(row.get("fit_reason") or "")
    body = reason.split(":", 1)[1].strip() if ":" in reason else reason
    if body.startswith("薪资下限"):
        return "薪资下限 < 18K"
    if body.startswith("学历要求"):
        return body
    if body.startswith("雇佣类型"):
        return "实习/兼职"
    if "排除词" in body:
        m = re.search(r"「(.+?)」", body)
        hit = m.group(1) if m else "其它"
        if hit in ("实习", "兼职"):
            return "实习/兼职"
        if hit == "销售":
            return "销售/渠道岗"
        return f"排除词「{hit}」"
    if "技术研发" in body:
        return "技术研发岗"
    if "销售" in body:
        return "销售/渠道岗"
    track = row.get("fit_track")
    if track == "reject":
        return "其它硬门槛"
    if track == "other":
        return "非 AI 产品族"
    if track == "fallback":
        return "非 AI 保底（运营线）"
    return "其它（分数 < 52）"


def _esc(value: Any) -> str:
    return str(value or "").replace("|", "/").replace("\n", " ").strip()


def _label(batches: list[dict[str, Any]]) -> str:
    dates: list[str] = []
    cities: list[str] = []
    for b in batches:
        if b["date"] and b["date"] not in dates:
            dates.append(b["date"])
        for job in b["jobs"]:
            city = str(job.get("city") or "").strip()
            if city and city not in cities:
                cities.append(city)
    parts: list[str] = []
    if cities:
        parts.append(" / ".join(cities))
    if dates:
        parts.append("、".join(dates))
    return " · ".join(parts) or "人工复核"


def _tier_table(rows: list[dict[str, Any]]) -> list[str]:
    lines = ["| 分 | 城市 | 岗位 | 公司 | 薪资 | 经验 / 学历 |", "|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(
            f"| {r.get('fit_score', '')} | {_esc(r.get('city'))} | {_esc(r.get('title'))} | "
            f"{_esc(r.get('company'))} | {_esc(r.get('salary_raw'))} | "
            f"{_esc(r.get('experience'))} / {_esc(r.get('education'))} |"
        )
    return lines


def render_report(
    rows: list[dict[str, Any]],
    batches: list[dict[str, Any]],
    notes: list[str],
    cmp_info: dict[str, Any] | None = None,
) -> str:
    """生成 Markdown 报告（纯文本，标准库）。"""
    by = {t: [r for r in rows if r.get("fit_tier") == t] for t in TIERS}
    out: list[str] = [f"# 人工复核 · {_label(batches)}", ""]

    sources: list[str] = []
    for b in batches:
        s = b["source"] or b["path"]
        if s not in sources:
            sources.append(s)
    out.append("**来源**：" + "；".join(sources))
    if notes:
        out.append("**说明**：" + "；".join(dict.fromkeys(notes)))
    out.append("**评分**：`fit`（与主流程同一套口径，config.json → fit.*；不调模型、不联网）")
    out += ["", "---", "", "## 今日必投（S / A 级）", ""]

    for tier in ("S", "A"):
        rs = by[tier]
        suffix = "（按分排序）" if rs else ""
        out += [f"### {tier} 级 {len(rs)} 条{suffix}", ""]
        if rs:
            out += _tier_table(rs) + [""]
        else:
            out += ["（无）", ""]

    flag_counter = Counter(f for r in by["S"] + by["A"] for f in _flags(r))
    if flag_counter:
        out.append("标记汇总：" + " · ".join(f"{k} {v} 条" for k, v in flag_counter.most_common()))
        out.append("")

    out += ["---", "", f"## B 级 {len(by['B'])} 条（边缘，仅参考）", ""]
    if by["B"]:
        for r in by["B"]:
            flags = "；".join(_flags(r))
            tail = f"（{flags}）" if flags else ""
            out.append(
                f"- **{r.get('fit_score', '')}** {_esc(r.get('city'))} · {_esc(r.get('company'))} · "
                f"{_esc(r.get('title'))} · {_esc(r.get('salary_raw'))} · "
                f"{_esc(r.get('experience'))} / {_esc(r.get('education'))}{tail}"
            )
    else:
        out.append("（无）")

    c_rows = by["C"]
    out += ["", "---", "", f"## 被筛掉的 {len(c_rows)} 条（C 级）", ""]
    if c_rows:
        buckets = Counter(reject_bucket(r) for r in c_rows)
        out += ["| 原因 | 条数 |", "|---|---|"]
        for k, v in buckets.most_common():
            out.append(f"| {_esc(k)} | {v} |")
        out.append("")
        examples: dict[str, list[str]] = {}
        for r in c_rows:
            b = reject_bucket(r)
            bucket_examples = examples.setdefault(b, [])
            if len(bucket_examples) < 2:
                bucket_examples.append(
                    f"{_esc(r.get('company'))} · {_esc(r.get('title'))}（{_esc(r.get('salary_raw'))}）"
                )
        out.append("典型：")
        for k, _ in buckets.most_common():
            out.append(f"- {k}：" + "；".join(examples[k]))
    else:
        out.append("（无）")

    if cmp_info:
        new_rows = cmp_info.get("new") or []
        gone_rows = cmp_info.get("gone") or []
        prev_label = cmp_info.get("label") or "上一次"
        new_good = [r for r in new_rows if r.get("fit_tier") in ("S", "A")]
        gone_good = [r for r in gone_rows if r.get("fit_tier") in ("S", "A")]
        out += ["", "---", "", f"## 对比上一次（{prev_label}）", ""]
        out.append(f"**新进 {len(new_rows)} 条**（其中 S/A {len(new_good)} 条）")
        if new_good:
            out.append("- S/A：" + "；".join(
                f"{_esc(r.get('company'))} {_esc(r.get('title'))} {r.get('fit_tier')}{r.get('fit_score')}"
                for r in new_good
            ))
        out.append(f"**掉出 {len(gone_rows)} 条**（上一次在、这次不在；其中 S/A {len(gone_good)} 条）")
        if gone_good:
            out.append("- S/A：" + "；".join(
                f"{_esc(r.get('company'))} {_esc(r.get('title'))} {r.get('fit_tier')}{r.get('fit_score')}"
                for r in gone_good
            ))
        out.append("> 第一页排序每天会变，掉出 ≠ 下架。")

    out.append("")
    return "\n".join(out)


def build_push_summary(rows: list[dict[str, Any]], label: str, top_a: int = 8) -> str:
    """企微摘要：S 全部（最多 5）+ A 前 top_a + 各档统计。"""
    by = {t: [r for r in rows if r.get("fit_tier") == t] for t in TIERS}
    lines = [
        f"**求职雷达 · 人工复核 {label}（共 {len(rows)} 条）**",
        "> 半自动：人工翻页抄录，评分口径与主流程一致（fit）",
        "",
        f"**S 级 {len(by['S'])} 条**",
    ]
    for r in by["S"][:5]:
        lines.append(
            f"[{r.get('fit_score', '')}] {r.get('city', '')} · {r.get('title', '')} · {r.get('company', '')} · "
            f"{r.get('salary_raw', '')} · {r.get('experience', '')}/{r.get('education', '')}"
        )
    lines += ["", f"**A 级 {len(by['A'])} 条**（前 {min(top_a, len(by['A']))}）"]
    for r in by["A"][:top_a]:
        lines.append(
            f"[{r.get('fit_score', '')}] {r.get('city', '')} · {r.get('title', '')} · "
            f"{r.get('company', '')} · {r.get('salary_raw', '')}"
        )
    lines += ["", f"**B 级 {len(by['B'])} 条** · **C 级 {len(by['C'])} 条**（被筛原因见完整报告）"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="半自动复核：人工抄录 JSON → fit 评分 → 报告")
    parser.add_argument("inputs", nargs="+", help="复核 JSON 文件或目录（一个 JSON 一个城市/一屏）")
    parser.add_argument("--compare", nargs="*", default=[], help="上一次的复核 JSON（用于新进/掉出对比）")
    parser.add_argument("--out", help="写 Markdown 报告到文件（不填则打印到 stdout）")
    parser.add_argument("--push", action="store_true", help="把摘要推到企业微信（需 WECOM_WEBHOOK）")
    args = parser.parse_args(argv)

    try:
        cfg = load()
        batches = load_batches(collect_files(args.inputs))
        rows, notes = score_batches(batches, cfg)
        cmp_info = None
        if args.compare:
            prev_batches = load_batches(collect_files(args.compare))
            prev_rows, _ = score_batches(prev_batches, cfg)
            new_rows, gone_rows = compare_rows(rows, prev_rows)
            cmp_info = {"new": new_rows, "gone": gone_rows, "label": _label(prev_batches)}
        md = render_report(rows, batches, notes, cmp_info)
    except (FileNotFoundError, ValueError) as e:
        print(f"[错误] {e}", file=sys.stderr)
        return 2

    if args.out:
        Path(args.out).write_text(md + "\n", encoding="utf-8")
        counts = Counter(r.get("fit_tier") for r in rows)
        print(
            f"[报告] {args.out}（{len(rows)} 条：S {counts.get('S', 0)} / A {counts.get('A', 0)} / "
            f"B {counts.get('B', 0)} / C {counts.get('C', 0)}）",
            file=sys.stderr,
        )
    else:
        print(md)

    if args.push:
        hook = cfg.webhook()
        if not hook:
            print("[推送] 未配置 WECOM_WEBHOOK（.env 或环境变量），跳过", file=sys.stderr)
            return 1
        res = report.push_markdown(
            hook,
            build_push_summary(rows, _label(batches)),
            int(cfg.get("push.max_content_bytes", 4000)),
        )
        print(
            "[推送]",
            "成功" if res.get("ok") else f"失败: {res.get('error')}",
            f"({res.get('chunks', 0)} 片)",
            file=sys.stderr,
        )
        if not res.get("ok"):
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

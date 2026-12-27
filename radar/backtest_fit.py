"""金标回测：用 47 条人工判定验收 fit 评分口径。

用法：
    python -m radar.backtest_fit          # 或 python -m radar.main backtest

金标从哪来：
    先人工读完一份岗位列表，逐条写下结论（主攻 / 有风险但可谈 / 差一点 /
    运营保底 / 不符合），一共 47 条；这 47 条就是评分器的「考卷」。
    改词表、改权重之后跑一遍，任何一条判定翻转都会 FAIL —— 防止
    「改好一个坏例子，弄坏三个好例子」。

判定（expect → 通过条件）：
    strong    fit_track=ai 且 tier in (S, A)     —— 当时结论「主攻/最符合」
    warn      fit_track=ai 且 tier in (S, A, B)  —— 符合硬门槛但有风险（本科/层级/小公司）
    edge      fit_track=ai 且 tier = B           —— 差一点（薪资下限<门槛）但值得聊
    fallback  fit_track=fallback                 —— 非 AI 运营保底
    reject    fit_track=reject 或 tier=C         —— 不符合 / 避坑
任何一条 FAIL → 退出码 1。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from radar import config, fit

ROOT = Path(__file__).resolve().parent.parent


def _pass(expect: str, r: dict[str, Any]) -> bool:
    track, tier = r["fit_track"], r["fit_tier"]
    if expect == "strong":
        return track == "ai" and tier in ("S", "A")
    if expect == "warn":
        return track == "ai" and tier in ("S", "A", "B")
    if expect == "edge":
        return track == "ai" and tier == "B"
    if expect == "fallback":
        return track == "fallback"
    if expect == "reject":
        return track == "reject" or tier == "C"
    return False


def run_gold(cfg: Any, *, verbose: bool = True) -> tuple[int, int]:
    gold_path = cfg.root / "fixtures" / "gold_set.json"
    data = json.loads(gold_path.read_text(encoding="utf-8"))
    cases = data["cases"]
    passed = 0
    fails: list[tuple[dict[str, Any], dict[str, Any]]] = []
    if verbose:
        print(f"金标回测：{len(cases)} 条 · {data.get('source', '')}\n")
    for c in cases:
        r = fit.score(c, cfg)
        ok = _pass(c["expect"], r)
        passed += 1 if ok else 0
        if verbose:
            mark = "PASS" if ok else "FAIL"
            print(f"[{mark}] {c['id']:<6} expect={c['expect']:<8} got={r['fit_track']}/{r['fit_tier']}"
                  f"·{r['fit_score']:<3} | {c['title']} · {c['company']} · {c.get('salary_raw','')}")
        if not ok:
            fails.append((c, r))
            if verbose:
                print(f"       reason : {r['fit_reason']}")
                print(f"       flags  : {r['fit_flags']}")
                print(f"       note   : {c.get('note', '')}")
    if verbose:
        print(f"\n通过 {passed}/{len(cases)}")
    if fails and verbose:
        print("未通过：")
        for c, r in fails:
            print(f"  - {c['id']} {c['title']} · {c['company']} → {r['fit_track']}/{r['fit_tier']}·{r['fit_score']}")
    return passed, len(cases)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="radar.backtest_fit")
    ap.add_argument("--config", default=None)
    args = ap.parse_args(argv)
    cfg = config.load(args.config)
    passed, total = run_gold(cfg)
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

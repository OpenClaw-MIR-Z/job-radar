"""编排入口。

用法：
    python -m radar.main check                 # 体检：配置 / 数据源 / 金标 / 冷却状态
    python -m radar.main run                   # 离线 fixture 跑完整闭环（不推送）
    python -m radar.main run --push            # 同上 + 推送到企业微信（需 WECOM_WEBHOOK）
    python -m radar.main run --simulate-block  # 演练数据源风控：第 2 个任务熔断 + 写冷却闸
    python -m radar.main run --force           # 忽略冷却闸强制跑一轮
    python -m radar.main report                # 只渲染日报
    python -m radar.main export --days 7       # 导出近 N 天新增为 CSV / JSON
    python -m radar.main backtest              # 金标回测（47/47）
    python -m radar.main cooldown [--clear]    # 查看 / 清除冷却闸
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from radar import analyze, backtest_fit, config, fit, report, sources, state, store  # noqa: E402

CST = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parent.parent

# 退出码契约（调度脚本靠它区分状态）
RC_OK = 0          # 正常
RC_CIRCUIT = 3     # 数据源熔断 / 风控冷却中


def _log(msg: str) -> None:
    print(msg, flush=True)


# ─────────────────────────────────────────────────────────────
# 子命令
# ─────────────────────────────────────────────────────────────
def cmd_check(cfg: Any) -> int:
    _log("=" * 62)
    _log("job-radar · 环境体检")
    _log("=" * 62)
    tasks = cfg.build_tasks()
    _log(f"[配置] 城市 {len(cfg.cities)} 个: {'、'.join(cfg.cities)}")
    _log(f"[配置] 关键词 {len(cfg.queries)} 个: {'、'.join(cfg.queries)}")
    _log(f"[配置] 任务矩阵 {len(tasks)} 个（上限 {cfg.get('rate_limit.max_tasks_per_run')}）")
    db = cfg.db_path()
    _log(f"[配置] 数据库 {db}（{'已存在' if db.exists() else '首次 run 自动创建'}）")

    fx = cfg.fixture_path()
    if fx.exists():
        n = len(json.loads(fx.read_text(encoding="utf-8")).get("search_items", []))
        _log(f"[数据源] fixture {fx}（{n} 条构造岗位）")
    else:
        _log(f"[数据源] ✗ 找不到 fixture: {fx}")
        return 1

    gold = cfg.root / "fixtures" / "gold_set.json"
    if gold.exists():
        n = len(json.loads(gold.read_text(encoding="utf-8")).get("cases", []))
        _log(f"[金标] {gold}（{n} 条）")
    else:
        _log(f"[金标] ✗ 找不到金标: {gold}")
        return 1
    hook = cfg.webhook()
    _log(f"[推送] WECOM_WEBHOOK {'已配置' if hook else '未配置（可选，不配则只本地出日报）'}")
    cooling, det = state.risk_active(state.risk_path_for(cfg.root))
    _log(f"[状态] 冷却闸: {'冷却中，至 ' + str(det.get('cooldown_until')) if cooling else '无'}")
    return 0


def _analyze(cfg: Any, st: store.Store) -> int:
    rows = [dict(r) for r in st.all_jobs()]
    for row in rows:
        fields = analyze.analyze_job(row, cfg)
        fields.update(fit.score(row, cfg))
        st.apply_analysis(row["job_id"], fields)
    _log(f"[分析] 完成 {len(rows)} 条岗位的结构化 + fit 评分")
    return len(rows)


def _handle_circuit(cfg: Any, st: store.Store, run_id: str, e: sources.SourceBlocked,
                    stats: dict[str, Any], *, allow_push: bool,
                    task: dict[str, Any] | None = None) -> None:
    """统一熔断处理：记 task 账、写冷却闸、按开关推告警。采集与补 JD 共用。"""
    stats["stop_reason"] = f"风控熔断 {e.code}"
    stats["circuit_broken"] = True
    st.log_task(
        run_id,
        task or {"query": "(detail)", "city": "", "page": 0},
        status="circuit_broken", attempts=1,
        error_code=e.code, error_message=e.message,
    )
    _log(f"\n[熔断] {e.code} {e.message}")
    codes = cfg.get("risk.cooldown_codes") or ["ENVIRONMENT_RISK"]
    if e.code in codes:
        hours = float(cfg.get("risk.cooldown_hours", 24))
        state.risk_set(state.risk_path_for(cfg.root), hours=hours,
                       code=e.code, message=e.message)
        _log(f"[冷却] 已写冷却闸 {hours:g}h：到期前自动跳过采集（立即重试用 run --force）")
    if allow_push and cfg.webhook() and cfg.get("push.alert_on_circuit_break", True):
        res = report.push_markdown(
            cfg.webhook(), report.build_circuit_alert(e.code, e.message, run_id))
        _log(f"[告警] 熔断通知推送: {'成功' if res['ok'] else res.get('error')}")


def _collect(cfg: Any, source: Any, st: store.Store, run_id: str,
             tasks: list[dict[str, Any]], *, allow_push: bool) -> dict[str, Any]:
    started = time.time()
    stats: dict[str, Any] = {
        "tasks_total": len(tasks), "tasks_ok": 0, "tasks_failed": 0,
        "jobs_seen": 0, "jobs_new": 0, "details_fetched": 0,
        "stop_reason": "正常结束",
    }
    for i, task in enumerate(tasks, 1):
        _log(f"\n[{i}/{len(tasks)}] {task['city']} × {task['query']} p{task['page']}")
        try:
            items = source.search(task["query"], task["city"], task["page"])
            seen, new_n, _ = st.upsert_jobs(items, task)
            stats["tasks_ok"] += 1
            stats["jobs_seen"] += seen
            stats["jobs_new"] += new_n
            st.log_task(run_id, task, status="ok", attempts=1,
                        jobs_returned=seen, jobs_new=new_n)
            _log(f"      见到 {seen} 条，新增 {new_n} 条")
        except sources.SourceBlocked as e:
            stats["tasks_failed"] += 1
            _handle_circuit(cfg, st, run_id, e, stats,
                            allow_push=allow_push, task=task)
            stats["elapsed"] = f"{time.time() - started:.0f}s"
            return stats
    stats["elapsed"] = f"{time.time() - started:.0f}s"
    return stats


def _fetch_details(cfg: Any, source: Any, st: store.Store, run_stats: dict[str, Any]) -> int:
    """只给 fit S/A/B 的新岗位补 JD —— 详情是逐条请求，最贵的一步。"""
    limit = int(cfg.get("detail.max_per_run", 5))
    rows = st.jobs_new_and_undetailed(limit)
    if not rows:
        _log("[补全] 无需补全 JD")
        return 0
    _log(f"[补全] 计划补全 {len(rows)} 条 JD")
    done = 0
    for r in rows:
        try:
            d = source.detail(r["security_id"], job_id=r["job_id"])
        except sources.SourceBlocked:
            raise
        if d:
            st.set_detail(r["job_id"], d.get("description", ""), d.get("address", ""), "ok")
            done += 1
        else:
            st.set_detail(r["job_id"], "", "", "failed")
    run_stats["details_fetched"] = done
    _log(f"[补全] 完成 {done}/{len(rows)} 条")
    return done


def cmd_run(cfg: Any, *, do_push: bool = False, force: bool = False,
            simulate_block: bool = False) -> int:
    run_id = f"{datetime.now(CST).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
    st = store.Store(cfg.db_path(), cfg.schema_path())
    try:
        return _run_inner(cfg, st, run_id, do_push=do_push, force=force,
                          simulate_block=simulate_block)
    finally:
        # 无论正常返回、熔断还是异常，连接都必须关掉
        st.close()


def _run_inner(cfg: Any, st: store.Store, run_id: str, *, do_push: bool,
               force: bool, simulate_block: bool) -> int:
    root = cfg.root

    # ── 1) 冷却闸：熔断过就别再撞，连数据源都不打开 ──
    if not force:
        cooling, det = state.risk_active(state.risk_path_for(root))
        if cooling:
            _log(f"[门禁] 风控冷却中（code={det.get('code', '')}，到期 {det.get('cooldown_until', '')}，"
                 f"剩 {det.get('remain_hours', '?')}h）")
            _log("[门禁] 本轮不采集、不发日报。要立即重试: run --force；清除: cooldown --clear")
            st.start_run(run_id, "offline", 0)
            st.finish_run(run_id, status="risk_cooldown", tasks_total=0, tasks_ok=0,
                          tasks_failed=0, jobs_seen=0, jobs_new=0,
                          stop_reason="风控冷却中，跳过本轮")
            return RC_CIRCUIT

    # ── 2) 任务矩阵（游标 = 完整矩阵里的扁平下标，环形推进）──
    sched_path = state.path_for(root)
    sched = state.load(sched_path)
    offset = int(sched.get("task_offset", 0) or 0)
    full_total = len(cfg.task_matrix())
    tasks = cfg.build_tasks(task_offset=offset)
    if offset and tasks:
        _log(f"[游标] 第 {int(sched.get('runs_total', 0)) + 1} 轮，task_offset={offset}"
             f" → 首个任务「{tasks[0]['city']} × {tasks[0]['query']}」")

    source = sources.FixtureSource(
        cfg.fixture_path(), block_on_call=2 if simulate_block else 0)
    _log("[模式] 离线 fixture（不会访问任何招聘平台）"
         + ("｜已开启风控演练：第 2 个任务将熔断" if simulate_block else ""))

    st.start_run(run_id, "offline", len(tasks))
    _log(f"[运行] run_id={run_id} 任务 {len(tasks)} 个")

    stats = _collect(cfg, source, st, run_id, tasks, allow_push=do_push)
    circuit = bool(stats.get("circuit_broken"))

    # ── 3) 分析层永远是纯本地计算：熔断也要跑，否则入库岗位全是裸数据 ──
    _analyze(cfg, st)
    if not circuit:
        try:
            _fetch_details(cfg, source, st, stats)
        except sources.SourceBlocked as e:
            # JD 补全阶段同样会撞风控：走同一套熔断处理，不能让它冒泡成 rc=1
            circuit = True
            _handle_circuit(cfg, st, run_id, e, stats, allow_push=do_push)
        if stats.get("details_fetched"):
            _analyze(cfg, st)   # JD 补全后重算一次，0→1 之类信号只在正文里

    stale = st.deactivate_stale(days=3)
    if stale:
        _log(f"[维护] 标记下架 {stale} 条")

    # 按实际成功数推进任务游标
    if tasks:
        new_sched = state.record(
            sched_path, sched, offset=offset,
            done=int(stats.get("tasks_ok", 0)), total_tasks=full_total,
            stop_reason=stats.get("stop_reason", ""))
        _log(f"[游标] 本轮 {stats.get('tasks_ok', 0)}/{len(tasks)} 个任务成功"
             f" → 下轮 task_offset={new_sched['task_offset']}（共 {full_total} 个任务）")

    st.finish_run(
        run_id,
        status="circuit_broken" if circuit
        else ("ok" if stats.get("tasks_failed", 0) == 0 else "partial"),
        tasks_total=stats.get("tasks_total", 0),
        tasks_ok=stats.get("tasks_ok", 0),
        tasks_failed=stats.get("tasks_failed", 0),
        jobs_seen=stats.get("jobs_seen", 0),
        jobs_new=stats.get("jobs_new", 0),
        details_fetched=stats.get("details_fetched", 0),
        stop_reason=stats.get("stop_reason", ""),
    )

    # ── 4) 日报 ──
    if stats.get("jobs_new", 0) > 0:
        md = report.build_digest(st, cfg, stats)
    else:
        md = report.build_empty_digest(cfg, stats) if cfg.get("push.push_when_no_new", True) else ""
    _log("\n" + "=" * 62 + "\n日报预览\n" + "=" * 62)
    _log(md or "(无新增且配置为不推空跑回执)")

    if do_push and md:
        hook = cfg.webhook()
        d_hash = report.digest_hash(md)
        today = store.today_str()
        dup = st.push_already_done(today, d_hash)
        if dup:
            _log(f"[推送] 跳过：今日同内容已推送过({dup['pushed_at']})")
        else:
            res = report.push_markdown(hook, md, int(cfg.get("push.max_content_bytes", 4000)))
            st.record_push(today, d_hash, "ok" if res["ok"] else "failed",
                           res.get("chunks", 0), res.get("error", ""))
            _log(f"[推送] {'成功' if res['ok'] else '失败: ' + str(res.get('error'))}"
                 f" ({res.get('chunks', 0)} 片)")

    _log(f"\n[完成] 新增 {stats.get('jobs_new', 0)} 条 | 在招 {st.count_active()} 条"
         f"（AI 向 {st.count_active_ai()} 条）| 耗时 {stats.get('elapsed', '-')}")
    return RC_CIRCUIT if circuit else RC_OK


def cmd_report(cfg: Any) -> int:
    st = store.Store(cfg.db_path(), cfg.schema_path())
    md = report.build_digest(st, cfg, {"tasks_ok": 0, "tasks_total": 0, "elapsed": "-"})
    print(md)
    st.close()
    return 0


def cmd_export(cfg: Any, days: int) -> int:
    st = store.Store(cfg.db_path(), cfg.schema_path())
    since = (datetime.now(CST) - timedelta(days=days)).isoformat(timespec="seconds")
    rows = [dict(r) for r in st.jobs_first_seen_since(since)]
    if not rows:
        _log(f"近 {days} 天无新增，未导出")
        st.close()
        return 0

    fields = cfg.get("output.export_include_fields") or list(rows[0].keys())
    fields = [f for f in fields if f in rows[0]] or list(rows[0].keys())
    stamp = datetime.now(CST).strftime("%Y%m%d")
    out_dir = cfg.export_dir()

    csv_path = out_dir / f"jobs_{stamp}.csv"
    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k) for k in fields})

    json_path = out_dir / f"jobs_{stamp}.json"
    json_path.write_text(json.dumps(rows, ensure_ascii=False, indent=1, default=str),
                         encoding="utf-8")
    _log(f"[导出] {len(rows)} 条岗位 → {csv_path.name} / {json_path.name}（{out_dir}）")
    st.close()
    return 0


def cmd_cooldown(cfg: Any, *, clear: bool = False) -> int:
    p = state.risk_path_for(cfg.root)
    if clear:
        state.risk_clear(p)
        _log("[冷却] 已清除")
        return 0
    cooling, det = state.risk_active(p)
    if not det:
        _log("[冷却] 无冷却记录")
    elif cooling:
        _log(f"[冷却] 冷却中：code={det.get('code')} 到期 {det.get('cooldown_until')}"
             f"（剩 {det.get('remain_hours')}h）")
    else:
        _log(f"[冷却] 已过期：期满于 {det.get('cooldown_until')}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="radar", description="job-radar：可评测的岗位匹配雷达")
    p.add_argument("--config", default=None, help="配置文件路径")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check", help="体检：配置 / 数据源 / 金标 / 冷却状态")

    pr = sub.add_parser("run", help="跑完整闭环（离线 fixture）")
    pr.add_argument("--push", action="store_true", help="推送到企业微信（需 WECOM_WEBHOOK）")
    pr.add_argument("--force", action="store_true", help="忽略冷却闸强制跑一轮")
    pr.add_argument("--simulate-block", action="store_true",
                    help="演练数据源风控：第 2 个任务熔断并写冷却闸")

    sub.add_parser("report", help="只渲染日报")
    sub.add_parser("backtest", help="金标回测：47 条人工判定")

    pe = sub.add_parser("export", help="导出近 N 天新增")
    pe.add_argument("--days", type=int, default=1)

    pc = sub.add_parser("cooldown", help="查看 / 清除冷却闸")
    pc.add_argument("--clear", action="store_true", help="清除冷却闸")

    args = p.parse_args(argv)
    cfg = config.load(args.config)

    if args.cmd == "check":
        return cmd_check(cfg)
    if args.cmd == "run":
        return cmd_run(cfg, do_push=args.push, force=args.force,
                       simulate_block=args.simulate_block)
    if args.cmd == "report":
        return cmd_report(cfg)
    if args.cmd == "export":
        return cmd_export(cfg, args.days)
    if args.cmd == "backtest":
        return backtest_fit.main([args.config] if args.config else [])
    if args.cmd == "cooldown":
        return cmd_cooldown(cfg, clear=args.clear)
    return 1


if __name__ == "__main__":
    sys.exit(main())

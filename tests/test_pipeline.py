"""离线端到端测试：跑 fixture、熔断、冷却闸、分片。

每个用例用独立临时目录（复制 schema 与 fixture），不碰仓库里的 data/。
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from radar import config, main, report, state, store  # noqa: E402


def make_env() -> config.Config:
    root = Path(tempfile.mkdtemp(prefix="job-radar-test-"))
    shutil.copy(ROOT / "schema.sql", root / "schema.sql")
    (root / "fixtures").mkdir()
    for f in ("sample_search.json", "gold_set.json"):
        shutil.copy(ROOT / "fixtures" / f, root / "fixtures" / f)
    data = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    return config.Config(data, root=root)


class TestPipeline(unittest.TestCase):
    def test_run_twice_is_idempotent(self):
        cfg = make_env()
        self.assertEqual(main.cmd_run(cfg, do_push=False), 0)
        st = store.Store(cfg.db_path(), cfg.schema_path())
        n1 = st.count_active()
        ai1 = st.count_active_ai()
        st.close()
        self.assertEqual(n1, 22)
        self.assertEqual(ai1, 10)

        # 第二轮：同样的数据，不应新增任何一条
        self.assertEqual(main.cmd_run(cfg, do_push=False), 0)
        st = store.Store(cfg.db_path(), cfg.schema_path())
        self.assertEqual(st.count_active(), 22)
        st.close()

    def test_circuit_break_writes_cooldown_gate(self):
        cfg = make_env()
        # 第 2 个任务命中「风控」→ 立即熔断，返回码 3，写冷却闸
        rc = main.cmd_run(cfg, do_push=False, simulate_block=True)
        self.assertEqual(rc, main.RC_CIRCUIT)
        gate = state.risk_path_for(cfg.root)
        self.assertTrue(gate.exists())
        cooling, det = state.risk_active(gate)
        self.assertTrue(cooling)
        self.assertEqual(det["code"], "ENVIRONMENT_RISK")

        # 冷却期内再次运行：不打数据源，直接返回 3
        self.assertEqual(main.cmd_run(cfg, do_push=False), main.RC_CIRCUIT)

        # --force 可绕过
        self.assertEqual(main.cmd_run(cfg, do_push=False, force=True), 0)

        # 清除后恢复正常
        state.risk_clear(gate)
        self.assertEqual(main.cmd_run(cfg, do_push=False), 0)


class TestDetailCircuit(unittest.TestCase):
    def test_detail_stage_block_is_handled(self):
        """JD 补全阶段撞风控：必须走熔断（rc=3、写冷却闸、账本 circuit_broken、关连接）。"""
        cfg = make_env()
        created = []

        class TrackingStore(store.Store):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                created.append(self)

        class DetailBlockSource(main.sources.FixtureSource):
            def __init__(self, fixture_path, *, block_on_call=0,
                         block_code="ENVIRONMENT_RISK"):
                # 6 个 search 之后，第 7 次调用落在第一条 detail 上
                super().__init__(fixture_path, block_on_call=7, block_code=block_code)

        with mock.patch.object(main.store, "Store", TrackingStore), \
             mock.patch.object(main.sources, "FixtureSource", DetailBlockSource):
            rc = main.cmd_run(cfg, do_push=False)

        self.assertEqual(rc, main.RC_CIRCUIT)
        gate = state.risk_path_for(cfg.root)
        self.assertTrue(gate.exists())
        cooling, det = state.risk_active(gate)
        self.assertTrue(cooling)
        self.assertEqual(det["code"], "ENVIRONMENT_RISK")

        # 连接已关闭（否则这个 execute 不会报 ProgrammingError）
        self.assertTrue(created)
        with self.assertRaises(sqlite3.ProgrammingError):
            created[0].conn.execute("SELECT 1")

        st = store.Store(cfg.db_path(), cfg.schema_path())
        run = st.conn.execute(
            "SELECT status, stop_reason FROM collect_runs ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(run["status"], "circuit_broken")
        self.assertIn("熔断", run["stop_reason"])
        t = st.conn.execute(
            "SELECT status, error_code FROM task_log WHERE query='(detail)'"
        ).fetchone()
        self.assertIsNotNone(t)
        self.assertEqual(t["status"], "circuit_broken")
        self.assertEqual(t["error_code"], "ENVIRONMENT_RISK")
        st.close()


class TestUpsertRobustness(unittest.TestCase):
    def test_none_title_and_welfare_string(self):
        cfg = make_env()
        st = store.Store(cfg.db_path(), cfg.schema_path())
        src = {"query": "q", "city": "深圳"}
        _, new_n, _ = st.upsert_jobs(
            [{"job_id": "x1", "title": None, "company": None,
              "welfare": "五险一金", "salary": "10-20K"}], src)
        self.assertEqual(new_n, 1)
        row = st.conn.execute(
            "SELECT title, benefits FROM jobs WHERE job_id='x1'").fetchone()
        self.assertEqual(row["title"], "")
        self.assertEqual(row["benefits"], "五险一金")

        # 已入库的岗位：非空的新值要覆盖旧值
        st.upsert_jobs(
            [{"job_id": "x1", "title": "AI 产品经理", "salary": "20-30K"}], src)
        row = st.conn.execute(
            "SELECT title, salary_raw FROM jobs WHERE job_id='x1'").fetchone()
        self.assertEqual(row["title"], "AI 产品经理")
        self.assertEqual(row["salary_raw"], "20-30K")

        # 空值不能把已有内容清空
        st.upsert_jobs([{"job_id": "x1", "title": "", "salary": ""}], src)
        row = st.conn.execute(
            "SELECT title, salary_raw FROM jobs WHERE job_id='x1'").fetchone()
        self.assertEqual(row["title"], "AI 产品经理")
        self.assertEqual(row["salary_raw"], "20-30K")
        st.close()


class TestDigest(unittest.TestCase):
    def test_chunk_respects_byte_limit(self):
        md = "\n".join(f"> **岗位 {i}** 描述" + "⭐" * 20 for i in range(300))
        chunks = report.chunk_markdown(md, max_bytes=4000)
        self.assertGreater(len(chunks), 1)
        for c in chunks:
            self.assertLessEqual(len(c.encode("utf-8")), 4000)

    def test_long_line_not_truncated_multibyte(self):
        md = "⭐" * 2000
        chunks = report.chunk_markdown(md, max_bytes=4000)
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), md)
        for c in chunks:
            self.assertLessEqual(len(c.encode("utf-8")), 4000)

    def test_push_suffix_stays_within_budget(self):
        captured = []

        def fake_post(url, payload, timeout=20):
            captured.append(payload["markdown"]["content"])
            return {"errcode": 0}

        md = "\n".join("⭐" * 100 for _ in range(100))
        with mock.patch.object(report, "_post_json", fake_post):
            res = report.push_markdown("http://example.invalid", md, max_bytes=4000)
        self.assertTrue(res["ok"])
        self.assertGreater(len(captured), 1)
        for c in captured:
            self.assertLessEqual(len(c.encode("utf-8")), 4000)
            self.assertIn("— ", c)

    def test_small_digest_single_chunk(self):
        self.assertEqual(len(report.chunk_markdown("hello\nworld")), 1)

    def test_digest_contains_tiers(self):
        cfg = make_env()
        main.cmd_run(cfg, do_push=False)
        st = store.Store(cfg.db_path(), cfg.schema_path())
        md = report.build_digest(st, cfg, {"tasks_ok": 6, "tasks_total": 6, "elapsed": "0s"})
        st.close()
        self.assertIn("今日必投", md)
        self.assertIn("S·", md)
        self.assertLessEqual(len(md.encode("utf-8")), 4000)


class TestCursor(unittest.TestCase):
    def test_advance_wraps(self):
        self.assertEqual(state.advance(0, 6, 27), 6)
        self.assertEqual(state.advance(24, 6, 27), 3)
        self.assertEqual(state.advance(26, 2, 27), 1)
        self.assertEqual(state.advance(5, 0, 27), 5)

    def test_consecutive_runs_differ(self):
        cfg = make_env()
        self.assertEqual(len(cfg.task_matrix()), 27)
        a = cfg.build_tasks(task_offset=0)
        b = cfg.build_tasks(task_offset=6)
        self.assertEqual(len(a), 6)
        self.assertNotEqual(a, b)

    def test_run_advances_cursor(self):
        cfg = make_env()
        main.cmd_run(cfg, do_push=False)
        s = state.load(state.path_for(cfg.root))
        self.assertEqual(s["task_offset"], 6)


if __name__ == "__main__":
    unittest.main()

"""离线端到端测试：跑 fixture、熔断、冷却闸、分片。

每个用例用独立临时目录（复制 schema 与 fixture），不碰仓库里的 data/。
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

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


class TestDigest(unittest.TestCase):
    def test_chunk_respects_byte_limit(self):
        md = "\n".join(f"> **岗位 {i}** 描述" + "⭐" * 20 for i in range(300))
        chunks = report.chunk_markdown(md, max_bytes=4000)
        self.assertGreater(len(chunks), 1)
        for c in chunks:
            self.assertLessEqual(len(c.encode("utf-8")), 4000)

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
        self.assertEqual(state.advance(0, 6, 3), 0)
        self.assertEqual(state.advance(0, 1, 3), 1)
        self.assertEqual(state.advance(2, 2, 3), 1)


if __name__ == "__main__":
    unittest.main()

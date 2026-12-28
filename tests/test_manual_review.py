"""半自动复核脚本的离线测试：评分、分档、C 级归因、对比、CLI 落盘。

不碰真实数据，全部用临时 JSON。
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import manual_review  # noqa: E402
from radar.config import load  # noqa: E402


def _write(tmp: Path, name: str, jobs: list[dict], date: str = "2026-12-28", source: str = "测试 · 深圳") -> Path:
    p = tmp / name
    p.write_text(json.dumps({"date": date, "source": source, "jobs": jobs}, ensure_ascii=False), encoding="utf-8")
    return p


class TestManualReview(unittest.TestCase):
    def setUp(self):
        self.cfg = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="job-radar-manual-"))

    def test_tiers_and_buckets(self):
        f = _write(self.tmp, "d.json", [
            {"title": "智能体应用产品经理", "company": "云帆科技", "salary_raw": "30-45K·15薪",
             "experience": "3-5年", "education": "学历不限", "city": "深圳"},
            {"title": "AI产品经理（0-1新业务）", "company": "星澜智能科技", "salary_raw": "25-40K·14薪",
             "experience": "经验不限", "education": "本科", "city": "深圳"},
            {"title": "AI销售经理", "company": "智推科技", "salary_raw": "20-30K",
             "experience": "3-5年", "education": "本科", "city": "深圳"},
            {"title": "AI产品经理", "company": "小豆科技", "salary_raw": "12-16K",
             "experience": "经验不限", "education": "本科", "city": "深圳"},
        ])
        batches = manual_review.load_batches([f])
        rows, _ = manual_review.score_batches(batches, self.cfg)
        good = [r["fit_tier"] for r in rows if r["fit_score"] >= 66]
        self.assertEqual(sorted(good), ["A", "S"])
        # 硬门槛：销售、薪资下限 < 18K 都被归到 C
        c_buckets = {manual_review.reject_bucket(r) for r in rows if r["fit_tier"] == "C"}
        self.assertIn("销售/渠道岗", c_buckets)
        self.assertIn("薪资下限 < 18K", c_buckets)

        md = manual_review.render_report(rows, batches, [])
        self.assertIn("### S 级 1 条", md)
        self.assertIn("### A 级 1 条", md)
        self.assertIn("## 被筛掉的 2 条（C 级）", md)
        self.assertIn("| 薪资下限 < 18K | 1 |", md)
        self.assertIn("| 销售/渠道岗 | 1 |", md)
        self.assertIn("本科门槛(可争取)", md)

    def test_compare_new_and_gone(self):
        prev = _write(self.tmp, "prev.json", [
            {"title": "AI产品经理", "company": "老公司", "salary_raw": "25-35K",
             "experience": "经验不限", "education": "本科", "city": "深圳"},
            {"title": "智能体应用产品经理", "company": "云帆科技", "salary_raw": "30-45K·15薪",
             "experience": "3-5年", "education": "学历不限", "city": "深圳"},
        ], date="2026-12-27")
        cur = _write(self.tmp, "cur.json", [
            # 标题多了空格，应视为同一条（不算新进/掉出）
            {"title": "智能体应用 产品经理", "company": "云帆科技", "salary_raw": "30-45K·15薪",
             "experience": "3-5年", "education": "学历不限", "city": "深圳"},
            {"title": "AI产品经理（0-1新业务）", "company": "星澜智能科技", "salary_raw": "25-40K·14薪",
             "experience": "经验不限", "education": "本科", "city": "深圳"},
        ])
        prev_rows, _ = manual_review.score_batches(manual_review.load_batches([prev]), self.cfg)
        cur_rows, _ = manual_review.score_batches(manual_review.load_batches([cur]), self.cfg)
        new, gone = manual_review.compare_rows(cur_rows, prev_rows)
        self.assertEqual([r["company"] for r in new], ["星澜智能科技"])
        self.assertEqual([r["company"] for r in gone], ["老公司"])

        md = manual_review.render_report(cur_rows, manual_review.load_batches([cur]), [], {
            "new": new, "gone": gone, "label": "2026-12-27",
        })
        self.assertIn("## 对比上一次（2026-12-27）", md)
        self.assertIn("**新进 1 条**", md)
        self.assertIn("**掉出 1 条**", md)

    def test_cli_writes_report(self):
        f = _write(self.tmp, "one.json", [
            {"title": "AI产品经理", "company": "小豆科技", "salary_raw": "12-16K",
             "experience": "经验不限", "education": "本科", "city": "深圳"},
        ])
        out = self.tmp / "report.md"
        rc = manual_review.main([str(f), "--out", str(out)])
        self.assertEqual(rc, 0)
        text = out.read_text(encoding="utf-8")
        self.assertIn("# 人工复核 · 深圳 · 2026-12-28", text)
        self.assertIn("## 被筛掉的 1 条（C 级）", text)

    def test_bad_input_returns_2(self):
        bad = self.tmp / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        self.assertEqual(manual_review.main([str(bad)]), 2)
        missing = self.tmp / "missing.json"
        missing.write_text(json.dumps({"jobs": [{"title": "只有标题"}]}), encoding="utf-8")
        self.assertEqual(manual_review.main([str(missing)]), 2)

    def test_sample_fixture_runs(self):
        rc = manual_review.main([str(ROOT / "fixtures" / "manual_sample.json"), "--out", str(self.tmp / "s.md")])
        self.assertEqual(rc, 0)
        text = (self.tmp / "s.md").read_text(encoding="utf-8")
        for needle in ("### S 级 1 条", "### A 级 1 条", "## B 级 1 条", "## 被筛掉的 2 条"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()

"""fit 评分与金标回测的单元测试。

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from radar import analyze, backtest_fit, config, fit  # noqa: E402

BASE = {
    "title": "AI产品经理",
    "company": "某公司",
    "salary_raw": "25-40K",
    "city": "深圳",
    "experience": "经验不限",
    "education": "学历不限",
    "company_scale": "100-499人",
    "company_stage": "A轮",
    "industry": "人工智能",
    "labels": "",
    "benefits": "",
}


def score_with(**overrides):
    cfg = config.load()
    row = dict(BASE)
    row.update(overrides)
    return fit.score(row, cfg)


class TestGoldSet(unittest.TestCase):
    def test_gold_47_passed(self):
        """改词表/权重后，金标 47 条必须全部仍然通过。"""
        cfg = config.load()
        passed, total = backtest_fit.run_gold(cfg, verbose=False)
        self.assertEqual(total, 47)
        self.assertEqual(passed, total)


class TestSalaryParse(unittest.TestCase):
    def test_range_with_months(self):
        self.assertEqual(analyze.parse_salary("25-50K·16薪"), (25000, 50000, 16, "monthly"))

    def test_wan(self):
        self.assertEqual(analyze.parse_salary("1.5-2.5万"), (15000, 25000, None, "monthly"))

    def test_daily(self):
        lo, hi, months, kind = analyze.parse_salary("300-500元/天")
        self.assertEqual((lo, hi, months, kind), (6525, 10875, None, "daily"))

    def test_negotiable(self):
        self.assertEqual(analyze.parse_salary("面议"), (None, None, None, "negotiable"))


class TestFitRules(unittest.TestCase):
    def test_salary_floor_reject(self):
        r = score_with(salary_raw="12-16K")
        self.assertEqual(r["fit_track"], "reject")
        self.assertEqual(r["fit_tier"], "C")

    def test_master_reject(self):
        r = score_with(education="硕士")
        self.assertEqual(r["fit_track"], "reject")

    def test_sales_reject(self):
        r = score_with(title="AI销售经理")
        self.assertEqual(r["fit_track"], "reject")
        self.assertEqual(r["fit_role"], "销售/渠道")

    def test_tech_reject(self):
        r = score_with(title="大模型算法工程师", salary_raw="40-60K")
        self.assertEqual(r["fit_track"], "reject")
        self.assertEqual(r["fit_role"], "技术研发")

    def test_bachelor_cap_a(self):
        r = score_with(education="本科")
        self.assertEqual(r["fit_tier"], "A")
        self.assertIn("本科门槛", r["fit_flags"])

    def test_salary_edge_cap_b(self):
        r = score_with(salary_raw="18-25K", education="学历不限")
        self.assertEqual(r["fit_tier"], "B")
        self.assertIn("差2K", r["fit_flags"])

    def test_non_target_city_cap_b(self):
        r = score_with(city="汕头")
        self.assertEqual(r["fit_tier"], "B")
        self.assertIn("非重点城市", r["fit_flags"])

    def test_strong_fit_is_s(self):
        r = score_with()
        self.assertEqual(r["fit_track"], "ai")
        self.assertEqual(r["fit_tier"], "S")
        self.assertGreaterEqual(r["fit_score"], 80)
        self.assertIn("=", r["fit_reason"])

    def test_reason_is_explainable(self):
        r = score_with()
        self.assertIn("AI产品", r["fit_reason"])
        self.assertIn("深圳", r["fit_reason"])


if __name__ == "__main__":
    unittest.main()

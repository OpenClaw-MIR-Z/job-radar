"""配置加载。零依赖：只用标准库 json。"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CST = timezone(timedelta(hours=8))


def _load_dotenv(path: Path) -> None:
    """极简 .env 读取：不覆盖已存在的环境变量。"""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


class Config:
    def __init__(self, data: dict[str, Any], root: Path = ROOT) -> None:
        self._d = data
        self.root = root
        _load_dotenv(root / ".env")

    # ── 便捷访问器 ────────────────────────────────────────────
    def get(self, path: str, default: Any = None) -> Any:
        """点号路径取值，如 cfg.get("fit.tiers.S")。"""
        node: Any = self._d
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    @property
    def cities(self) -> list[str]:
        return list(self.get("monitor.cities", []))

    @property
    def queries(self) -> list[str]:
        return list(self.get("monitor.queries", []))

    def db_path(self) -> Path:
        p = Path(self.get("output.db_path", "data/radar.db"))
        return p if p.is_absolute() else self.root / p

    def schema_path(self) -> Path:
        return self.root / "schema.sql"

    def fixture_path(self) -> Path:
        p = Path(self.get("source.fixture", "fixtures/sample_search.json"))
        return p if p.is_absolute() else self.root / p

    def export_dir(self) -> Path:
        p = Path(self.get("output.export_dir", "exports"))
        d = p if p.is_absolute() else self.root / p
        d.mkdir(parents=True, exist_ok=True)
        return d

    def webhook(self) -> str:
        env_name = self.get("push.wecom_webhook_env", "WECOM_WEBHOOK")
        return os.environ.get(env_name, "").strip()

    def task_matrix(self) -> list[dict[str, Any]]:
        """完整任务矩阵：关键词（按 tm_yday 轮转）× 城市 × 页，不截断。

        排序：关键词外层、城市内层。原因：任务会被 max_tasks_per_run 截断；
        若城市在外层，一个词就能吃掉全部配额，后面的城市整城丢失。
        """
        pages = int(self.get("monitor.pages_per_task", 1))
        hard_cap_page = int(self.get("rate_limit.max_page_per_query_city", 3))
        pages = max(1, min(pages, hard_cap_page))

        queries = self.queries
        if queries:
            offset = datetime.now(CST).timetuple().tm_yday % len(queries)
            queries = queries[offset:] + queries[:offset]

        tasks: list[dict[str, Any]] = []
        for query in queries:
            for city in self.cities:
                for page in range(1, pages + 1):
                    tasks.append({"query": query, "city": city, "page": page})
        return tasks

    def build_tasks(self, task_offset: int = 0) -> list[dict[str, Any]]:
        """本轮任务：从完整矩阵的 task_offset 处环形取 max_tasks_per_run 个。

        游标是「完整矩阵里的扁平下标」，由 state.py 持久化、按上轮实际成功数推进。
        这样每轮的起点一定前移（不再被「上限恰好是城市数的倍数」卡住不动），
        长期跑下来整个矩阵都会被覆盖到。
        """
        cap = int(self.get("rate_limit.max_tasks_per_run", 40))
        full = self.task_matrix()
        if not full:
            return []
        k = int(task_offset) % len(full)
        ring = full[k:] + full[:k]
        return ring[:max(0, cap)]


def load(path: str | Path | None = None) -> Config:
    cfg_path = Path(path) if path else ROOT / "config.json"
    if not cfg_path.exists():
        raise FileNotFoundError(f"配置文件不存在: {cfg_path}")
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    return Config(data, root=cfg_path.resolve().parent)

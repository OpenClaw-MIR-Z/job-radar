"""数据源接口 + 离线 fixture 数据源。

真实世界的岗位数据来自招聘平台；这份公开版只带一个 **离线 fixture 数据源**：
数据是构造样例，形状与真实卡片一致，用来把「采集 → 去重 → 打分 → 日报 → 推送」
整条链路和熔断保护跑通，不依赖任何平台账号。

要接真实数据时，只需实现同样的两个方法：

    class MySource:
        def search(self, query: str, city: str, page: int) -> list[dict]: ...
        def detail(self, security_id: str) -> dict: ...

字段（可选，缺省为空）：
    job_id / security_id / title / company / salary / city / district /
    experience / education / labels / benefits / employment_type /
    company_scale / company_stage / industry / description

风控约定：
    数据源发现平台返回风控/限流信号时，抛 SourceBlocked(code, message)，
    由上层立即熔断（不重试、不绕过），并写入冷却闸。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class SourceBlocked(Exception):
    """数据源明确拒绝服务（风控/环境异常/限流）。上层必须熔断，不要重试。"""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class FixtureSource:
    """离线演练数据源。

    从 fixtures/sample_search.json 读一批构造岗位；search 按城市过滤，
    detail 返回预设的 JD 文本。可传 block_on_call=N 模拟数据源在第 N 次
    调用时返回风控信号（用于演练熔断与冷却闸）。
    """

    def __init__(self, fixture_path: Path, *, block_on_call: int = 0,
                 block_code: str = "ENVIRONMENT_RISK") -> None:
        data = json.loads(fixture_path.read_text(encoding="utf-8"))
        self.items: list[dict[str, Any]] = data["search_items"]
        self.details: dict[str, dict[str, Any]] = data.get("details", {})
        self.calls = 0
        self.block_on_call = int(block_on_call or 0)
        self.block_code = block_code

    def _tick(self) -> None:
        self.calls += 1
        if self.block_on_call and self.calls >= self.block_on_call:
            raise SourceBlocked(
                self.block_code,
                "数据源返回环境异常（示例：风控信号），本轮立即熔断",
            )

    def search(self, query: str, city: str, page: int = 1, **kw: Any) -> list[dict[str, Any]]:
        self._tick()
        out: list[dict[str, Any]] = []
        for it in self.items:
            if it.get("city") == city:
                item = dict(it)
                item["source_query"] = query
                out.append(item)
        return out

    def detail(self, security_id: str, job_id: str = "", lid: str = "") -> dict[str, Any]:
        self._tick()
        return self.details.get(security_id, {})

"""job-radar —— 一个「可评测、可解释、可自愈」的岗位匹配雷达。

模块：
    config    配置加载（点号路径取值）
    sources   数据源接口 + 离线 fixture 数据源
    store     SQLite 存储：去重 / 增量 / 运行账本 / 推送幂等
    analyze   结构化：薪资解析、AI 子领域、职级
    fit       个人匹配评分（主线）：硬门槛 → 加权 → 风险封顶
    report    日报生成 + 长消息分片 + 推送
    state     城市轮转游标 + 数据源熔断冷却闸
    main      CLI 编排
    backtest  金标回测：用人工标注反验评分口径
"""

__version__ = "1.0.0"

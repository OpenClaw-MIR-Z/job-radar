# job-radar

> 把「每天刷招聘网站 3 小时」变成「每天看 3 条该投的岗位」的小系统。
> **可评测**（47 条人工金标约束评分口径）、**可解释**（每条推荐都能拆出分数）、**可自愈**（数据源出问题自动熔断，不硬撞）。

> 本仓库是个人在用的版本脱敏而来：去掉了平台接入层与账号相关代码，只保留**离线数据源 + 全部核心逻辑**。
> 所有示例岗位均为构造数据，公司名已脱敏。

📝 项目介绍（知乎）：https://zhuanlan.zhihu.com/p/2120603429366255709

---

## 快速开始

只依赖 Python 3.10+ 标准库，不需要 API key、不需要联网。

```bash
python3 -m radar.main check       # 环境体检：配置 / 数据源 / 金标 / 冷却状态
python3 -m radar.main backtest    # 金标回测：47/47
python3 -m radar.main run         # 离线跑一轮（fixture：22 条构造岗位）
python3 -m unittest discover -s tests -v    # 31 个测试
```

想看完整演示：`bash demo/demo.sh`（每步自动停 7 秒，`DEMO_PACE` 可调，`--step` 改为按回车；分镜与口播稿见 [`docs/DEMO.md`](docs/DEMO.md)）。

可选：接企业微信推送（不配也能跑，只是不推送）：

```bash
echo "WECOM_WEBHOOK=https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=..." > .env
python3 -m radar.main run --push
```

---

## 一轮长什么样

`python3 -m radar.main run` 的输出（有删节）：

```
[模式] 离线 fixture（不会访问任何招聘平台）
[运行] run_id=20261227-174250-8451 任务 6 个

[1/6] 深圳 × 大模型产品经理 p1
      见到 10 条，新增 10 条
...
[分析] 完成 22 条岗位的结构化 + fit 评分
[补全] 计划补全 5 条 JD
[补全] 完成 3/5 条

**求职雷达 · 日报 2026-12-27**
> 新增 22 条 · 今日必投(S/A) 8 条 · 边缘(B) 2 条 · 保底 1 条 · 在招 AI 向岗位存量 10

🔥 今日必投 Top 8
[S·100] 智能体应用产品经理 · 深圳 · 30-45K·15薪 · 3-5年/学历不限
         AI产品32 · AI15 · 0→1(从0到1)12 · 3-5年8 · 学历不限12 · 薪资16 · 交付4 · 平台4 · 深圳5 = 100
[A·100] AI产品经理（0-1新业务）· 深圳 · 25-40K·14薪 · 经验不限/本科
         ⚠ 本科门槛(可争取)
...
```

> `A·100` 读作「加权分 100，因本科门槛封顶 A」——分数保留原始值，封顶只作用在等级上，同档内仍可按分数排序。

---

## 架构

```
   数据源（本品：fixture；真实场景：任意招聘平台适配器）
        │  search(query, city, page) -> list[dict]
        │  detail(security_id)       -> {description, address}
        ▼
   store.py      SQLite(WAL)
        │       去重：job_id → security_id → sha1(title|company|city)
        │       增量：first_seen_at；原始 JSON 留档 raw_json
        ▼
   analyze.py    结构化：parse_salary / ai_subdomain / seniority
        ▼
   fit.py        匹配评分：硬门槛 → 加权 → 风险封顶
        │        输出 fit_score / fit_tier / fit_track / fit_role / fit_reason / fit_flags
        ▼
   report.py     日报：今日必投(S/A) → 边缘(B) → 保底 → 采集状态
        │        超 4000 字节按行分片；push_log 幂等（同一天同内容只推一次）
        ▼
   发送 / 落盘

   失败路径：sources.SourceBlocked → 熔断 + 写冷却闸（state.py）→ 冷却期内 run 直接返回 rc=3
```

## 评分怎么算（fit）

所有词表、权重、阈值都在 `config.json` 的 `fit.*` 段，**改口径不改代码**。

| 阶段 | 规则 | 例 |
|---|---|---|
| ① 硬门槛（命中即 reject，0 分） | 排除词、硕士/博士、薪资下限低于边缘线、技术研发岗、销售/渠道岗、兼职/实习 | `AI销售经理`、`大模型算法工程师`、`12-16K` |
| ② 正向加权 | 岗位族 base(15~35) + AI 相关(≤15) + 0→1 信号(≤12) + 经验(≤10) + 学历(≤12) + 薪资(≤16) + 可迁移运营(≤8) + 平台(≤5) + 城市(≤5) | `AI产品经理` 经验不限 / 学历不限 → 88 分 S |
| ③ 风险封顶 | 本科门槛 → 最高 A；薪资 18–20K 边缘 → 最高 B；非目标城市 → 最高 B；认不出岗位族 → 最高 B；含提成 / 小微公司 → 扣分并打标 | 同一岗位要求本科 → 等级从 S 降到 A，标记「本科门槛(可争取)」 |

**等级**：S ≥ 80 ｜ A ≥ 66 ｜ B ≥ 52 ｜ 其余 C（reject）。
**输出为什么可解释**：`fit_reason` 是一行加法，面试里可以指着它解释每一项为什么加/减。

### 金标回测（`backtest`）

用 47 条人工判定的岗位当考卷：改词表、改权重后跑一遍，**任何一条判定翻转都会 FAIL**。

| expect（人工结论） | 条数 | 评分器必须给出 |
|---|---|---|
| strong（主攻） | 5 | `ai` 赛道且 S/A |
| warn（达标有风险） | 5 | `ai` 赛道且 S/A/B |
| edge（差一点） | 1 | `ai` 赛道且 B |
| fallback（非 AI 运营保底） | 6 | `fallback` 赛道 |
| reject（不符合/避坑） | 30 | `reject` 或 C |

当前：**通过 47/47**。校准过程（金标全过、旧数据却暴露出 4 个泛化错误）见 [`docs/CALIBRATION.md`](docs/CALIBRATION.md)。

---

## 为什么这么设计

1. **规则打分，而不是 LLM 打分。** 要的是可复现、零成本、可回归：同一批岗位永远给同一个分，改口径能马上回测。JD 正文的语义理解应该放在下一层（抽取），而不是让它直接决定「投不投」。
2. **硬门槛先于加权。** 先筛掉不看学历的销售岗，再谈加分；否则「高薪 + 名企 + 0→1」会把一个销售岗顶进 S。
3. **封顶（cap）而不是扣分。** 本科门槛不该把一条好岗位扣到 C，但也不该让它排在「学历不限」前面——封顶 A 就够了，标签写明「可争取」，由人来决定。
4. **失败优先设计。** 数据源会拦、会限流。`SourceBlocked` → 立即熔断（不重试、不绕过）→ 写 24h 冷却闸 → 后续调度直接跳过；任务游标按**实际成功数**在完整任务矩阵里环形推进，被截断的任务下轮优先补上，尾部任务不会被饿死。
5. **评测先行。** 先定义「什么算对」，再改规则；每次改动都跑 `backtest` 和 31 个单测。

---

## 目录结构

```
job-radar/
├── radar/
│   ├── config.py        配置加载（点号路径 / 任务矩阵 / 任务游标）
│   ├── sources.py       数据源接口 + FixtureSource（可模拟风控）
│   ├── store.py         SQLite：去重 / 增量 / 运行账本 / 推送幂等
│   ├── analyze.py       薪资归一化 / AI 子领域 / 职级
│   ├── fit.py           匹配评分（核心）
│   ├── report.py        日报 / 分片 / 企微 markdown 推送
│   ├── state.py         任务游标 + 熔断冷却闸
│   ├── backtest_fit.py  金标回测
│   └── main.py          CLI 编排
├── fixtures/
│   ├── sample_search.json   22 条构造岗位（覆盖 S/A/B/保底/reject 五档）
│   ├── manual_sample.json   半自动复核输入样例（4 条构造岗位）
│   └── gold_set.json        47 条人工金标（公司名已脱敏）
├── docs/
│   ├── CALIBRATION.md       评分校准记录（4 个泛化错误怎么修）
│   ├── DEMO.md              3 分钟 demo 录制包（分镜 + 口播稿）
│   └── case_study.md        一页案例：问题 → 做法 → 结果 → 反思
├── scripts/
│   └── manual_review.py     半自动复核：人工抄录 JSON → fit 评分 → 报告 / 企微
├── demo/
│   └── demo.sh              录屏用演示脚本（/tmp 干净副本，不碰真实数据）
├── tests/                   31 个单测（评分、金标、熔断、冷却、分片、半自动）
├── schema.sql
├── config.json
└── .env.example
```

## 常用命令

| 命令 | 作用 |
|---|---|
| `python3 -m radar.main check` | 体检：配置 / 数据源 / 金标 / 冷却状态 |
| `python3 -m radar.main run` | 离线跑完整闭环（不推送） |
| `python3 -m radar.main run --push` | 同上 + 推企业微信（需 `WECOM_WEBHOOK`） |
| `python3 -m radar.main run --simulate-block` | 演练数据源风控：第 2 个任务熔断 + 写冷却闸 |
| `python3 -m radar.main run --force` | 忽略冷却闸强制跑一轮 |
| `python3 -m radar.main backtest` | 金标回测（退出码 0 = 47/47） |
| `python3 -m radar.main report` | 只渲染日报 |
| `python3 -m radar.main export --days 7` | 导出近 N 天新增为 CSV / JSON |
| `python3 -m radar.main cooldown [--clear]` | 查看 / 清除冷却闸 |

退出码：`0` 正常；`3` 熔断或冷却中（调度器据此决定是否补跑）。

## 平台风控时：半自动复核

主采集器碰到平台风控会熔断、写冷却闸，到期前不再发请求。真到了这两周还想看岗位，就走**半自动**：
用自己的浏览器翻页，把卡片抄成 JSON，再用同一个 `fit` 口径出报告 —— **评分逻辑一行不改**，
所以「半自动看的」和「自动看的」是同一把尺子。

输入格式（一个 JSON 对应一个城市 / 一屏）：

```json
{
  "date": "2026-12-28",
  "source": "示例招聘平台 · 手动翻页 · 深圳 · 关键词「AI产品经理」",
  "note": "可选说明",
  "jobs": [
    {"title": "AI产品经理（0-1新业务）", "company": "星澜智能科技", "salary_raw": "25-40K·14薪",
     "experience": "经验不限", "education": "本科", "city": "深圳"}
  ]
}
```

```bash
python3 scripts/manual_review.py fixtures/manual_sample.json          # 样例报告（打印到 stdout）
python3 scripts/manual_review.py today/*.json --out report.md         # 写报告
python3 scripts/manual_review.py today/*.json --compare yesterday/*.json --out report.md
python3 scripts/manual_review.py today/*.json --push                  # 推企微摘要（需 WECOM_WEBHOOK）
```

报告包含：S/A 级表格（分数、城市、岗位、公司、薪资、经验/学历）、标记汇总（本科门槛 / 薪资边缘等）、
B 级边缘列表、C 级原因分布与典型、以及可选的「对比上一次」新进 / 掉出。
输入缺 `jobs` 或缺 `title` / `company` 会直接报错退出（`rc=2`），不静默跳过。

设计取舍：这条路的输入是人抄的，**不做任何自动补全**（公司规模 / JD / 标签都没有），
所以平台的加分会比自动链路少 —— 分数只用于同口径下排序和筛掉硬门槛，不追求绝对可比。

## 接真实数据源

实现两个方法即可，其余全部复用：

```python
# radar/sources.py 里照着 FixtureSource 写一个类
class MySource:
    def search(self, query: str, city: str, page: int = 1) -> list[dict]:
        ...
    def detail(self, security_id: str) -> dict:
        ...
```

字段约定见 `radar/sources.py` 顶部注释；遇到平台风控/限流，抛 `SourceBlocked(code, message)`，让上层熔断。

## 已知限制（诚实版）

- **公开版只有离线 fixture**，不包含任何平台爬虫或接口；真实数据源要自己接。
- **评分口径是「一个人」的画像**（配置里可换）：非科班、约 10 年运营/管理经验、要底薪 ≥20K、accept 0→1、主战场深圳。换人改 `fit.*` 即可，但阈值需要用新的金标重新校准。
- 没有做 JD 正文的 LLM 抽取（目前只用关键词），没有做简历匹配，也没有自动投递。
- 47 条金标来自同一批人工筛选，**存在过拟合风险**：在真实全网数据上的命中率还没有公开的对照实验（见 CALIBRATION 的「还没验证的」一节）。

## License

MIT

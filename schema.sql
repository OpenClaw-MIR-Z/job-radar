-- job-radar · 存储结构 (SQLite)
-- 设计原则：
--   1) 去重键唯一：jobs.job_id 为主键（数据源内的稳定 ID），security_id 作备用键
--   2) 增量判定靠 first_seen_at（首次入库时间），不是采集时间
--   3) 原始 JSON 一律留档（raw_json），便于字段变更后回溯重解析
--   4) 运行日志与业务数据同库不同表，便于分离清理

PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

-- ─────────────────────────────────────────────────────────────
-- 1. 职位主表
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS jobs (
    job_id            TEXT PRIMARY KEY,          -- 数据源内稳定 ID
    security_id       TEXT,                      -- 详情接口所需的备用键
    job_key           TEXT NOT NULL,             -- 去重兜底键: job_id || security_id || hash

    title             TEXT NOT NULL,
    company           TEXT,
    salary_raw        TEXT,                      -- 原始文本，如 "25-50K·16薪"
    salary_min        INTEGER,                   -- 归一化月薪下限（元）
    salary_max        INTEGER,                   -- 归一化月薪上限（元）
    salary_months     INTEGER,                   -- 薪资月数，如 16
    pay_type          TEXT,                      -- 计薪方式: monthly/daily/negotiable/unknown
    city              TEXT,
    district          TEXT,
    business_district TEXT,
    experience        TEXT,
    education         TEXT,
    labels            TEXT,                      -- 技能/标签，顿号分隔
    benefits          TEXT,                      -- 福利标签
    employment_type   TEXT,                      -- 全职/兼职/实习
    company_scale     TEXT,
    company_stage     TEXT,
    industry          TEXT,
    address           TEXT,

    -- JD 全文（detail 阶段补齐）
    description       TEXT,
    detail_status     TEXT DEFAULT 'not_requested',   -- not_requested/ok/failed

    -- 结构化（analyze 阶段）
    ai_subdomain      TEXT,                      -- 大模型/AIGC/多模态/NLP/Agent/具身智能/…
    ai_confidence     REAL,                      -- 0~1
    seniority         TEXT,                      -- 实习/初级/中级/高级/专家/管理

    -- 匹配评分（fit 阶段，主线）
    fit_score         INTEGER,                   -- 0~100
    fit_tier          TEXT,                      -- S/A/B/C
    fit_track         TEXT,                      -- ai/fallback/reject/other
    fit_role          TEXT,                      -- 岗位族标签
    fit_reason        TEXT,                      -- 可解释的加分拆解
    fit_flags         TEXT,                      -- JSON 数组：风险 / 待确认项

    -- 生命周期
    first_seen_at     TEXT NOT NULL,             -- 首次入库（增量基准）
    last_seen_at      TEXT NOT NULL,             -- 最近一次仍可见
    seen_count        INTEGER DEFAULT 1,
    is_active         INTEGER DEFAULT 1,         -- 0=连续 N 天未见，判定下架

    -- 溯源
    source_query      TEXT,
    source_city       TEXT,
    raw_json          TEXT,
    synthetic         INTEGER DEFAULT 0          -- 1=无稳定 ID，去重键为合成哈希
);

CREATE INDEX IF NOT EXISTS idx_jobs_first_seen  ON jobs(first_seen_at);
CREATE INDEX IF NOT EXISTS idx_jobs_company     ON jobs(company);
CREATE INDEX IF NOT EXISTS idx_jobs_subdomain   ON jobs(ai_subdomain);
CREATE INDEX IF NOT EXISTS idx_jobs_fit         ON jobs(fit_tier, fit_score);
CREATE INDEX IF NOT EXISTS idx_jobs_city        ON jobs(city);
CREATE INDEX IF NOT EXISTS idx_jobs_active      ON jobs(is_active, last_seen_at);

-- ─────────────────────────────────────────────────────────────
-- 2. 单次采集任务明细
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS task_log (
    run_id        TEXT NOT NULL,
    query         TEXT NOT NULL,
    city          TEXT NOT NULL,
    page          INTEGER NOT NULL,
    status        TEXT,                       -- ok/failed/skipped/circuit_broken
    attempts      INTEGER DEFAULT 0,
    error_code    TEXT,
    error_message TEXT,
    jobs_returned INTEGER DEFAULT 0,
    jobs_new      INTEGER DEFAULT 0,
    started_at    TEXT,
    finished_at   TEXT,
    PRIMARY KEY (run_id, query, city, page)
);

CREATE INDEX IF NOT EXISTS idx_task_run ON task_log(run_id);

-- ─────────────────────────────────────────────────────────────
-- 3. 运行总账
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS collect_runs (
    run_id        TEXT PRIMARY KEY,
    trigger       TEXT,                       -- manual/offline/timer
    status        TEXT,                       -- running/ok/partial/circuit_broken/risk_cooldown
    started_at    TEXT,
    finished_at   TEXT,
    tasks_total   INTEGER DEFAULT 0,
    tasks_ok      INTEGER DEFAULT 0,
    tasks_failed  INTEGER DEFAULT 0,
    jobs_seen     INTEGER DEFAULT 0,
    jobs_new      INTEGER DEFAULT 0,
    details_fetched INTEGER DEFAULT 0,
    stop_reason   TEXT
);

-- ─────────────────────────────────────────────────────────────
-- 4. 推送幂等账本（同一天同内容不重复推）
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS push_log (
    push_date     TEXT NOT NULL,
    digest_hash   TEXT NOT NULL,
    pushed_at     TEXT,
    status        TEXT,                       -- ok/failed
    chunk_count   INTEGER DEFAULT 1,
    detail        TEXT,
    PRIMARY KEY (push_date, digest_hash)
);

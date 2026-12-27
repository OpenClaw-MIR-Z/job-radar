#!/usr/bin/env bash
# job-radar · 3 分钟演示脚本（录屏用）
#
# 用法（在仓库根目录执行）：
#   bash demo/demo.sh          # 每步暂停，按回车继续 —— 录屏用这个
#   bash demo/demo.sh --auto   # 不暂停，自动连续跑
#
# 说明：脚本会把仓库拷一份干净副本到 /tmp/job-radar-demo/ 再跑，
#       不碰仓库自己的 data/，也不联网、不接触任何真实账号。

set -u

AUTO=0
[ "${1:-}" = "--auto" ] && AUTO=1

SRC="$(cd "$(dirname "$0")/.." && pwd)"
DEMO_DIR="/tmp/job-radar-demo"

pause() {
  if [ "$AUTO" = "1" ]; then
    sleep 1
  else
    printf '\n  >>> 按回车继续（录屏时停在这里念口播）... '
    read -r _
  fi
}

# ── 0. 干净副本 ────────────────────────────────────────────────
rm -rf "${DEMO_DIR:?}"
mkdir -p "$DEMO_DIR"
cp -R "$SRC/radar" "$SRC/fixtures" "$SRC/tests" "$SRC/config.json" "$SRC/schema.sql" "$DEMO_DIR/"
cd "$DEMO_DIR" || exit 1

clear 2>/dev/null || true
printf '\033[1mjob-radar · 3 分钟演示\033[0m\n'
printf '干净副本：%s（不碰真实数据、不联网）\n' "$DEMO_DIR"
pause

# ── ① 体检 ─────────────────────────────────────────────────────
printf '\n\033[1m① 环境体检 —— 配置 / 数据源 / 金标 / 冷却状态\033[0m\n'
python3 -m radar.main check
pause

# ── ② 金标回测 ─────────────────────────────────────────────────
printf '\n\033[1m② 金标回测 —— 47 条人工判定当考卷\033[0m\n'
python3 -m radar.main backtest
pause

# ── ③ 离线跑一轮 ───────────────────────────────────────────────
printf '\n\033[1m③ 离线跑一轮 —— 22 条 → 去重入库 → 打分 → 日报\033[0m\n'
python3 -m radar.main run
pause

# ── ④ 失败路径：熔断 → 冷却闸 ───────────────────────────────────
printf '\n\033[1m④ 风控演练 —— 数据源被拦一次\033[0m\n'
python3 -m radar.main run --simulate-block | tail -n 14
printf '  → 退出码 %s（3 = 熔断，不重试）\n' "${PIPESTATUS[0]}"
pause

printf '\n\033[1m⑤ 冷却门禁 —— 再跑一次，被挡在门外\033[0m\n'
python3 -m radar.main run
printf '  → 退出码 %s（冷却期内不起浏览器、不发日报）\n' "$?"
pause

printf '\n\033[1m⑥ 查看冷却闸并清除\033[0m\n'
python3 -m radar.main cooldown
python3 -m radar.main cooldown --clear
pause

# ── ⑦ 单测 ─────────────────────────────────────────────────────
printf '\n\033[1m⑦ 单元测试 —— 评分 / 金标 / 熔断 / 冷却 / 分片\033[0m\n'
python3 -m unittest discover -s tests 2>&1 | tail -n 4
printf '\n\033[1m演示结束 · github.com/OpenClaw-MIR-Z/job-radar\033[0m\n'

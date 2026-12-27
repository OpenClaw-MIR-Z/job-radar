#!/usr/bin/env bash
# job-radar · 3 分钟演示脚本（录屏用）
#
# 用法（在任意目录都行）：
#   bash demo/demo.sh              # 自动播放：每步停 DEMO_PACE 秒（默认 7），不需要按键
#   DEMO_PACE=10 bash demo/demo.sh # 每步停 10 秒（语速慢/要加话时用）
#   bash demo/demo.sh --step       # 手动模式：每步按回车继续
#
# 说明：脚本会把仓库拷一份干净副本到 /tmp/job-radar-demo/ 再跑，
#       不碰仓库自己的 data/，也不联网、不接触任何真实账号。

set -eu

STEP=0
PACE="${DEMO_PACE:-7}"
for a in "$@"; do
  case "$a" in
    --step) STEP=1 ;;
    --auto) STEP=0 ;;
    *) ;;
  esac
done

SRC="$(cd "$(dirname "$0")/.." && pwd)"
if [ ! -d "$SRC/radar" ] || [ ! -f "$SRC/config.json" ]; then
  echo "× 找不到 job-radar 仓库：脚本位置是 $SRC" >&2
  echo "  请在仓库根目录执行：bash demo/demo.sh" >&2
  exit 1
fi
if ! command -v python3 >/dev/null 2>&1; then
  echo "× 没找到 python3，请先安装 Python 3.10+" >&2
  exit 1
fi

DEMO_DIR="$(mktemp -d "${TMPDIR:-/tmp}/job-radar-demo.XXXXXX")"
trap 'rm -rf "$DEMO_DIR"' EXIT

pause() {
  if [ "$STEP" = "1" ]; then
    printf '\n  >>> 按回车继续... '
    read -r _
  else
    sleep "$PACE"
  fi
}

# ── 0. 干净副本 ────────────────────────────────────────────────
cp -R "$SRC/radar" "$SRC/fixtures" "$SRC/tests" "$SRC/config.json" "$SRC/schema.sql" "$DEMO_DIR/"
cd "$DEMO_DIR" || exit 1

if [ -t 1 ]; then clear 2>/dev/null || true; fi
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
rc=0
python3 -m radar.main run || rc=$?
printf '  → 退出码 %s（冷却期内不起浏览器、不发日报）\n' "$rc"
pause

printf '\n\033[1m⑥ 查看冷却闸并清除\033[0m\n'
python3 -m radar.main cooldown
python3 -m radar.main cooldown --clear
pause

# ── ⑦ 单测 ─────────────────────────────────────────────────────
printf '\n\033[1m⑦ 单元测试 —— 评分 / 金标 / 熔断 / 冷却 / 分片\033[0m\n'
python3 -m unittest discover -s tests 2>&1 | tail -n 4
printf '\n\033[1m演示结束 · github.com/OpenClaw-MIR-Z/job-radar\033[0m\n'

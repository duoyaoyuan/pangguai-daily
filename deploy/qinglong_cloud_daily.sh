#!/bin/bash
# 胖乖生活每日任务 · 青龙面板运行脚本示例
# 用法：青龙「定时任务」→ 命令填 `task /ql/data/scripts/pangguai_cloud/qinglong_cloud_daily.sh`
#       定时规则填 `0 12 8 * * *`（青龙为 6 位 cron：秒 分 时 日 月 周 → 每天 08:12）
# 依赖：无第三方包（仅 Python 标准库，python3 >= 3.9 即可）
# 环境变量：在青龙「环境变量」新增名称 `PgshAccounts`，值 `token1:Xiaomi;token2:HUAWEI`
#          （cloud_daily.py 直接读 os.environ["PgshAccounts"]，青龙会自动注入到任务进程）
set -euo pipefail

WORK_DIR="${PG_WORK_DIR:-/ql/data/scripts/pangguai_cloud}"
STATE_FILE="${PG_STATE_FILE:-$WORK_DIR/cloud_state.json}"
OUT_FILE="${PG_OUT_FILE:-$WORK_DIR/cloud_result.json}"

cd "$WORK_DIR"
export TZ=Asia/Shanghai
export PYTHONUNBUFFERED=1

# 拉取最新代码（若通过 git 管理；不想自动更新可注释掉）
if [ -d .git ] && [ "${PG_AUTO_UPDATE:-0}" = "1" ]; then
  git pull --ff-only || true
fi

python3 cloud_daily.py \
  --summary-out "$OUT_FILE" \
  --state-file "$STATE_FILE" \
  --log-level INFO \
  "$@"

# cloud_daily.py 退出码：0=全部正常 1=有账号异常/登录失效 2=缺账号配置
# 青龙会按退出码标记任务成功/失败，非 0 可在青龙「通知」里推送

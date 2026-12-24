# pangguai-daily

胖乖生活（`com.qiekj.user`）每日积分任务云端自动执行：纯 HTTP（Python 标准库，无第三方依赖），GitHub Actions 每天北京时间 08:12 自动签到 + 做日常积分任务 + 支付宝小程序渠道任务，并把运行结果写回 `status/latest.json`。

## 目录

| 文件 | 说明 |
|---|---|
| `cloud_daily.py` | 云端编排器：账号解析（`PgshAccounts`）、`acw_tc` 引导、风控轮询、余额前后对账、WAF 拦截识别、JSON 汇总、退出码 0/1/2 |
| `pangguai_api.py` | 协议层：`android_app` / `alipay` 双渠道签名、`bootstrap_acw_tc`、`balance`、`is_captcha`、`PG_PROXY_URL` 出口代理 |
| `points_task_runner.py` | 执行层：签到 → 任务列表合并去重 → `task/completed` → `getTaskReward` → 回查 |
| `pangguai_login.py` | 短信验证码登录换取 token（本地手动使用，不上云） |
| `test_pangguai_live.py` | 本地回环假服务端 19 项离线测试（含代理 API 解析、CONNECT 主动认证、SOCKS5、换 IP 重试） |
| `.github/workflows/pangguai-cloud-daily.yml` | 定时（00:12 UTC = 08:12 CST）+ push + 手动触发 |
| `deploy/` | 青龙面板脚本、VPS cron 示例、`.gitignore` 模板 |
| `README_云端自动执行方案.md` | 完整方案：架构、触发/调度/对接契约、迁移步骤、风险清单、PgshAutoHelper 可复用部分 |
| `status/latest.json` | 最近一次运行结果（由 workflow 自动提交回仓库，脱敏） |

## 云端配置

1. Settings → Secrets and variables → Actions → New repository secret：
   - `PGSH_ACCOUNTS` = `token:phoneBrand`（多账号 `token1:Xiaomi;token2:HUAWEI`）
   - `PG_PROXY_URL` = 国内固定出口代理（`http://user:pass@host:port` 或 `socks5://user:pass@host:port`）**或** `PG_PROXY_API_URL` = 代理提取 API 链接（熊猫代理等，二选一，详见下节与方案文档 §10.2）
   - 可选 `PG_NOTIFY_WEBHOOK`（失败通知）
2. Actions → pangguai-cloud-daily → Run workflow（可勾 `dry_run` 只读巡检）。
3. 运行结果：`status/latest.json`、`status/state.json`、Actions artifact `pangguai-cloud-result-*`、以及 Actions 日志。

> **已实测验证**：用熊猫代理 `glip` API 提取的国内节点 + 账密，走 `PG_PROXY_API_URL` 代码路径请求胖乖接口全部成功（出口变为代理国内 IP、拿到 `acw_tc`、`user/info` 正常返回、积分/任务列表正常）。详见方案文档 §10.2。

> 触发验证说明：推送非 `status/` 目录的文件改动即可触发一次云端实跑；空提交会被 `paths-ignore` 跳过。

## 境外 IP 与 WAF（实测）

`userapi.qiekj.com` 前挂阿里云 WAF。GitHub Actions 托管 runner 的出口是美国/境外数据中心 IP，实测 `/slot/get` 不发 `acw_tc` 且 `/user/info` 直接返回 **HTTP 405 + 带 `data-spm` 的 WAF 拦截页**（`status` 标记为 `waf_blocked`）。本机国内家宽 IP 的同一份代码实跑正常（`ok=true`）。

这是地域/出口 IP 层面的风控，不是签名或 token 问题，代码层无法绕过，也不应伪造。三条合规落地路径：

| 路径 | 做法 | 适用 |
|---|---|---|
| A. 出口代理（推荐，改动最小） | 固定入口配 Secret `PG_PROXY_URL`（支持 http / socks5 账密），或动态提取配 Secret `PG_PROXY_API_URL`（兼容熊猫账密 JSON、白名单 JSON、`ip:port:user:pass` 与 `ip:port 账号 密码` TXT；API 模式失败自动换 IP 重试）；`pangguai_api._urlopen` 自动走代理 | 继续用 GitHub Actions 定时 |
| B. 青龙面板 | `deploy/qinglong_cloud_daily.sh`，国内自建节点，环境变量 `PgshAccounts` | 已有青龙 |
| C. 国内 VPS / 云函数 | `deploy/vps-crontab.example`，cron 或 systemd timer | 有国内云主机 |

排查辅助：`status/latest.json` 里的 `proxy_source`（`env`/`api`/`none`）、`proxy_masked`（密码脱敏为 `***`）与 `egress_ip`（**通过代理探测的真实出口 IP**）可直接交叉验证代理是否生效。用熊猫代理时务必选「账号密码验证」而不是白名单验证（GitHub runner IP 每次都变），并优先选固定 IP（静态长效）而非隧道随机出口。

## 边界

- 638 看视频任务需要激励广告 SDK 回调 + 服务端 SSV 校验，纯 HTTP 无法完成，云端主链路不包含。
- token 只放 GitHub Secrets / 环境变量；日志与 `status/latest.json` 中仅出现 `前6...后4` 掩码。
- 不绕过验证码；命中风控时按 65–125s 退避，仍触发则跳过该账号并标记 `captcha_blocked`。

## 本地运行

```bash
# 离线测试
python -m unittest test_pangguai_live.py

# 只读巡检
python cloud_daily.py --cookie-file pangguai_cookie.txt --dry-run --summary-out cloud_dry.json

# 实跑
python cloud_daily.py --cookie-file pangguai_cookie.txt --state-file cloud_state.json --summary-out cloud_result.json
```

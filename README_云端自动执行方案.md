# 胖乖生活每日积分任务 · 云端自动执行完整方案

> 版本：v1（2026-12-24）  
> 适用代码：`D:\项目组\胖乖生活\`（`pangguai_api.py` / `points_task_runner.py` / `pangguai_login.py` / `cloud_daily.py`）  
> 参考仓库：<https://github.com/Illustar0/PgshAutoHelper>（已 clone 到 `C:\Users\付硕\WorkBuddy\2026-12-24-13-50-37\PgshAutoHelper\` 逐行研究，只有 1 个 commit `9d71aa0`，唯一代码文件 `src/helper.py` 248 行）

---

## 0. 结论先说

1. **可以完全脱离手机。** 每日签到 + 常规积分任务 + 支付宝小程序渠道任务，全部是普通 HTTP 表单请求，签名算法我们已经还原（`android_app` + `alipay` 双渠道），新增的 **`cloud_daily.py`** 就是云端编排器，**零第三方依赖**（纯 Python 标准库），GitHub Actions / 青龙面板 / VPS cron / 云函数都能直接跑。
2. **唯一不能上云的是 638「看视频赚积分」。** 服务端要求激励广告 SDK 播完后的 **SSV 回调**确认，纯 HTTP 伪造回调属于欺骗广告平台，不做。这部分继续留在设备侧（见 §6.6 设备节点旁路），收益是 5 次 × 4 分 = 20 分/天，而云端主链路每天可稳定拿到签到 2 分 + 可接口完成的任务（实测单日最高 27 分，含视频）。
3. **PgshAutoHelper 的可复用价值在「协议知识」而不是「代码」**：alipay 渠道签名与请求头、`/slot/get` 取 `acw_tc`、`isCaptcha` 轮询思路、`user/balance` 对账、`PgshAccounts="token:phoneBrand;token:phoneBrand"` 的账号格式。它的代码本身有 5 处硬伤（见 §2.5），**不建议直接部署它**；我们的 `cloud_daily.py` 已经把这些思路全部吸收并修正。
4. **推荐主方案：GitHub Actions 定时（每天北京时间 08:12）+ 手动 `workflow_dispatch`**，备选青龙面板 / VPS cron。迁移按 §8 的 Phase 0–5 走，每阶段有验收标准与回滚动作。

---

## 1. 现状与问题

### 1.1 现有三层资产

| 文件                      | 职责                                                                                                                                                                              | 是否依赖手机    |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------- |
| `pangguai_api.py`       | 协议层：签名（android_app / alipay）、Cookie 解析、`PangguaiClient` 各接口封装、`bootstrap_acw_tc()`、`balance()`、`with_channel()`                                                                 | 否         |
| `points_task_runner.py` | 执行层：`PangguaiAdapter`（签到 → `task/list` 合并 `supportPosition=4/1` 去重 → 按 `taskType` 策略 `task/completed` → `getTaskReward` → 回查验证）+ `Runner`（令牌桶 `TokenBucket` + 重试 `RetryPolicy`） | 否         |
| `pangguai_login.py`     | 凭证层：短信登录换 token（`common/isNeedCaptcha` → `common/sms/sendCode` → `user/reg`），写 `pangguai_cookie.txt`                                                                            | 否（需要人收短信） |
| `cloud_daily.py`        | **云端编排层（本轮新增）**：账号来源解析（兼容青龙 `PgshAccounts`）、`acw_tc` 引导、风控轮询、调用上述执行层、alipay 渠道任务、前后余额对账、JSON 汇总、退出码                                                                             | 否         |
| `test_pangguai_live.py` | 本地回环假服务端 19 项离线测试（含代理 API 解析、HTTP CONNECT 主动认证、SOCKS5 隧道、自动换 IP 重试）                                                                                                             | 否         |
| 真机 adb 手工流程（看图操作）       | 638 看视频任务：`uiautomator dump` 找按钮 → `input tap` → 等倒计时 → 关广告                                                                                                                     | **是**     |

### 1.2 现有流程的手机依赖点

- 之前"看视频赚积分"是**唯一**必须用真机的点：638 任务 `getTaskReward` 返回空列表，必须 App 内广告 SDK 播完触发 `rewardBlock` → `HomeVm.getTaskReward(taskCode)`。
- 其余"依赖向手机发送指令触发"的部分（adb `input tap` 脚本、PC 端定时任务）本质是**把 PC/真机当运行载体**，不是接口限制。改造目标就是把这些载体全部换成云端定时任务。

### 1.3 改造目标

| 目标        | 衡量标准                                                       |
| --------- | ---------------------------------------------------------- |
| 去手机化      | 签到、常规任务、alipay 渠道任务 100% 纯 HTTP 完成                         |
| 零成本 / 低运维 | 免费 GitHub Actions 或已有青龙面板，无需常开 PC                          |
| 可观测       | 每次运行产出 `cloud_result.json`（积分前后对比、每账号状态、错误原因）+ 退出码         |
| 抗风控       | 单账号串行、令牌桶限速、`isCaptcha` 65–125s 退避、账号间 5–15s 抖动            |
| 可迁移       | 环境变量 / CLI / 输出 schema 与本地 `points_task_runner.py` 兼容，随时回退 |

---

## 2. PgshAutoHelper 仓库研究

### 2.1 仓库概况

| 项    | 内容                                                                   |
| ---- | -------------------------------------------------------------------- |
| 结构   | `README.md`、`pyproject.toml`、`src/helper.py`（248 行，唯一代码文件）、`uv.lock` |
| 运行方式 | `uv sync && uv run src/helper.py`，或青龙面板把 `PgshAccounts` 写入环境变量后直接跑   |
| 依赖   | `httpx>=0.28.1`、`loguru>=0.7.3`，`requires-python >=3.13`             |
| 提交历史 | 仅 1 个 commit（`docs: add README.md`），**无 LICENSE 文件、无测试**             |
| 定位   | 青龙面板脚本：多账号并发签到 + 跑白名单任务 + 小程序任务，日志输出到 stderr                         |

### 2.2 `src/helper.py` 逐段拆解

| 行号      | 内容                                                                                                                                                                                                                                                                                                                                          | 说明                                                                          |
| ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------- |
| 14–16   | `APP_VERSION="1.82.1"`、`APP_SECRET`、`ALIPAY_APP_SECRET`                                                                                                                                                                                                                                                                                     | 两个渠道的签名密钥；**版本号停留在 1.82.1，当前 App 是 1.153.0**                                |
| 17–31   | `TASKS` 白名单（6 个 UUID 码 + `"7" "5" "2"` 共 9 个）、`ALIPAY_TASKS=["9"]`                                                                                                                                                                                                                                                                          | 按 `taskCode` 硬编码白名单，任务轮换即失效                                                 |
| 34–47   | `class PgAccount`：`httpx.AsyncClient(base_url="https://userapi.qiekj.com", event_hooks={"request":[self._request_hook]})`；`create()` 先 `_get_acw_tc()`                                                                                                                                                                                      | 用 request hook 统一注入请求头，设计干净                                                 |
| 49–67   | `get_sign(url, ts, channel)`：`android_app` 为 `sha256("appSecret=..&channel=android_app&timestamp=..&token=..&version=..&<path>")`；`alipay` 为 `sha256("appSecret=<ALIPAY_APP_SECRET>&channel=alipay&timestamp=..&token=..&<path>")`（**无 version**）                                                                                           | 与我们从 APK 反编译的结果一致；alipay 密钥是我们此前没掌握的，本次直接复用该常量                              |
| 69–72   | `get_balance()` → `POST /user/balance` 取 `data`                                                                                                                                                                                                                                                                                             | 返回 `integral` / `tokenCoin` / `cumulateIntegral`                            |
| 74–77   | `_get_acw_tc()` → `POST /slot/get`，`slotKey=android_open_screen_1_35_0`，从 `Set-Cookie` 取 `acw_tc`                                                                                                                                                                                                                                           | 引导阿里 WAF 会话 Cookie，降低 405/拦截概率                                              |
| 79–97   | `_request_hook`：`User-Agent: okhttp/4.12.0`、`Accept-Encoding: gzip`、`Version`、`phoneBrand`、`Authorization: <token>`、`timestamp`、`sign`、`channel`；alipay 时 `pop` 掉 `Version`/`phoneBrand`                                                                                                                                                    | 渠道切换靠 `request.extensions["channel"]`                                       |
| 99–109  | `complete_task(task_code, channel)` → `POST /task/completed`，判 `code==0 and data==True`                                                                                                                                                                                                                                                     | **只调 completed，不调 `getTaskReward`**                                         |
| 111–115 | `is_capcha()` → `POST /integralCaptcha/isCaptcha`，`if _response is None: raise ValueError`                                                                                                                                                                                                                                                  | **判断永不成立**（httpx 返回 Response 对象，不是 None），风控检测实际失效                           |
| 117–122 | `get_task_list(channel)` → `task/list` 取 `data["items"]`                                                                                                                                                                                                                                                                                    | 只传 `token`，依赖账号默认入口                                                         |
| 124–127 | `checkin()` → `POST /signin/doUserSignIn`，`activityId="600001"` 硬编码                                                                                                                                                                                                                                                                         | 我们实测当前活动 id 是 `900001`（从 `signin/signInAcList` 动态取）                         |
| 129–135 | `get_user_name()` → `/user/info`                                                                                                                                                                                                                                                                                                            | 仅用于日志标识                                                                     |
| 138–225 | `helper(token, phone_brand)` 主流程：`create` → `get_user_name` → `get_balance` → 签到前 `isCaptcha` 重试（3 次 × 65–125s）→ `sleep(random())` → `checkin` → 安卓任务遍历白名单 → `for num in range(1, dailyTaskLimit - completedFreq)` 循环，每次先 `isCaptcha` 再 `sleep(45,55)` → `complete_task` → `sleep(35,95)` → 等 65–125s → alipay 渠道任务同构循环 → 结束查 `get_balance` | 全流程串行，但**空转等待极长**：单个任务前后最多 150s，5 次任务的账号要 10 分钟以上                           |
| 227–235 | `main()`：`try: QLAPI.getEnvs({"searchValue":"PgshAccounts"})["data"][0]["value"].split(";") except NameError: PGSH_ACCOUNTS.split(";")`；`asyncio.gather` **并发**跑所有账号                                                                                                                                                                        | 依赖青龙注入全局 `QLAPI`（没有 `import ql`）；并发无节流；`helper(*account.split(":"))` 要求严格两段 |
| 238–248 | loguru 输出到 stderr，格式里带 `{extra[username]}`                                                                                                                                                                                                                                                                                                  | 青龙日志直接可读                                                                    |

### 2.3 它的云端运行模型（青龙）

```
青龙面板环境变量 PgshAccounts = "token1:Xiaomi;token2:HUAWEI"
        │  注入任务进程 → QLAPI.getEnvs 或 os.environ
        ▼
helper.py: asyncio.gather 并发所有账号
        ▼
PgAccount.create → /slot/get(acw_tc) → /user/info → /user/balance
        ▼
/integralCaptcha/isCaptcha 轮询 → /signin/doUserSignIn(600001)
        ▼
/task/list(android_app) → 白名单 ∩ 未完成 → 循环 /task/completed（带长 sleep）
        ▼
/task/list(alipay) → 白名单 ["9"] → 循环 /task/completed
        ▼
/user/balance 对账 → 日志
```

### 2.4 可复用部分清单

| # | 可复用项                                                                                                                            | 仓库位置                            | 我们在 `cloud_daily.py` / `pangguai_api.py` 中的落地                                                                                                   | 状态                                      |
| - | ------------------------------------------------------------------------------------------------------------------------------- | ------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------- |
| 1 | **alipay 渠道签名算法与密钥**：`ALIPAY_APP_SECRET`、签名串不含 `version`、`channel=alipay`、`User-Agent: okhttp/4.12.0`、去掉 `Version`/`phoneBrand` | `helper.py:16, 61–64, 86–92`    | `pangguai_api.py`：新增 `ALIPAY_APP_SECRET`、`ALIPAY_CHANNEL`，`header_sign(..., channel)` 分支，`PangguaiClient(channel=...)`、`with_channel("alipay")` | ✅ 已复用（常量级复用，代码自行实现）                     |
| 2 | **`/slot/get` 引导 `acw_tc`**：`slotKey=android_open_screen_1_35_0`                                                                | `helper.py:74–77`               | `pangguai_api.py` 新增 `bootstrap_acw_tc()`：POST 后从 `Set-Cookie` 提取 `acw_tc=...` 合并进 `Cookie` 头；`cloud_daily.run_account()` 第一步调用                 | ✅ 已复用并显式落 header                        |
| 3 | **`isCaptcha` 风控探测 + 65–125s 退避**                                                                                               | `helper.py:149–158, 174–183`    | `cloud_daily.wait_if_captcha()`：解析响应布尔值；可配重试次数；仍被风控则该账号标记 `captcha_blocked` 跳过，而不是硬闯                                                            | ✅ 思路复用、实现修正（其 `_response is None` 永不触发） |
| 4 | **`user/balance` 前后对账**                                                                                                         | `helper.py:145–147, 223–224`    | `pangguai_api.balance()`；`cloud_daily` 记录 `balance_before` / `balance_after` / `integral_delta`，产出可核验的收益数字                                      | ✅ 已复用并增强                                |
| 5 | **多账号格式 `token:phoneBrand;token:phoneBrand` 与青龙环境变量名 `PgshAccounts`**                                                           | `README.md`、`helper.py:229–233` | `cloud_daily.parse_accounts()` 兼容 `PgshAccounts` / `PG_ACCOUNTS` / `PG_TOKEN` / `PG_COOKIE` / `--token` / `--cookie-file`，优先级明确                 | ✅ 已兼容                                   |
| 6 | **按任务条件过滤（未完成 + 频次配额）再循环提交**                                                                                                    | `helper.py:167–172`             | `alipay_tasks()` 按 `completedStatus`/`completedFreq`/`dailyTaskLimit` 判完成态；安卓侧由 `PangguaiAdapter` + `Runner` 的 `max_repeat` 负责                  | ✅ 思路复用                                  |
| 7 | **用 request hook / 统一签名层抽象请求头**                                                                                                 | `helper.py:79–97`               | `PangguaiClient._headers()` 统一生成全部请求头，调用方不碰签名细节                                                                                                 | ✅ 思路复用                                  |
| 8 | **loguru 分账号日志绑定**                                                                                                              | `helper.py:142–143`             | 我们用标准库 `logging`，日志行带 `[<账号 hash 前 10 位>]`，token 只打 `前6...后4`                                                                                   | ✅ 等价替代（不引入第三方依赖）                        |

> 说明：仓库**没有 LICENSE 文件**，因此我们**没有复制其源码**。上表"复用"指的是协议常量、接口顺序、参数名这类事实性知识；所有代码都在我们自己的 `pangguai_api.py` / `cloud_daily.py` 里重新实现。

### 2.5 发现的问题与不采用的部分

| #  | 问题                                                                                                    | 位置                           | 影响                                                | 我们的处理                                                                                             |
| -- | ----------------------------------------------------------------------------------------------------- | ---------------------------- | ------------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| 1  | **`is_capcha` 判断永远不成立**：`if _response is None` 对 httpx `Response` 恒为假                                 | `helper.py:114`              | 风控/人机验证完全检测不到，触发后仍硬跑，容易被拉黑                        | 重写为解析接口返回布尔值；触发即长退避或放弃本次                                                                          |
| 2  | **循环 off-by-one**：`range(1, dailyTaskLimit - completedFreq)` 少跑最后一次；当剩余次数为 1 时 `range(1,1)` 为空，直接 0 次 | `helper.py:172, 203`         | 每次运行永远少做 1 次，单次上限任务永远不做                           | `PangguaiAdapter` 按"待完成次数 = limit − freq"逐条执行，`max_repeat` 显式上限                                   |
| 3  | **`APP_VERSION="1.82.1"` 严重过旧**（现网 1.153.0）                                                           | `helper.py:14`               | 服务端若校验版本，可能降级/拒绝；也可能被风控标记为旧客户端                    | 使用 `pangguai_api.DEFAULT_VERSION`（与抓包/APK 一致的 1.153.0）                                            |
| 4  | **签到 `activityId` 硬编码 `600001`**                                                                      | `helper.py:126`              | 活动轮换后签到失败或签错活动（实测当前为 `900001`）                    | 从 `signin/signInAcList` 动态取当前 activityId                                                          |
| 5  | **没有 `task/getTaskReward` 领奖步骤**                                                                      | `helper.py:99–109`           | 部分任务 `task/completed` 成功但奖励不到账，需要再调领奖接口才落账        | 我们完整保留 `task/completed` → `getTaskReward` → 回查 `task/list`                                        |
| 6  | **`asyncio.gather` 并发全部账号 + 单账号每任务 sleep 45–95s**                                                     | `helper.py:184–189, 234–235` | 多账号同 IP 并发特征明显；单账号耗时 10 分钟+，云函数容易超时               | `cloud_daily.py` 单进程**串行**，账号间 5–15s 随机抖动，令牌桶 0.5 req/s，单账号全程约 20–40s                             |
| 7  | **白名单按 `taskCode` 硬编码**（9 个 UUID）                                                                     | `helper.py:17–31`            | 任务一换批就全部跳过（我们的账号实测任务码和其列表已对不上）                    | 改为按 `taskType` 策略 + 实测可用白名单（`PG_ATTEMPT_TYPES` / `ALIPAY_ATTEMPT_CODES` / `ALIPAY_ATTEMPT_TYPES`） |
| 8  | **`try: QLAPI... except NameError` 依赖青龙注入全局**，且 `helper(*account.split(":"))` 强依赖两段式                  | `helper.py:229–234`          | 脱离青龙直接 `NameError` 回退到空字符串 → 解析崩溃；token 里含 `:` 会炸 | `os.environ.get("PgshAccounts")` 不依赖任何面板；账号解析 `split(":", 1)` 容错                                  |
| 9  | **无状态、无结构化输出、无退出码管理、`exit(1)` 藏在协程里**                                                                 | 全文                           | 失败不可观测、不可告警、重复跑会重复提交                              | `cloud_daily.py` 输出 `cloud_result.json` + 退出码 0/1/2 + `--state-file` 跨次状态                         |
| 10 | 只在失败时 `exit(1)` 的分支 `if i == 4` 永远进不去（`range(1,4)`）                                                   | `helper.py:154, 179, 210`    | 人机验证"无法绕过"的告警是死代码                                 | 我们的 `wait_if_captcha` 用 `attempt > retries` 显式判断                                                  |


### 2.6 与本地实现的差异对照

| 能力        | PgshAutoHelper              | 我们的云端方案（`cloud_daily.py`）                                                      |
| --------- | --------------------------- | ------------------------------------------------------------------------------ |
| 签到        | 硬编码 activityId 600001，无结果校验 | 动态 activityId + `todaySignIn`/结果判定，实测 +2                                       |
| 安卓渠道任务来源  | `task/list` 默认入口            | 合并 `supportPosition=4`（积分弹窗）+ `supportPosition=1`（首页 15 条）按 `taskCode` 去重      |
| 任务选择      | 9 个硬编码 taskCode             | `taskType` 策略 + 白名单（605/644 等可完成项），`--all-types` 可选扩展                          |
| 领奖        | 无                           | `getTaskReward` + `task/queryAsyncReward` + 回查                                 |
| alipay 渠道 | `ALIPAY_TASKS=["9"]`        | `ALIPAY_ATTEMPT_CODES={"9"}` + `ALIPAY_ATTEMPT_TYPES={605}`（实测"养小企鹅赚积分"可完成并到账） |
| 风控        | `isCaptcha`（实际失效）           | `wait_if_captcha` 有效检测 + 可配重试 + 状态 `captcha_blocked`                           |
| 并发模型      | `asyncio.gather` 全并发        | 串行 + 账号间抖动 + 令牌桶 + 重试策略                                                        |
| 依赖        | httpx、loguru、Python ≥3.13   | **仅标准库**，Python ≥3.9 可跑                                                        |
| 输出        | 日志                          | 日志 + `cloud_result.json` + 退出码 + `cloud_state.json`                            |
| 设备侧       | 无                           | 638 视频保留设备节点旁路（§6.6），云端不伪造回调                                                   |

---

## 3. 目标架构

### 3.1 总体架构

```
┌─────────────────────────── 触发层（Trigger）───────────────────────────┐
│  GitHub Actions cron (主)  │  青龙面板定时  │  VPS cron / systemd timer  │
│  08:12 CST 每天 1 次       │  6 位 cron     │  crontab / timer           │
│  + workflow_dispatch 手动  │  + 手动触发    │  + 手动执行                │
└──────────────────────────────┬─────────────────────────────────────────┘
                               │ 环境变量 PgshAccounts / PG_TOKEN
                               ▼
┌────────────────────── 编排层 cloud_daily.py（纯标准库）──────────────────┐
│ parse_accounts → 逐账号串行（账号间 5–15s 抖动）                         │
│   run_account:                                                          │
│     ① bootstrap_acw_tc()        /slot/get 取 acw_tc                    │
│     ② user_info + balance()     身份确认 + balance_before              │
│     ③ wait_if_captcha()         /integralCaptcha/isCaptcha 轮询退避     │
│     ④ PangguaiAdapter + Runner  签到 → task/list → completed → reward  │
│     ⑤ alipay_tasks()            channel=alipay 白名单任务              │
│     ⑥ balance() → balance_after + integral_delta                       │
│   输出 cloud_result.json / cloud_state.json；退出码 0/1/2              │
└──────────────┬───────────────────────────────────┬─────────────────────┘
               │ 复用                               │ 旁路（可选）
               ▼                                   ▼
┌──────── 执行层 points_task_runner.py ────┐   ┌── 设备节点（638 视频）──┐
│ PangguaiAdapter / Runner / TokenBucket   │   │ 真机/云手机/模拟器       │
│ RetryPolicy                              │   │ adb + uiautomator        │
└──────────────┬───────────────────────────┘   │ 不参与云端主链路         │
               ▼                               └──────────────────────────┘
┌──────── 协议层 pangguai_api.py ──────────┐
│ PangguaiClient / header_sign(双渠道)     │
│ parse_credentials / bootstrap_acw_tc /   │
│ balance / is_captcha / with_channel      │
└──────────────┬───────────────────────────┘
               ▼
        https://userapi.qiekj.com/（表单 POST，响应 {"code","msg","data","t"}）
```

### 3.2 组件职责（边界）

| 组件                           | 负责                            | 不负责           |
| ---------------------------- | ----------------------------- | ------------- |
| 触发层                          | 何时跑、跑不跑（cron/手动/并发锁）          | 业务逻辑          |
| `cloud_daily.py`             | 账号解析、编排顺序、风控退避、对账、汇总、退出码、状态文件 | 具体接口签名细节      |
| `PangguaiAdapter` / `Runner` | 签到、任务筛选与执行、领奖、回查、限速、重试        | 多账号、余额对账、云端调度 |
| `PangguaiClient`             | 签名、请求头、Cookie、单接口封装           | 任务策略、重试编排     |
| `pangguai_login.py`          | 短信登录换 token（人工介入点）            | 日常执行          |
| 设备节点                         | 638 视频（广告 SDK 真实播放）           | 其他任何任务        |

### 3.3 一次运行的完整数据流

```
[触发] 08:12 CST cron → runner 启动（TZ=Asia/Shanghai）
  │
  ├─ parse_accounts(): PgshAccounts="<token>:<brand>;..." → [(token, brand)]
  │
  ├─ 账号 1：
  │   POST /slot/get            {slotKey: android_open_screen_1_35_0, token} → Set-Cookie acw_tc
  │   POST /user/info           → userName / id（日志标识）
  │   POST /user/balance        → balance_before {integral, tokenCoin, cumulateIntegral}
  │   POST /integralCaptcha/isCaptcha → 若触发：sleep 65–125s 重试，超限标记 captcha_blocked
  │   signin: signInAcList → todaySignIn → doUserSignIn(activityId) → +2
  │   task/list(supportPosition=4) ∪ task/list(supportPosition=1) 按 taskCode 去重
  │   for task in 待做(按 strategy 与 max_repeat):
  │       task/completed(taskCode[, subtaskCode])
  │       task/getTaskReward(taskCode)（视频类直接走这里，纯 HTTP 返回空）
  │       回查 task/list 校验 completedStatus
  │   alipay: with_channel("alipay") → task/list → 白名单 code/type → task/completed
  │   POST /user/balance        → balance_after → integral_delta
  │
  ├─ sleep random(5,15)s → 账号 2 ……
  │
  └─ update_state(cloud_state.json) → _emit(cloud_result.json) → exit 0/1/2
```

---

## 4. 触发机制

### 4.1 主方案：GitHub Actions 定时 + 手动（推荐，零成本）

文件：`deploy/github-actions-cloud-daily.yml` → 放到仓库 `.github/workflows/pangguai-cloud-daily.yml`。

| 触发方式 | 配置                                                                    | 说明                                                                                              |
| ---- | --------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| 定时   | `on.schedule: - cron: "12 0 * * *"`                                   | **Actions cron 是 UTC**，`00:12 UTC` = 北京时间 `08:12`；避开整点高峰；GitHub 调度可能延迟 5–20 分钟（高负载时更久），对每日任务无影响 |
| 推送   | `on.push: branches: [main], paths-ignore: ["status/**"]`              | 首次入库 / 代码更新即跑一次（等价手动 dispatch）；机器人回写 `status/` 的提交不触发，避免循环                                      |
| 手动   | `workflow_dispatch.inputs.dry_run`、`log_level`                        | 首次上线、变更后验证用；`dry_run=true` 只读巡检                                                                 |
| 外部触发 | `repository_dispatch` 或 `workflow_dispatch` REST                      | 可接自己的监控/面板，按需                                                                                   |
| 防重入  | `concurrency: group: pangguai-cloud-daily, cancel-in-progress: false` | 同一时刻只跑一个实例，手动触发和定时撞车时排队而不是取消                                                                    |
| 超时   | `timeout-minutes: 30`                                                 | 单账号约 1–2 分钟；风控退避最坏 2 次 × 125s × 每账号，30 分钟足够 5 个账号                                               |

**必需配置（仓库 Settings → Secrets and variables → Actions）：**

| 名称                  | 类型                                         | 值                                                                                    |
| ------------------- | ------------------------------------------ | ------------------------------------------------------------------------------------ |
| `PGSH_ACCOUNTS`     | Secret                                     | `token1:Xiaomi`（多账号 `token1:Xiaomi;token2:HUAWEI`，半角 `;` 分隔）                         |
| `PG_PROXY_URL`      | Secret（境外 runner 与 `PG_PROXY_API_URL` 二选一） | 国内固定出口代理 `http://user:pass@host:port` 或 `socks5://user:pass@host:port`；熊猫静态/隧道入口可直接填 |
| `PG_PROXY_API_URL`  | Secret（与 `PG_PROXY_URL` 二选一）               | 代理提取 API（如熊猫代理生成的 API 链接），每次运行自动提取一个国内 IP；兼容其账密 JSON / 白名单 JSON / TXT 返回（见 §10.2）    |
| `PG_PROXY_AUTH`     | Secret（可选）                                 | `user:pass`：仅当 API 返回不含账号密码（白名单格式）时用来补全认证                                            |
| `PG_PROXY_PROTOCOL` | Variable（可选）                               | 代理 API 提取出的代理协议：`http`（默认）/ `socks5` / `socks5h`；熊猫后台选 Socket5 时设为 `socks5`          |
| `PG_TOKEN`          | Secret（可选）                                 | 单账号兜底，不设 `PGSH_ACCOUNTS` 时读它                                                         |
| `PG_NOTIFY_WEBHOOK` | Secret（可选）                                 | 失败通知的群机器人 Webhook（企业微信/钉钉文本消息格式）                                                     |
| `PG_PHONE_BRAND`    | Variable（可选）                               | 默认 `Xiaomi`                                                                          |

**其他注意：**

- 仓库根目录需有 `cloud_daily.py`、`pangguai_api.py`、`points_task_runner.py`、`test_pangguai_live.py`、`test_pangguai_live.py` 所需的依赖（无第三方包）。
- 把 `deploy/gitignore.example` 内容并入 `.gitignore`，**不要把 `pangguai_cookie.txt` / `cloud_state.json` 提交进仓库**。
- 状态跨次持久化用 `actions/cache/restore` + `actions/cache/save`，key 为 `pangguai-state-<run_id>`，`restore-keys: pangguai-state-` 取最近一份。
- workflow 末尾会把 `cloud_result.json` / `cloud_state.json` 复制到 `status/latest.json` / `status/state.json` 并以 `github-actions[bot]` 提交回仓库（`[skip ci]`，`permissions: contents: write`），这样不依赖 Actions API 也能直接看最近一次运行结果；内容只含 masked token 与账号 hash，可安全提交。
- **境外出口 IP 会被 WAF 拦（实测）**：托管 runner 的 Azure 机房 IP 请求 `/user/info` 直接返回 HTTP 405 + `data-spm` 阿里 WAF 页，且 `/slot/get` 不下发 `acw_tc`。必须配 `PG_PROXY_URL` 把出口切到国内，或改用青龙/VPS/云函数（详见 §10.1）。workflow 的 `Preflight proxy config` 步只打印代理配置状态（固定 / API 提取 / 未配），真实出口 IP 由 `cloud_daily` 走代理探测后写入 `status/latest.json`。
- **GitHub 会在仓库 60 天无活动后自动停用 scheduled workflow**（会发邮件提醒），需保持仓库有提交或定期手动触发；也可换成青龙/VPS 规避。
- 免费额度：public 仓库不限；private 仓库每月 2000 分钟，单次运行约 1–3 分钟，远够用。
- 运行日志里的 token 已被 `mask_token` 处理为 `前6...后4`，但仍建议仓库保持 private。

### 4.2 备选：青龙面板（已有青龙的用户）

1. 把目录放到 `/ql/data/scripts/pangguai_cloud/`（`git clone` 或上传）。
2. 青龙「环境变量」新增：名称 **`PgshAccounts`**，值 `token1:Xiaomi;token2:HUAWEI`（与 PgshAutoHelper 完全同名同格式，可直接复用你现有的那份）。
3. 青龙「定时任务」新建：命令 `task /ql/data/scripts/pangguai_cloud/qinglong_cloud_daily.sh`，定时规则 `0 12 8 * * *`（青龙 6 位 cron，每天 08:12）。
4. 脚本见 `deploy/qinglong_cloud_daily.sh`；无需安装依赖（纯标准库，避免 `uv sync` 拉包）；可选 `PG_AUTO_UPDATE=1` 自动 `git pull`。
5. 青龙会自动把环境变量注入任务进程，`cloud_daily.py` 直接读 `os.environ["PgshAccounts"]`，不依赖 `QLAPI`。

### 4.3 备选：VPS / 软路由 cron 或 systemd timer

见 `deploy/vps-crontab.example`。要点：

- 先确认系统时区：`date`。UTC 系统用 `12 0 * * *`；`Asia/Shanghai` 用 `12 8 * * *`；支持 `CRON_TZ` 的直接声明。
- token 不要写进 crontab 命令行（`ps` 可见），放 `/etc/pangguai.env`（`chmod 600`）后 `set -a; . /etc/pangguai.env; set +a`。
- 日志写 `/var/log/pangguai/run.log`，配 `logrotate`。

### 4.4 备选：云函数（腾讯云 SCF / 阿里云 FC）

- 入口包装：`def main_handler(event, context): import cloud_daily; return cloud_daily.main([])`（把 `cloud_daily.py` 同目录打包上传），环境变量配 `PgshAccounts`。
- 超时设 **≥ 120s**（默认 60s 不够，风控退避会更久；建议 300s），内存 128MB 足够。
- 触发器：定时触发器 `0 12 8 * * *`（CST，云函数 cron 一般为 7 位秒级格式，按各家控制台提示填）。
- 注意：云函数公网出口 IP 是机房 IP，风控概率与 GitHub Actions 相当；且需确认函数地域出口是否被站点限流。

### 4.5 触发方式对比

| 维度    | GitHub Actions                   | 青龙面板         | VPS / 软路由      | 云函数           |
| ----- | -------------------------------- | ------------ | -------------- | ------------- |
| 成本    | 0（public 不限 / private 2000 分钟/月） | 自备机器/容器      | 自备机器           | 按调用计费，日 1 次≈0 |
| 运维    | 极低（写 yml 即可）                     | 中（需维护面板）     | 中高             | 低             |
| 调度准时性 | 可能延迟 5–20 分钟                     | 秒级           | 秒级             | 秒级            |
| 稳定性风险 | 60 天无活动停用                        | 机器在线即可       | 机器在线即可         | 厂商侧           |
| 出口 IP | Azure 机房 IP                      | 自有机房/家庭宽带有差异 | 自选（家庭宽带更"像人"）  | 云厂商机房 IP      |
| 凭证存放  | Secrets（日志自动脱敏）                  | 面板环境变量       | 文件 `chmod 600` | 函数环境变量        |
| 适合    | **默认首选**                         | 已在玩青龙        | 有常开 NAS/软路由    | 已有云账号         |

### 4.6 触发层通用约束

1. **时区**：所有部署点显式 `TZ=Asia/Shanghai`，cron 换算成 UTC 时写注释。
2. **每日一次**：`task/completed` 对已完成任务幂等（回查 `completedStatus=1` 会自动跳过），但**没有收益的重复提交会徒增风控**，所以不做高频轮询；失败时靠下一次手动触发或次日定时恢复。
3. **防重入**：Actions 用 `concurrency`；青龙靠 cron 单实例；VPS 用 `flock -n /tmp/pangguai.lock` 包一层更稳。
4. **错过时间窗**：签到/任务按自然日（CST 0 点重置）计算，08:12 运行留足余量；若某天错过，手动 dispatch 即可补跑。
5. **失败重试**：不在触发层做密集重试，避免放大风控；由 Actions 失败通知（Webhook）提醒人工处理（通常是 token 过期 → 重新短信登录）。

---

## 5. 任务调度方式

### 5.1 调度单元与单账号时间线

调度单元 = **一次 `cloud_daily.py` 进程** = 当日全部账号串行各跑一遍。单账号内部是有依赖的顺序流水线（不可并发）：

| 步骤 | 调用                                      | 间隔/保护                                                                                                             | 失败影响                                      |
| -- | --------------------------------------- | ----------------------------------------------------------------------------------------------------------------- | ----------------------------------------- |
| 0  | 账号间抖动                                   | `random.uniform(5, 15)` 秒                                                                                         | —                                         |
| 1  | `bootstrap_acw_tc()` `POST /slot/get`   | 一次                                                                                                                | 失败仅记 `acw_tc_error`，不阻断                   |
| 2  | `user_info` + `balance`                 | 一次                                                                                                                | `AuthError` → `status=auth_expired`，本账号终止 |
| 3  | `wait_if_captcha(retries=2)`            | 触发时 `65–125s` 随机等待，最多重试 2 次                                                                                       | 仍触发 → `captcha_blocked`，跳过本账号             |
| 4  | 签到 + 安卓任务（`PangguaiAdapter` + `Runner`） | 令牌桶 0.5/s、burst 2；`request_interval 0.8s`（×0.8–1.2 抖动）；`RetryPolicy(max_attempts=1, base_delay=0.5, max_delay=8)` | 单任务失败记录后继续其他任务                            |
| 5  | `alipay_tasks`                          | 每个任务后 `request_interval × U(0.8,1.2)`；每个任务前再探测一次 `isCaptcha`                                                      | 渠道异常标记错误但不阻塞主流程                           |
| 6  | `balance` 对账                            | 一次                                                                                                                | 失败只记 `balance_after_error`                |

整体耗时估算：单账号正常 20–40s；命中风控退避 2 轮再加 130–250s；双账号串行 < 6 分钟。


### 5.2 限速与退避参数（`cloud_daily.py` 默认值）

| 参数                             | 默认            | 作用                    | 调整建议                     |
| ------------------------------ | ------------- | --------------------- | ------------------------ |
| `--rate`                       | `0.5`         | 令牌桶速率（次/秒）            | 不建议 >1.0；云端保持 0.3–0.5    |
| `--burst`                      | `2.0`         | 令牌桶突发容量               | 1–3                      |
| `--min-interval`               | `0.0`         | 每任务后的额外随机停顿（秒）        | 云端可设 1–2                 |
| `--request-interval`           | `0.8`         | 接口调用基础间隔（带 ±20% 抖动）   | 0.5–1.5                  |
| `--base-delay` / `--max-delay` | `0.5` / `8.0` | 重试指数退避                | 保持默认                     |
| `--max-repeat`                 | `5`           | 单任务单次运行最多提交次数         | 保持 5；配合 `dailyTaskLimit` |
| `--captcha-retries`            | `2`           | 人机验证时重试轮数（每轮 65–125s） | 0 = 碰到即放弃；2 = 最多等 ~4 分钟  |
| `--timeout`                    | `15.0`        | 单请求超时（秒）              | 10–20                    |
| 账号间抖动                          | 硬编码 `5–15s`   | 同 IP 多账号特征打散          | —                        |

### 5.3 风控（`isCaptcha`）处理策略

1. 每个账号**执行前**探测一次 `POST /integralCaptcha/isCaptcha`；alipay 每个任务提交前再探测一次。
2. 返回"需要验证"→ `log("触发人机验证/风控，{wait}s 后重试（i/N）")` → `sleep(random.randint(65,125))` → 重新探测。
3. 超过 `--captcha-retries` 轮仍触发 → 本账号 `status="captcha_blocked"`，**不硬闯**，继续下一个账号；退出码 1。
4. 次日定时任务自动重试；连续多日 `captcha_blocked` → 降低频率/换出口 IP（家庭宽带的 VPS/软路由）/停 1–2 天。
5. 永不尝试绕过验证码（不接打码平台、不伪造设备指纹）。

### 5.4 多账号调度

- 格式：`PgshAccounts="token1:Xiaomi;token2:HUAWEI"`（`;` 分隔账号，`:` 分隔 token 与 `phoneBrand`；无 `:` 时 `phoneBrand` 取 `PG_PHONE_BRAND`/`--phone-brand`，默认 `Xiaomi`）。
- **串行**执行 + 5–15s 随机间隔，避免 PgshAutoHelper 式 `asyncio.gather` 的并发特征。
- 每个账号独立 try/except，一个失败不影响后续；`accounts_ok` / `accounts_failed` 汇总。
- 账号标识：`account = sha256(token)[:10]`，日志与汇总中不出现完整 token（仅 `token_masked` 前 6 后 4）。
- 规模大（>5 账号）时建议拆成多个定时错峰（例如 Actions matrix + 不同 cron 分钟），而不是单进程串行拉长。

### 5.5 幂等与重复执行

- `task/completed` 对已完成任务返回 false 或重复计数受服务端 `dailyTaskLimit` 约束；`PangguaiAdapter` 回查 `completedStatus`/`completedFreq` 判断是否还需执行，**当天重复触发是安全的**（只会浪费请求）。
- 签到 `doUserSignIn` 当天重复调用返回已签到，不重复加分。
- alipay 任务同理，先读 `completedStatus` 判 `done`。
- 因此"手动补跑"可作为标准恢复手段，不需要额外的分布式锁（Actions 的 `concurrency` 只是防止同时跑）。

### 5.6 状态与可观测性

- `cloud_state.json`（`--state-file`）：`last_run` + 每账号 `{last_run, status, integral_delta, integral_after}`，用于跨日观察和排障；Actions 用 cache 持久化，青龙/VPS 落本地盘。
- `cloud_result.json`（`--summary-out`）：完整报告（schema 见 §6.3）；Actions 上传为 artifact（保留 14 天）。
- 控制台 stdout：精简版汇总（每账号 `account/status/ok/integral_delta/error`），适合青龙/云函数日志直接看。
- 结构（实测 2026-12-24 dry-run）：

```json
{
  "ok": true,
  "generated_at": "2026-12-24T15:43:39+08:00",
  "mode": "dry-run",
  "accounts_total": 1,
  "accounts_ok": 1,
  "accounts_failed": 0,
  "accounts": [
    {"account": "9b8ec6869d", "status": "ok", "ok": true, "integral_delta": 0, "error": null}
  ]
}
```

---

## 6. 与现有流程的对接

### 6.1 复用关系

```
pangguai_login.py ──(人工短信登录，产出 token)──▶ pangguai_cookie.txt / Secret PGSH_ACCOUNTS
                                                          │
cloud_daily.py ──▶ pangguai_api.py ◀── 被 points_task_runner.py 也直接使用
      │                ▲
      └──▶ points_task_runner.py（PangguaiAdapter / Runner / TokenBucket / RetryPolicy）
```

**我们没有另起炉灶重写任务逻辑**：`cloud_daily.py` 只是编排壳，签到/任务/领奖/回查/限速全部复用 `points_task_runner.py` 的现成实现，因此本地 CLI 实测过的行为（任务类型策略、`supportPosition` 合并去重、`getTaskReward`、回查校验）在云端完全一致。

### 6.2 输入契约

| 来源       | 变量/参数                                                                                       | 说明                                                                                              |
| -------- | ------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| 环境变量（优先） | `PgshAccounts` / `PG_ACCOUNTS`                                                              | `token:phoneBrand;token:phoneBrand`；兼容 PgshAutoHelper 与青龙                                       |
| 环境变量     | `PG_TOKEN` / `PG_COOKIE`                                                                    | 单账号；`PG_COOKIE` 支持 `token=xxx`、`Authorization: xxx` 整段文本                                        |
| 环境变量     | `PG_PHONE_BRAND`                                                                            | 默认 `Xiaomi`                                                                                     |
| 环境变量     | `PG_APP_VERSION` / `PG_APP_BUILD`                                                           | 默认取 `pangguai_api.DEFAULT_VERSION`（1.153.0）/ `DEFAULT_BUILD`                                    |
| CLI      | `--accounts` / `--token` / `--cookie` / `--cookie-file`                                     | 优先级：CLI 参数 > `PgshAccounts`/`PG_ACCOUNTS` > `PG_TOKEN`/`PG_COOKIE` > 默认文件 `pangguai_cookie.txt` |
| CLI      | `--dry-run`                                                                                 | 只读巡检：拉 `task/list` 出 `inspect` 报告，不签到、不提交                                                       |
| CLI      | `--no-signin` / `--no-alipay` / `--all-types` / `--try-ad`                                  | 与本地执行器语义一致；**云端建议只开默认值**（不开 `--all-types`、`--try-ad`）                                           |
| CLI      | `--summary-out` / `--state-file` / `--log-level`                                            | 输出与状态路径                                                                                         |
| CLI      | `--rate/--burst/--min-interval/--request-interval/--max-repeat/--captcha-retries/--timeout` | 见 §5.2                                                                                          |

### 6.3 输出契约（`cloud_result.json`）

| 字段                                                   | 类型                                                  | 含义                                                |
| ---------------------------------------------------- | --------------------------------------------------- | ------------------------------------------------- |
| `ok`                                                 | bool                                                | 所有账号 `ok=true` 才为 true                            |
| `generated_at`                                       | str(ISO8601 +08:00)                                 | 生成时间                                              |
| `mode`                                               | `"run"` | `"dry-run"`                               | 运行模式                                              |
| `accounts_total` / `accounts_ok` / `accounts_failed` | int                                                 | 汇总计数                                              |
| `accounts[].account`                                 | str                                                 | `sha256(token)[:10]`，日志与报告统一用它标识账号                |
| `accounts[].token_masked`                            | str                                                 | `前6...后4`                                         |
| `accounts[].phone_brand`                             | str                                                 | 请求头 `phoneBrand`                                  |
| `accounts[].status`                                  | `ok` | `auth_expired` | `captcha_blocked` | `error` | 账号级状态                                             |
| `accounts[].ok`                                      | bool                                                | 是否成功                                              |
| `accounts[].started_at` / `finished_at`              | str                                                 | 起止时间                                              |
| `accounts[].acw_tc`                                  | bool                                                | 是否成功拿到 `acw_tc`（拿不到只记 `acw_tc_error`）             |
| `accounts[].user`                                    | `{userName, id}`                                    | 身份确认                                              |
| `accounts[].balance_before` / `balance_after`        | `{integral, tokenCoin, cumulateIntegral}`           | 执行前后余额                                            |
| `accounts[].integral_delta`                          | int                                                 | 积分增量（收益核验核心字段）                                    |
| `accounts[].runner`                                  | dict                                                | `Runner` 统计（任务成功/失败/跳过等）                          |
| `accounts[].inspect`                                 | dict                                                | 仅 `--dry-run`：待做任务清单                              |
| `accounts[].alipay`                                  | dict                                                | alipay 渠道执行明细（`executed/succeeded/skipped/items`） |
| `accounts[].error`                                   | str | null                                          | 失败原因（`auth_expired` 时提示需重新登录）                     |

### 6.4 退出码与告警映射

| 退出码 | 含义                                                  | 云端行为                                                                            |
| --- | --------------------------------------------------- | ------------------------------------------------------------------------------- |
| `0` | 全部账号成功                                              | Actions 绿；青龙成功                                                                  |
| `1` | 有账号失败（`error` / `auth_expired` / `captcha_blocked`） | Actions 红 → 可选 Webhook 通知；看 `cloud_result.json` 的 `accounts[].status` 与 `error` |
| `2` | 缺少账号配置（环境变量全空且无默认文件）                                | 配置错误，检查 Secret / 环境变量名（大小写必须 `PgshAccounts`）                                    |

> 与本地 `points_task_runner.py` 的退出码（0/1/2/3，3=登录态失效）不同：`cloud_daily.py` 把登录态失效归入账号级 `status="auth_expired"` 并返回 `1`，看字段即可区分，无需记住 3。

### 6.5 凭证生命周期（token）

1. **首次/过期获取：本机运行 `python pangguai_login.py --phone 15531999893` 发短信 → `python pangguai_login.py --phone 15531999893 --code <验证码>` → 写入 `pangguai_cookie.txt`（内容 `token=<token>`，权限 600）。**
2. **上云：把 token 填进 Secrets `PGSH_ACCOUNTS`（值 `token:Xiaomi`，必须带 `:品牌` 或留空走默认品牌）。注意 Secret 名称只能用字母数字下划线，所以 GitHub 侧叫 `PGSH_ACCOUNTS`，传入进程时映射为 `PgshAccounts`。**
3. **过期判定：接口返回 `code==2`（未登录）→ `AuthE`**`rror` → 账号 `status="auth_expired"`，退出码 1。
4. **轮换**：重新短信登录拿到新 token → 更新 Secret（Settings → Secrets → Update）/青龙环境变量 → 下次运行生效；无需改代码、无需改 workflow。
5. **安全**：token 只存在于 Secret/环境变量与本地 600 权限文件；日志只出现前 6 后 4；`.gitignore` 排除 `pangguai_cookie*.txt`、`cloud_state.json`；不要贴到 issue/群聊。

### 6.6 638「看视频赚积分」：设备节点旁路（可选，不在云端主链路）

- **为什么不云端做**：`task/list` 里 638 的 `extendMap.addTaku.android.adType=4`，客户端走 Taku/GroMore 广告 SDK → 广告平台播完 → SDK 回调 `onRewardArrived` → `HomeVm.getTaskReward(taskCode)`；服务端还会做广告平台的 SSV 校验。纯 HTTP 调 `getTaskReward` 返回空列表（已实测多次）；伪造回调是欺骗广告主，不做。
- **收益**：每天 5 次 × 4 分 = **20 分**，是单日最大头。若在意这部分，保留"设备节点"作为旁路：
  - 载体三选一：① 现有 Android 真机（已实测可行，见下）；② 云端 Android 容器/模拟器（Redroid / MuMu / Waydroid，跑在 VPS/NAS 上，adb 连 `127.0.0.1:5555`）；③ 云手机（按天计费，不推荐长期）。
  - 已验证的真机路径（2026-12-24 手工执行 5/5 成功）：`adb shell am start -n com.qiekj.user/.ui.activity.SplashActivity` 启动 → 底部导航「积分」(`input tap 540 2317`) → 任务列表「看视频赚积分」→ 广告：倒计时 28–33s 后点关闭/放弃/领取 → 关闭 ending card → 返回列表 `completedFreq` +1、`dailyEarnIntegral` +4。`adb` 在 `D:\安卓环境\sdk\platform-tools\adb.exe`；Git Bash 下需 `MSYS_NO_PATHCONV=1` 防止 `/sdcard/...` 被改写。
  - 设备节点与云端主链路**互不阻塞**：云端不等待设备；设备失败不影响签到/任务收益。
  - 若设备节点要自动化：用 `uiautomator dump` 按文本匹配（"看视频"、"跳过"、"关闭"、"放弃奖励"、"领取"）+ bounds 点击，封装为独立脚本跑在连设备的机器上；广告样式（GDT 小游戏需跳微信再返回）会变，脚本需按 dump 结果做兜底分支，**不要**在云端 runner 里跑模拟器/广告请求（Actions 无 KVM、广告 SDK 也无法在无头环境播放）。

---

## 7. 部署步骤

### 7.0 文件清单

| 路径                                                  | 用途                                             |
| --------------------------------------------------- | ---------------------------------------------- |
| `D:\项目组\胖乖生活\cloud_daily.py`                        | 云端编排器（核心）                                      |
| `D:\项目组\胖乖生活\pangguai_api.py`                       | 协议层（已含 alipay 渠道、`bootstrap_acw_tc`、`balance`） |
| `D:\项目组\胖乖生活\points_task_runner.py`                 | 执行层（被编排器复用）                                    |
| `D:\项目组\胖乖生活\test_pangguai_live.py`                 | 离线自测（Actions 门禁）                               |
| `D:\项目组\胖乖生活\pangguai_login.py`                     | 重新获取 token 用（不上云）                              |
| `D:\项目组\胖乖生活\deploy\github-actions-cloud-daily.yml` | GitHub Actions workflow                        |
| `D:\项目组\胖乖生活\deploy\qinglong_cloud_daily.sh`        | 青龙面板运行脚本                                       |
| `D:\项目组\胖乖生活\deploy\vps-crontab.example`            | VPS cron / systemd timer 示例                    |
| `D:\项目组\胖乖生活\deploy\gitignore.example`              | `.gitignore` 模板                                |
| `D:\项目组\胖乖生活\README_云端自动执行方案.md`                    | 本文档                                            |

### 7.1 GitHub Actions 部署（主推）

```bash
# 1) 在 D:\项目组\胖乖生活\ 初始化/使用一个私有仓库（不要提交 apk 与凭证）
cd /d D:\项目组\胖乖生活
git init
copy deploy\gitignore.example .gitignore
# 2) 放 workflow
mkdir .github\workflows
copy deploy\github-actions-cloud-daily.yml .github\workflows\pangguai-cloud-daily.yml
# 3) 提交只包含必要文件（cloud_daily.py / pangguai_api.py / points_task_runner.py /
#    test_pangguai_live.py / pangguai_login.py / deploy / README*.md / .gitignore）
git add .gitignore .github cloud_daily.py pangguai_api.py points_task_runner.py test_pangguai_live.py pangguai_login.py deploy README*.md pangguai_cookie.example.txt
git commit -m "feat: pangguai cloud daily runner"
git branch -M main
git remote add origin git@github.com:<you>/<repo>.git
git push -u origin main
```

然后在 GitHub 仓库页面：

1. **Settings → Secrets and variables → Actions → New repository secret**：`PGSH_ACCOUNTS` = `token1:Xiaomi`（多账号用 `;` 分隔）；**再加 `PG_PROXY_URL`** = 国内出口 HTTP 代理（境外 runner 不配必失败，见 §10.1）。
2. （可选）`PG_NOTIFY_WEBHOOK`；**Variables** 加 `PG_PHONE_BRAND`。
3. **Actions → pangguai-cloud-daily → Run workflow**，`dry_run=true` 先跑一次只读巡检；看日志与 artifact `cloud_result.json` 的 `status/balance_before/inspect`。
4. 再 `Run workflow` 一次 `dry_run=false` 实跑，核对 `integral_delta`（当天还没做过任务时应 >0）。
5. 确认无误后保持 `schedule` 开启；每天 08:12 CST 自动运行。

### 7.2 青龙面板部署

```bash
# 面板容器内（或宿主机映射目录）
cd /ql/data/scripts
git clone <你的仓库> pangguai_cloud
chmod +x pangguai_cloud/deploy/qinglong_cloud_daily.sh
# 首次手动验证
cd pangguai_cloud && PgshAccounts="token:Xiaomi" python3 cloud_daily.py --dry-run --summary-out /tmp/pg_dry.json
```

面板操作：环境变量新增 `PgshAccounts`（值 `token:Xiaomi;...`）→ 定时任务新建命令 `task /ql/data/scripts/pangguai_cloud/deploy/qinglong_cloud_daily.sh`，规则 `0 12 8 * * *` → 运行一次看日志。

### 7.3 VPS 部署

```bash
sudo mkdir -p /opt/pangguai /var/log/pangguai
sudo cp cloud_daily.py pangguai_api.py points_task_runner.py /opt/pangguai/
sudo tee /etc/pangguai.env >/dev/null <<'EOF'
TZ=Asia/Shanghai
PgshAccounts=token1:Xiaomi;token2:HUAWEI
EOF
sudo chmod 600 /etc/pangguai.env
# crontab -e 追加（系统时区为 CST 时）：
12 8 * * * cd /opt/pangguai && set -a && . /etc/pangguai.env && set +a && flock -n /tmp/pangguai.lock /usr/bin/python3 cloud_daily.py --summary-out /var/log/pangguai/cloud_result.json --state-file /opt/pangguai/cloud_state.json >> /var/log/pangguai/run.log 2>&1
```


### 7.4 本地 Windows 计划任务迁移 / 下线

- 云端稳定运行 7 天后再删除本地任务：  
  `schtasks /Delete /TN "PangguaiDaily" /F`
- 本地保留用途：`pangguai_login.py` 重新登录、`--dry-run` 排障、`test_pangguai_live.py` 回归。
- 真机 adb 视频任务保留为独立手动/按需步骤（§6.6），不影响云端。

---

## 8. 迁移步骤（分阶段 + 验收 + 回滚）

| 阶段                        | 动作                                                                                                                                          | 验收标准                                                                                                                                     | 回滚                               |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------- |
| **Phase 0 基线**            | 记录当日 `user/balance` 的 `integral` / `tokenCoin`；备份 `D:\项目组\胖乖生活\`                                                                            | 基线数字落盘（如 2026-12-24：integral 108、tokenCoin 9644）                                                                                         | —                                |
| **Phase 1 本地回归**          | `python -m unittest test_pangguai_live.py`；`python cloud_daily.py --cookie-file pangguai_cookie.txt --dry-run --summary-out cloud_dry.json` | 19 项测试全 OK；dry-run `ok=true`、`status=ok`、`inspect` 非空、退出码 0                                                                              | 无需回滚                             |
| **Phase 2 云端 dry-run**    | 推送仓库，配 Secret，Actions `Run workflow` `dry_run=true`                                                                                         | 日志出现 `acw_tc=true`、`user.userName`；artifact `cloud_result.json` 中 `mode=dry-run`、`status=ok`、`balance_before.integral` 等于基线；**无任何写接口调用** | 关闭 workflow 文件即可                 |
| **Phase 3 云端实跑 1 天**      | `dry_run=false` 手动触发（建议在当天任务尚未做时，如早上 7 点前）                                                                                                  | `ok=true`、`status=ok`、`integral_delta>0` 或任务均已完成（`completedStatus` 回查）；`alipay.ok=true`；退出码 0                                            | 本地手动跑 `points_task_runner.py` 兜底 |
| **Phase 4 启用定时 + 告警**     | 确认 `on.schedule` 生效；设 `PG_NOTIFY_WEBHOOK`（可选）                                                                                               | 连续 2 天 08:12 自动运行成功，artifact 可下载，state cache 有递增记录                                                                                       | 改 cron 为更晚时间或临时禁用                |
| **Phase 5 下线本地 + 观察 7 天** | 删除 `schtasks` 任务；每天看一眼 `cloud_result.json`                                                                                                  | 7 天内无 `auth_expired`/连续 `captcha_blocked`；累计积分与历史一致；token 未过期（若过期按 §6.5 轮换）                                                              | 重新启用本地计划任务（脚本与文件均在）              |

**触发 Phase 失败时的排查顺序**：退出码 2（账号配置）→ 退出码 1 且 `auth_expired`（token 过期，重新短信登录）→ `captcha_blocked`（风控，降低频率/换出口/暂停一天）→ `error`（看日志与 `inspect`）→ 用本地 `--dry-run` 复现。

---

## 9. 迁移注意事项与风险清单

| #  | 风险 / 注意点                                           | 影响                                                           | 对策                                                                                                                                      |
| -- | -------------------------------------------------- | ------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------- |
| 1  | **GitHub Actions cron 是 UTC**，且可能延迟 5–20 分钟        | 想"早上 8 点整"跑不现实                                               | `12 0 * * *` 对应 08:12 CST；接受延迟；对每日重置任务无影响                                                                                               |
| 2  | **仓库 60 天无活动自动停用 schedule**                        | 定时悄无声息停掉                                                     | 保持提交活动，或每 50 天手动 dispatch 一次；或改用青龙/VPS                                                                                                  |
| 3  | Secret 名称不允许小写点号等，且 Linux 环境变量**大小写敏感**            | 写成 `PGSHACCOUNTS` 读不到                                        | GitHub Secret 用 `PGSH_ACCOUNTS`，workflow 里映射 `PgshAccounts: ${{ secrets.PGSH_ACCOUNTS }}`；青龙/VPS 必须精确写 `PgshAccounts`（或改用 `--accounts`） |
| 4  | 把 token 提交进仓库 / 打进日志                               | 凭证泄露                                                         | `.gitignore` 排除 `pangguai_cookie*.txt`；日志只打 `前6...后4`；仓库用 private；`cloud_result.json` 不含 token 明文                                       |
| 5  | **Actions runner 出口是 Azure 机房 IP（已实测被 WAF 拒）**     | `/user/info` 返回 405 WAF 页，整次运行 `waf_blocked`，不是风控「概率」而是确定性拦截 | 配置 Secret `PG_PROXY_URL` 走国内出口代理；或改青龙/VPS/云函数（§10.1）。代码层不绕过、不伪造                                                                         |
| 6  | 多账号并发                                              | 同 IP 并发特征、易关联                                                | `cloud_daily.py` 强制串行 + 5–15s 抖动；账号多时拆多个错峰任务而非并发                                                                                        |
| 7  | 风控/人机验证                                            | 硬闯会升级封控                                                      | `captcha-retries` 默认 2 轮（65–125s），仍失败就放弃本账号；绝不接码/绕验证码                                                                                   |
| 8  | **token 过期**（无自动续期）                                | 某天起所有账号 `auth_expired`                                       | 退出码 1 + 通知；人工 `pangguai_login.py` 短信登录 → 更新 Secret，约 1 分钟恢复                                                                             |
| 9  | **638 视频任务云端做不了**                                  | 每天少 20 分（最大单项）                                               | 云端只做可上云部分；视频留在设备节点旁路；**不伪造 SSV 回调**                                                                                                     |
| 10 | `alipay` 渠道任务白名单很窄                                 | 尝试了不eligible的任务会返回 false                                     | `ALIPAY_ATTEMPT_CODES={"9"}`、`ALIPAY_ATTEMPT_TYPES={605}`；不扩大尝试面；失败仅记录                                                                  |
| 11 | App 版本 / 签名算法随版本变化                                 | 某次 App 更新后全量失败                                               | 版本在 `pangguai_api.DEFAULT_VERSION` 集中维护；先用本地 `--dry-run` 验证新版本号再改云端；保留 `--legacy-sign` 兜底                                               |
| 12 | 时区                                                 | Actions runner 默认 UTC，日志时间错乱                                 | workflow 与脚本均设 `TZ=Asia/Shanghai`；`generated_at` 固定 +08:00                                                                              |
| 13 | 第三方依赖膨胀（PgshAutoHelper 需 httpx/loguru/Python≥3.13） | runner 需要 `pip install` 或 `uv sync`，青龙可能装不上                  | `cloud_daily.py` **纯标准库**，`setup-python` 后直接跑，零安装失败面                                                                                    |
| 14 | 误用 `--all-types` / `--try-ad`                      | 404/405 WAF 页、无效请求增多、风控升级                                    | 云端 workflow 默认不传；需要时手动 dispatch 临时调 `--log-level DEBUG` 观察                                                                              |
| 15 | Actions 免费额度（private 仓库 2000 分钟/月）                 | 多账号+风控退避可能单次 10 分钟+                                          | 控制账号数；`timeout-minutes: 30` 封顶；超 5 账号考虑自建                                                                                               |
| 16 | 青龙容器时区/无 git                                       | cron 时间偏 8 小时、`git pull` 失败                                  | 脚本内 `export TZ=Asia/Shanghai`；不依赖自动更新（`PG_AUTO_UPDATE` 默认关）                                                                             |
| 17 | 重复运行/手动补跑                                          | 担心重复扣费或重复提交                                                  | 接口幂等 + 回查已完成跳过（§5.5）；`concurrency` 防并发                                                                                                  |
| 18 | **合规边界**                                           | 广告/支付/邀请类任务有真实业务核验                                           | 不刷支付类（银联）、不伪造广告回调、不刷邀请；只做 App 内"点一下即领"的日常任务                                                                                             |

---

## 10. 验证记录（2026-12-24 实测）

| 项                                                       | 结果                                                                                                                                                                                                                                                                                                                                                            |
| ------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 离线单元测试 `python -m unittest test_pangguai_live.py`       | 19 项全 `OK`（约 4.8s；覆盖熊猫账密/白名单 JSON、冒号与空格两种 TXT 解析、API 提取端到端、HTTP 代理 CONNECT 主动 Basic 认证、SOCKS5 账密握手与错误密码拒绝、API 模式自动换 IP 重试策略）                                                                                                                                                                                                                                  |
| 熊猫代理 + 真实账号端到端只读实测（2026-12-24 17:0x）                    | 通过其 `glip` API 提取 IP → `resolve_proxy_from_api` → `PG_PROXY_URL` → 走代理请求：`egress_ip=182.96.195.242`（代理的国内住宅 IP，非本机/非 Azure）、`acw_tc` 获取成功、`user/info` 返回 `Baba`（id `1012099316619150228`）、`balance` 积分 `108` / `tokenCoin` `9644` / `cumulateIntegral` `52635`、`task/list(4)` 返回 2 条。**证明熊猫代理可解决 WAF 405 拦截**                                                 |
| `cloud_daily.py` dry-run                                | `ok=true, mode="dry-run", accounts_ok=1, status="ok"`，退出码 0                                                                                                                                                                                                                                                                                                   |
| `cloud_daily.py` 实跑（非 dry-run，2026-12-24 15:50）         | `mode="run", ok=true, status="ok", integral_delta=0`，退出码 0；当日任务此前已全部完成，`runner={total:9, skipped_done:9, executed:0}`；`acw_tc=true`；`balance_before == balance_after == {integral:108, tokenCoin:9644, cumulateIntegral:52635}`；alipay：605 两条均已 done 跳过，`taskCode="9"`（看广告得积分）`task/completed` 返回 false；`cloud_state.json` 记录 `status=ok, integral_after=108` |
| Git 本地仓库                                                | `git init -b main`，提交 `fa62fde`（15 文件）+ `928d531`（`.gitattributes` 强制 sh/py/yml/md 为 LF）；`pangguai_cookie.txt` / `cloud_state.json` / `cloud_result.json` / `*.apk` 均被 `.gitignore` 忽略，未入库                                                                                                                                                                    |
| alipay 渠道 `task/list`                                   | 返回 7 条任务（养小企鹅 605、猜价格 611、任务广告 611、看广告得积分 630、玩游戏 630、做任务赚积分 614 等）                                                                                                                                                                                                                                                                                           |
| alipay `task/completed` 605「养小企鹅赚积分」                    | 返回 true 并自动到账，`integral` 107 → 108                                                                                                                                                                                                                                                                                                                            |
| `bootstrap_acw_tc()`                                    | 成功拿到 `acw_tc=...` 并合并进 Cookie                                                                                                                                                                                                                                                                                                                                 |
| `balance()`                                             | `{'tokenCoin': 9644, 'integral': 108, 'integralAmount': '0.27', ...}`                                                                                                                                                                                                                                                                                         |
| `integralCaptcha/isCaptcha`                             | 返回 `False`（当前未触发风控）                                                                                                                                                                                                                                                                                                                                           |
| 签到                                                      | +2（activityId 由 `signInAcList` 动态取得；当日累计 2，连续 1 天）                                                                                                                                                                                                                                                                                                            |
| 安卓渠道任务（`--all-types` 当天）                                | `task/completed` 成功 4 项：发帖送硬币(644) +1 硬币、0.1元领大牌猫粮(605) +2、进群领200积分(605) +1、低价抢 iPhone 17PM(605) +2                                                                                                                                                                                                                                                           |
| 638 看视频（真机手工）                                           | 5/5 完成，每次 +4，`dailyEarnIntegral` 7 → 27/30                                                                                                                                                                                                                                                                                                                    |
| 不可接口完成（记录在案）                                            | 638/637 需广告 SSV；642/623/627/643 `task/completed=false`；604 部分 HTTP 405（阿里 WAF 页）；4 银联需 SDK；1 活动页不可                                                                                                                                                                                                                                                            |
| GitHub Actions 首次运行（run #1，2026-12-24 16:34 CST）        | `failed`，20s；离线自测通过，`Run cloud_daily` 步 exit 1；写回 `status/latest.json` 显示 `status=error, acw_tc=false, ok=false`，错误 `/user/info 返回非 JSON（HTTP 405）` 带 `data-spm`（阿里 WAF 页）；artifact `pangguai-cloud-result-51546624677`（846 B）已生成。详见 §10.1                                                                                                                    |
| GitHub Actions 修复后复跑（run #2，16:45 CST）                  | `failed`，21s（预期内：仍未配代理）；`status=waf_blocked, waf_blocked=true, proxy_configured=false, egress_ip=4.242.28.23`（Microsoft Azure 境外 IP），错误附带可操作修复指引；artifact `pangguai-cloud-result-51548494925`（1.14 KB）。证明诊断链路与状态回写全部生效                                                                                                                                        |
| GitHub Actions 第三次运行（run #3，16:48 CST，commit `31d87ce`） | 验证 `runs-on: ${{ vars.PG_RUNNER \|\| 'ubuntu-latest' }}` 表达式可用（工作流正常执行未报解析错）；`egress_ip=52.154.20.1`（Azure 境外段），仍 `waf_blocked`，符合「未配代理/未切自建 runner」的预期                                                                                                                                                                                                       |
| GitHub Actions 配好熊猫代理后验证（run #6，17:20 CST，run id `51554218973`，commit `1790798`） | **成功 `conclusion=success`**（job 全程约 50s，`Run cloud_daily` 24s，17:20:10→17:20:34）；19 项离线自测通过；`status/latest.json`：`ok=true, status="ok", acw_tc=true, proxy_configured=true, proxy_source="api", proxy_masked="http://xmdl72e2:***@42.58.35.183:21724"`，真实出口 `egress_ip=42.58.35.183`（熊猫国内节点）；账号 `Baba`，`balance_before=balance_after={integral:108, tokenCoin:9644, cumulateIntegral:52635}`，`integral_delta=0`（当日任务与签到已在本地完成：签到 `already_signed=true`、9 个任务全部 `skipped_done`、alipay 605 已 done）；artifact `pangguai-cloud-result-51554218973`（3009 B，`sha256:4f34f4cd…ebc117`）已下载解压核对与 `status/latest.json` 一致 |


### 10.1 首次云端运行实测：境外 IP 被 WAF 拦截与修复

**运行事实（已从 Actions 页面与仓库 API 双向核对）**

| 项 | 值 |
|---|---|
| 仓库 | `duoyaoyuan/pangguai-daily`（public），`main` |
| 触发 | `on.push` → commit `b66c341`（2026-12-24 08:34 UTC / 16:34 CST） |
| Workflow run | `#1` / `51546624677`，`Status Failure`，总时长 20s，job `daily` 12s |
| 失败步骤 | `Run cloud_daily`（step 6:44，`Process completed with exit code 1`） |
| 离线自测 | `python -m unittest test_pangguai_live.py` 通过（12s job 内完成） |
| Artifact | `pangguai-cloud-result-51546624677`，846 Bytes，digest `sha256:d2aed79e…eb3`；内含 `cloud_result.json` + `cloud_state.json` |
| 状态回写 | `status/latest.json`（710 B）与 `status/state.json`（223 B）由 `github-actions[bot]` 提交（commit `94819c7`），内容脱敏 |
| 警告（无害） | `Node.js 20 is deprecated`：checkout/setup-python/cache/upload-artifact 被强制运行在 Node 24 |

`status/latest.json` 关键内容：

```json
{
  "ok": false, "mode": "run", "generated_at": "2026-12-24T16:34:17+08:00",
  "accounts_total": 1, "accounts_ok": 0, "accounts_failed": 1,
  "accounts": [{
    "account": "9b8ec6869d", "token_masked": "dc9373...7a21",
    "phone_brand": "Xiaomi", "status": "error", "ok": false, "acw_tc": false,
    "error": "初始化失败: PangguaiNetworkError: /user/info 返回非 JSON（HTTP 405）: '<!doctypehtml>...data-spm...<title>405</title>...'"
  }]
}
```

**根因判定**

1. 同一份代码、同一个 token、同一套签名（`cloud_daily.py` 实跑 15:50 本机成功 `ok=true`），换到 GitHub Actions 托管 runner 后 `/user/info` 直接返回 **HTTP 405 + 带 `data-spm` 的阿里云 WAF 拦截页**，不是 JSON、不是 `code==2`。
2. `acw_tc=false`：`bootstrap_acw_tc()` 先调 `/slot/get`，WAF 对该出口不下发 `Set-Cookie: acw_tc`，说明在会话建立阶段就被按来源拒绝。
3. 因此是**地域/出口 IP 层面的 WAF 策略**（境外数据中心 IP），不是签名、版本号、token 或请求头问题；也不属于 `isCaptcha` 人机验证（那会返回 JSON，能走 65–125s 退避）。
4. 结论：GitHub Actions 托管 runner 不能直连该域名；必须换出口或换载体。

**已落地的代码级修复（本轮）**

| 改动 | 文件 | 效果 |
|---|---|---|
| `configured_proxy()` / `_build_proxy_opener()` / `_urlopen` 代理分支 | `pangguai_api.py` | 支持 `PG_PROXY_URL`（或 `HTTPS_PROXY`）指定国内出口，兼容 `http://user:pass@host:port` 的 Basic 认证；本机回环地址仍绕过代理，离线测试不受影响 |
| `status="waf_blocked"` + `waf_blocked=true` + 可操作错误提示 | `cloud_daily.py` | 405 / `data-spm` / 非 JSON 初始化失败被单独标记，不再笼统报 `error` |
| `proxy_configured`、可选 `egress_ip`（`PG_DIAGNOSE_EGRESS=1`）、`probe_egress()` | `cloud_daily.py` | 汇总 JSON 直接给出「是否走代理」「出口 IP」，便于区分 WAF 拦截与 token 失效 |
| `Preflight proxy config` 步 + `PG_PROXY_URL` / `PG_PROXY_API_URL` / `PG_PROXY_AUTH` / `PG_PROXY_PROTOCOL` 注入 | `deploy/github-actions-cloud-daily.yml` | 运行前报告代理配置模式，不打印代理 URL；真实出口由 `cloud_daily` 走代理探测写入 `egress_ip` |
| `PG_PROXY_API_URL` 动态提取：`parse_proxy_from_payload` / `resolve_proxy_from_api` / `ensure_proxy` / `mask_proxy` | `cloud_daily.py` | 支持熊猫账密 JSON（含 `account`/`password`）、白名单 JSON、TXT（`ip:port` 或 `ip:port:user:pass`）；提取请求直连；汇总记录脱敏 `proxy_masked` 与 `proxy_source` |
| SOCKS5 代理支持：`socks5_connect`（RFC 1928/1929）+ 自定义 `HTTP(S)Connection/Handler` | `pangguai_api.py` | `PG_PROXY_URL` 写 `socks5://user:pass@host:port` 即可走 SOCKS5，账密认证、域名交给代理解析（ATYP=domain） |

**三条合规落地路径（按改动量排序）**

| 路径 | 需要你做的 | 验证标准 |
|---|---|---|
| A. 出口代理（推荐） | 在仓库 Settings 新增 Secret `PG_PROXY_URL`（固定入口）或 `PG_PROXY_API_URL`（API 提取），详见 §10.2 | `status/latest.json` 中 `egress_ip` 变为国内 IP（不再是 Azure 段）、`proxy_configured=true`、`status=ok`、`acw_tc=true` |
| B. 青龙面板 | 按 §7.2 部署 `deploy/qinglong_cloud_daily.sh`，环境变量 `PgshAccounts` | 面板日志出现 `status=ok`；本机国内 IP 已验证可直连，无需代理 |
| C. 国内 VPS / 云函数 | 按 §7.3 / §4.4 部署 | `cloud_result.json` 的 `ok=true` |
| D. GitHub Actions self-hosted runner（零成本、无代理） | 在国内常开机器注册 self-hosted runner（仓库 Settings → Actions → Runners → New self-hosted runner），把仓库 **Variable** `PG_RUNNER` 设为该 runner 标签（如 `self-hosted`）；workflow 的 `runs-on: ${{ vars.PG_RUNNER \|\| 'ubuntu-latest' }}` 自动切换 | `Preflight` 显示 `egress: direct` 且 `egress_ip` 为国内 IP；`status=ok`、`acw_tc=true` |

路径 A 只需一个 Secret，路径 D 只需一个 Variable + 一台常开机器，workflow 与代码均已就绪；B/C 完全不需要改动代码。无论哪条，`status/latest.json` 都是统一的结果核对入口，artifact 仍由 `actions/upload-artifact@v4` 保留 14 天。

路径 D 的注意点：触发与调度仍在 GitHub 云端（cron / dispatch / 状态回写 / artifact 全保留），只是 HTTP 请求从国内机器发出；public 仓库使用 self-hosted runner 时不要允许外部 PR 触发 workflow（本 workflow 只有 `push`/`schedule`/`workflow_dispatch`，不响应 `pull_request`，风险可控）。

**修复后复跑验证（run #2 / `51548494925`，commit `561b69d`，16:45 CST，21s）**

| 项 | 结果 |
|---|---|
| 步骤 | `Offline self-test` 通过；预检步打印 direct（未配代理）与 `egress_ip: 4.242.28.23`（走代理探测前为 runner 直连出口）；`Run cloud_daily`（step 7:49）exit 1；`Publish status back to repo` 与 artifact 上传成功 |
| `status/latest.json` | `status="waf_blocked"`、`waf_blocked=true`、`proxy_configured=false`、`egress_ip="4.242.28.23"`、`acw_tc=false`，错误尾部带 Secret `PG_PROXY_URL` / 青龙 / VPS 三条修复指引 |
| Artifact | `pangguai-cloud-result-51548494925`，1.14 KB，digest `sha256:a1c7597…cb6` |
| 结论 | `4.242.28.23` 属 Microsoft Azure 境外段，与根因判定一致；WAF 识别、出口诊断、脱敏状态回写、artifact 全链路均已验证，只差「国内出口」这一外部条件 |

**不做的事**：不伪造广告回调/SSV，不绕过验证码，不用代理池轮询规避 WAF 频率策略；代理只用于把合法请求的出口放回国内正常网络环境。


### 10.2 用「熊猫代理」实现路径 A（可直接落地）

熊猫代理（`xiongmaodaili.com`）支持 HTTP/HTTPS 与 Socket5 协议、账号密码验证，与本方案的 `PG_PROXY_URL` 直接兼容；其「生成 API」返回格式也已专门适配。按它家不同产品，接法不同：

| 熊猫产品 | 特点（据官方说明页） | 本场景适配 | 接法 |
|---|---|---|---|
| **静态 / 长效代理** | 固定 IP（最高永久可用）、真实 IP、需账号密码验证、支持 HTTP/HTTPS/SOCKS5 | **最推荐**（IP 固定，最贴近真实用户） | 方式 1：`PG_PROXY_URL` |
| **独享代理** | 包天/包月起、可选城市、API 提取，支持账密验证，JSON 返回 `account`/`password` | **推荐**（每天取 1 个固定独享 IP 即可） | 方式 2：`PG_PROXY_API_URL`（选账密 JSON） |
| **隧道代理** | 固定入口 host:port，云端自动切换出口 IP；支持 HTTP/HTTPS/SOCKS5 | 可用但非首选（同一轮请求出口 IP 会变） | 方式 1：`PG_PROXY_URL` 填隧道入口地址 |
| **高效代理** | 平均时效 **5 分钟**短效 IP；官方页注明需白名单验证（生成页也可切换账密） | 备选（时效短、白名单麻烦） | 方式 2：必须选**账号密码验证** + 返回账号密码 |

#### 方式 1：固定入口（静态长效 / 隧道）——只加一个 Secret

在仓库 `Settings → Secrets and variables → Actions` 新增 Secret **`PG_PROXY_URL`**：

- HTTP/HTTPS 协议：`http://你的账号:你的密码@IP:端口`（推荐，例：`http://xmdlabcd:xmdlabcd@113.94.123.104:28635`）
- SOCKS5 协议：`socks5://你的账号:你的密码@IP:端口`（协议头写 `socks5://`，代码自动走 SOCKS5 握手）
- 账号密码里的特殊字符（`@`、`:`、`#` 等）若导致连接异常，可用 URL 编码后再填（代码会 `unquote` 还原）

#### 方式 2：API 动态提取（独享 / 高效）——加 `PG_PROXY_API_URL`

在熊猫「个人中心 → 我的订单 → 生成 API」页面，参数这样选：

| 选项 | 建议值 | 原因 |
|---|---|---|
| 提取数量 | **1** | 每轮只用一个出口，避免账号在同一轮内跨 IP |
| 数据格式 | **JSON** | 代码优先按 JSON 解析（TXT 也兼容） |
| 选择协议 | **HTTP/HTTPS** | 默认即 HTTP 代理 + HTTPS CONNECT 隧道；若选 `Socket5`，须把仓库 **Variable** `PG_PROXY_PROTOCOL` 设为 `socks5` |
| 当前验证方式 | **账号密码验证** | **关键**：不要用白名单验证 |
| 返回账号密码 | **是** | 让 JSON 自带 `account`/`password`，代码自动拼认证 |

把生成的 API 链接存为 Secret **`PG_PROXY_API_URL`**（形如 `http://...` 的长链接），workflow 已自动注入，无需改 yml。

> **⚠ 务必检查链接里的 `count` 参数**：如果你生成的链接带 `count=200`（熊猫某些默认模板就是 200），**每次运行会一次提取并扣除 200 个 IP 额度**。把链接里的 `count=200` 改成 **`count=1`** 再保存为 Secret —— 我们每次只取一个代理。

代码已按官方文档给出的返回样例适配（`cloud_daily.parse_proxy_from_payload`）：

| 熊猫返回样例 | 代码拼出的 `PG_PROXY_URL` |
|---|---|
| `{"code":"0","msg":"ok","obj":[{"ip":"113.94.123.104","port":"28635","password":"xmdlabcd","account":"xmdlabcd"}]}` | `http://xmdlabcd:xmdlabcd@113.94.123.104:28635` |
| `{"code":"0","obj":[{"port":"28635","ip":"113.94.123.104"}]}`（白名单 JSON，未配 `PG_PROXY_AUTH`） | `http://113.94.123.104:28635` |
| 同上但另配了 Secret `PG_PROXY_AUTH=user:pass` | `http://user:pass@113.94.123.104:28635` |
| TXT `114.237.81.169:13748`（多行取第一行） | `http://114.237.81.169:13748` |
| TXT `1.2.3.4:8080:myuser:mypass` | `http://myuser:mypass@1.2.3.4:8080` |
| TXT `111.180.24.243:24864 xmdl72e2 xmdle7da`（**实测空格三段格式**：`ip:port 账号 密码`） | `http://账号:密码@111.180.24.243:24864`（账密直接来自返回行，无需再配 `PG_PROXY_AUTH`） |

运行时自动完成的流程（`ensure_proxy()`）：

1. 先看 `PG_PROXY_URL` 是否非空（固定入口优先级高）；为空再调 `PG_PROXY_API_URL` **直连**提取一个代理（提取请求本身不走代理，避免死循环），结果写入进程环境 `PG_PROXY_URL`；
2. 后续所有胖乖接口请求经 `pangguai_api._urlopen` 走该代理（HTTP 代理走 CONNECT 隧道 + `ProxyBasicAuthHandler`；`socks5://` 走 RFC 1928/1929 且目标域名交给代理解析）；
3. 因为 workflow 设了 `PG_DIAGNOSE_EGRESS=1`，脚本会**通过这个代理**查询 `egress_ip` 并写进 `status/latest.json`——**看到这个值变成熊猫分配的国内 IP（不再是 `4.242.x.x` / `52.154.x.x` 这类 Azure 段），就证明代理链路真正生效**；
4. `status/latest.json` 同时记录 `proxy_source`（`env` / `api` / `none`）与 `proxy_masked`（形如 `http://xmdlabcd:***@113.94.123.104:28635`，密码恒为 `***`）。

#### 四个必须注意的坑（熊猫代理特有）

1. **绝不要用「白名单验证」**：白名单绑定的是「调用方出口公网 IP」，而 GitHub Actions 每次分配的 runner IP 都不同（Azure 动态段），你没法在后台写死，只能每次先调白名单接口动态加 IP（多一步、占配额、还可能加白失败）。**选账号密码验证则任何出口 IP 都能直接用**。
2. **短效 IP 时效要盖住整个任务**：高效代理平均 5 分钟失效，而单账号正常 20–40 秒、一旦触发 `isCaptcha` 退避就要 65–125 秒/轮。**选静态/长效或独享代理最稳**；用高效短效 IP 若跑到一半掉线，本次会报网络错误（次日重跑即可，接口幂等），不要中途换 IP 续跑同一个账号。
3. **隧道代理的「每次请求随机出口」反而可能触发风控**：本接口绑定登录态，一分钟内十几个请求来自十几个不同城市 IP，比固定 IP 更异常。所以熊猫里优先选**静态/长效固定 IP**（独享代理次之），隧道随机出口排在后面。
4. **Secret 优先级与额度**：`PG_PROXY_URL` 优先于 `PG_PROXY_API_URL`。若两个都配了，代码不会调提取 API，避免白扣提取次数。另外 API 提取链接里含密钥参数，务必放 **Secret**（不是 Variable），不要提交进仓库。

#### 实测结果（已用真实 API 链接 + 真实账号跑通只读链路）

用你提供的 `glip` 链接（`count=1` 测试）与账密实测：

1. API 返回 HTTP 200，TXT 内容为 **`111.180.24.243:24864 xmdl72e2 xmdle7da`**（`ip:port 账号 密码` 空格分隔，与你的 `returnAccount=2` 参数对应）。代码现已原生支持这种三段空格格式，无需额外配 `PG_PROXY_AUTH`。
2. 通过该代理（`182.96.195.242:23425`）请求胖乖接口全部成功：出口 IP 变为 `182.96.195.242`、`acw_tc` 拿到、`user/info` 返回你的昵称 `Baba`、`balance` 积分 108、任务列表正常。**这证明熊猫代理完全能解决 GitHub Actions 的 WAF 405 问题。**
3. 实测中也发现两个客户端细节问题并已修复：
   - **Python `urllib` 在 HTTPS CONNECT 隧道上不会自动带 `Proxy-Authorization`**（首次不带认证直接收到 407 失败后不重试），表现为 407 `White list IP or account password not authorized`。已改为自定义 `_HttpTunnelConnection` 在第一次 CONNECT 请求里就主动发送 Basic 认证头（curl 验证账号密码本身是正确的）。
   - **`api.ipify.org` 在熊猫代理线路上不可达**（节点到胖乖接口正常返回 200，但到境外 ipify 全部超时/502）。出口 IP 诊断 `probe_egress()` 已改为优先国内可达的 `https://myip.ipip.net`，再回退 `api-ipv4.ip.sb` 与 `ifconfig.me`。
4. **节点稳定性与自动换 IP**：抽取 5 个节点测试，4 个对胖乖接口正常（最快 0.57s，慢的约 8s），1 个连接超时。短效动态节点有少量失败属正常，因此 `cloud_daily.py` 增加了自动换 IP 重试（`--proxy-retries`，默认 **2 次**）：在 **API 提取模式** 下，若首轮因网络错误/WAF 失败（`status=error/waf_blocked`），会自动重新提取一个新 IP 重试，并在 `entry.proxy_retries_used` 记录换 IP 次数。注意：登录态过期（`auth_expired`）或人机验证（`captcha_blocked`）**不会**换 IP 重试，不规避风控。
5. **关于短效 IP 的使用方式**：你这条链接是短效动态 IP（节点有效期短）。对每日任务而言，只要单次运行（正常 20–40 秒）在 IP 有效期内跑完即可，上面实测 0.5–9 秒/请求完全够用；**不建议**把某一次提取到的固定 `IP:端口` 写死成 `PG_PROXY_URL`（几分钟后就失效），应使用方式 2 的 `PG_PROXY_API_URL` 每次现取。

#### 本地先自检提取链接（1 分钟）

在 `D:\项目组\胖乖生活` 下执行（把 URL 换成你的 API 链接；只验证代理解析，不动胖乖账号）：

```bash
python -c "from cloud_daily import resolve_proxy_from_api, mask_proxy; print(mask_proxy(resolve_proxy_from_api(r'<你的熊猫API链接>')))"
```

能输出 `http://你的账号:***@某IP:端口` 且 `status/latest.json` 后续 `egress_ip` 变为该国内 IP，即代表熊猫代理链路打通。

---


## 11. 后续可做（不在本次范围）

1. 把真机 adb 视频流程封装为独立设备脚本（文本匹配 + bounds 点击 + 广告类型分支），部署在连手机的机器/云手机上；只做"看广告领积分"，不伪造回调。
2. `cloud_daily.py` 增加可选通知（企业微信/Server酱）直接推「今日 +N 分、当前积分 M」摘要，而不只推失败。
3. 多账号时按账号 key 生成 cache key，或改用外部存储持久化 `cloud_state.json`。
4. App 版本升级后自动比对签名/版本号（抓包或 APK 静态分析脚本化）。

# 胖乖生活（com.qiekj.user）Cookie 自动签到 / 每日积分任务

改造对象：`D:\项目组\胖乖生活` 对应的演示执行器 `points_task_runner.py`（原 mock / http 适配器）+ 新增私有接口客户端 `pangguai_api.py`。
现在 `points_task_runner.py` 新增 `--adapter pangguai`：用你自己的胖乖生活 Cookie / token 登录态，自动签到并完成 `task/list` 里可完成的每日积分任务（`task/completed` → `task/getTaskReward`）。

仅操作你自己账号的登录态；不处理验证码、不伪造广告回调、不做多账号。遇到服务端风控拦截只记录返回信息并继续下一个任务。

---

## 1. 文件清单

| 文件 | 作用 |
|---|---|
| `pangguai_api.py` | 胖乖生活私有接口客户端：Cookie/token 解析、请求头 `sign`（SHA-256）与旧版表单 `_sign`（SHA-1）、“未登录”判定、业务接口封装、`check` / `raw` 调试 CLI |
| `points_task_runner.py` | 改造后的执行器：`--adapter mock / http / pangguai`，保留令牌桶限流、重试、dry-run、汇总；新增 `PangguaiAdapter` |
| `test_pangguai_live.py` | 本地回环假服务端测试（验证签名公式、完整签到+任务流程、幂等、跳过策略、Cookie 失效） |
| `pangguai_cookie.example.txt` | Cookie 文件格式示例；复制为 `pangguai_cookie.txt` 填自己的 |
| `deploy/github-actions-pangguai-live.yml` | 每天定时跑一次的 GitHub Actions 模板（Cookie 放 Secrets） |

依赖：Python 3.9+，**仅标准库**，无需 `pip install`。

---

## 2. 接口与签名（来自 APK v1.153.0 静态分析）

分析对象：`胖乖生活_com.qiekj.user_v1.153.0_base.apk`（反编译目录 `D:\pangguai_work\base_out`）。

### 2.1 请求头（`HeadInterceptor`）

```
Authorization: <token>
Version: 1.153.0
channel: android_app
phoneBrand: <手机品牌，默认 Xiaomi>
deviceId: <OAID，可空>
timestamp: <毫秒时间戳>
sign: sha256("appSecret=nFU9pbG8YQoAe1kFh+E7eyrdlSLglwEJeA0wwHB1j5o="
             + "&channel=android_app&timestamp=" + ts
             + "&token=" + token
             + "&version=" + version
             + "&" + 路径)   # 例：/task/list
User-Agent: QEUser/1.153.0 (com.qiekj.user; build:405; Android 13; userChannel:android_app; version:1.153.0) OkHttp/4.12.0
Content-Type: application/x-www-form-urlencoded;charset=UTF-8
```

表单 body 还会被拦截器追加 `token=<token>`。

### 2.2 旧版 `SignInterceptor`（默认关闭，加 `--legacy-sign` 开启）

```
items = [body 里的 name=value ...（含 token）]
items += ["_timestamp=" + ts, "_appid=44efec05494c4ca3a4a7ada47722a1a8"]
_sign = sha1("&".join(sorted(items)))   # 小写 hex
body 追加 _timestamp、_sign
```

> v1.153.0 代码里 `SignInterceptor` 只有类定义、未被注册，所以默认只发 `sign` 头；如果你的抓包/旧版本服务端要求 `_sign`，加 `--legacy-sign`。

### 2.3 响应包

```json
{"code": 0, "msg": "ok", "data": ..., "t": 1798092182557}
```

- `code == 0` 成功
- `code == 2` / `msg` 含“未登录” → Cookie/token 失效（脚本退出码 3，并提示重新抓包）

### 2.4 用到的接口

| 方法 | 路径 | 参数 | 用途 |
|---|---|---|---|
| POST | `task/list` | `supportPosition=4`（默认）或 `deviceId=<OAID>`（`--list-by-oaid`） | 拉取任务列表 `data.items[]` |
| POST | `task/completed` | `taskCode`，可选 `subtaskCode` | 提交任务/子任务完成 |
| POST | `task/getTaskReward` | `taskCode` | 领奖，返回 `TaskReward[]`（`awardNumber` 为数量） |
| POST | `signin/signInAcList` | 无 | 签到活动（取 `id` 作为 `activityId`） |
| POST | `signin/todaySignIn` | 无 | 今日是否已签 `data.isSignIn` |
| POST | `signin/doUserSignIn` | `activityId` | 执行签到，返回 `signInResult/totalDays/totalIntegral/nextIntegral` |
| POST | `integralRecord/integralDailStatistics` | 无 | 当日已赚/未赚积分统计 |
| POST | `integralCaptcha/isCaptcha` | 无 | 验证码风控预检（只读，`pangguai_api.py check` 可看） |
| GET | `timedBenefit/queryTimedBenefit` | query `token` | 限时福利状态（只读） |

### 2.5 任务类型策略（`taskType`）

APK `TaskType` 枚举 + `IntegralPopupAct2.taskEvent` 分发逻辑，脚本按下面策略处理：

| taskType | 名称 | 默认动作 |
|---|---|---|
| 7 | MSG_NOTIFY | 直接 `task/completed` → `getTaskReward` |
| 8 / 3 / 6 / 10..200 | H5_URL 等网页类 | 直接 `task/completed` → `getTaskReward` |
| 632 / 633 / 635 / 640 / 641 / 642 | 社区发帖/互动/点赞/微信阅读/评论/邀请 | 尝试 `task/completed` → `getTaskReward`（服务端校验不通过会返回错误，记录后跳过） |
| 任意带 `subtaskList` 的任务 | 首页 3 秒浏览等子任务 | 逐个 `task/completed(taskCode, subtaskCode)`，全部完成后再 `getTaskReward(taskCode)` |
| 637 / 638 | REWARD_VIDEO / REWARD_VIDEO_2 | 默认跳过（需广告 SDK 回调）；`--try-ad` 时只调 `getTaskReward` 尝试直接领奖 |
| 606 / 647 / 648 / -1 | 插屏 / 百度 ADX / 闲鱼 / 上滑广告 | 跳过（需第三方广告回调）；`--all-types` 时也尝试 |
| 4 / 1 | 银联云闪付 / 积分活动页 | 跳过（需 App 内 SDK 或活动页）；`--all-types` 时也尝试 |
| 其它未知类型 | — | 跳过；`--all-types` 时尝试 |

多频任务（如 `dailyTaskLimit=3, completedFreq=1`）会自动展开剩余次数，单次运行最多执行 `--max-repeat`（默认 5）次。

---

## 3. 获取 Cookie / token

Cookie 就是登录态的载体，脚本接受任意一种：

1. **只给 token（最省事）**：抓包任意一个 `POST https://userapi.qiekj.com/...` 请求，复制请求头 `Authorization` 的完整值：
   ```bash
   python points_task_runner.py --adapter pangguai --check --token "抓到的Authorization值"
   ```
2. **Cookie 串**：`token=xxxx; uid=xxx`（Cookie 里带 `token` 键时自动提取）：
   ```bash
   python points_task_runner.py --adapter pangguai --check --cookie "token=xxxx; uid=xxx"
   ```
3. **Cookie 文件**（推荐，避免命令行历史泄露）：把内容存到脚本同目录 `pangguai_cookie.txt`（或任意路径 `--cookie-file D:\path\cookie.txt`），脚本会自动读取同目录该文件。
4. **整段请求头**：把抓包里的 `Cookie: ...` / `Authorization: ...` 行直接贴进文件也能解析。

抓包方式：手机/模拟器装抓包工具（Reqable / Charles / Fiddler / HttpCanary 等），打开胖乖生活 App → 进入“赚积分”页 → 在抓包记录里找 `userapi.qiekj.com` 的 POST 请求。**token 会过期**，脚本返回退出码 3 或提示“未登录”时重新抓一次替换即可。

环境变量同样可用：`PG_COOKIE`、`PG_COOKIE_FILE`、`PG_TOKEN`、`PG_OAID`、`PG_PHONE_BRAND`、`PG_APP_VERSION`、`PG_APP_BUILD`。

---

## 4. 使用

先做只读巡检（不产生任何写操作）：

```bash
cd /d D:\项目组\胖乖生活
python points_task_runner.py --adapter pangguai --check --cookie "token=你的token"
```

输出：任务列表（含 `taskType`、奖励、完成状态、子任务）、签到活动、今日是否已签、当日积分统计。

确认登录有效后正式执行（默认先签到再做任务，接口间隔约 0.8s、令牌桶 0.5 次/秒）：

```bash
python points_task_runner.py --adapter pangguai --cookie "token=你的token" --oaid "你的OAID(可空)" --summary-out result.json
```

只签到、不做任务：

```bash
python points_task_runner.py --adapter pangguai --skip-tasks --cookie "token=你的token"
```

只做任务、跳过签到（或跳过任务）：

```bash
python points_task_runner.py --adapter pangguai --no-signin --cookie "token=你的token"
python points_task_runner.py --adapter pangguai --skip-tasks --cookie "token=你的token"
```

只看计划不执行（只读）：

```bash
python points_task_runner.py --adapter pangguai --dry-run --cookie "token=你的token"
```

激励视频 / 未知类型尝试（可能被服务端拒绝，只是多试一次）：

```bash
python points_task_runner.py --adapter pangguai --try-ad --cookie "token=你的token"
python points_task_runner.py --adapter pangguai --all-types --cookie "token=你的token"
```

旧版签名（抓包发现 body 里有 `_timestamp`/`_sign` 时）：

```bash
python points_task_runner.py --adapter pangguai --legacy-sign --cookie "token=你的token"
```

其他参数：

- `--request-interval 1.2`：接口调用间隔基准（带 ±15% 抖动）
- `--rate 0.5 --burst 2`：令牌桶限流（默认 0.5 任务/秒，突发 2）
- `--max-attempts 2`：单任务失败重试次数（pangguai 默认 1，避免风控场景重复请求）
- `--max-repeat 5`：多频任务单次最多执行次数
- `--max-tasks 10`：本轮最多处理任务数
- `--list-by-oaid`：`task/list` 改用 `deviceId=<OAID>` 而不是 `supportPosition=4`
- `--app-version 1.153.0 --app-build 405`：与抓包 App 版本对齐（`Version` 头和签名参与）
- `--log-file run.log --summary-out result.json`：日志与 JSON 汇总落盘

### 4.1 退出码

| 退出码 | 含义 |
|---|---|
| 0 | 执行成功（巡检 ok / 任务全部成功） |
| 1 | 有任务失败或运行异常 |
| 2 | 缺少 Cookie/token 或初始化失败 |
| 3 | 登录态无效（`code=2` 未登录） |

### 4.2 输出字段（`--summary-out`）

```json
{
  "total": 6, "skipped_done": 0, "executed": 6, "succeeded": 6, "failed": 0,
  "reward_gained": 48, "ok": true,
  "adapter": {
    "signin": {"did_signin": true, "activity_id": "...", "result": {"signInResult": true, "totalDays": "4", "totalIntegral": "45", "nextIntegral": "20"}},
    "skipped": [{"taskCode": "...", "taskType": 637, "taskTypeName": "REWARD_VIDEO", "reason": "rewarded_video_needs_ad_sdk_callback"}],
    "rewards": [{"taskCode": "...", "title": "...", "rewardPoints": 10}],
    "tasks_after": [...], "tasks_total": 9, "tasks_done": 7, "tasks_pending": 2,
    "daily_stats": {"dailyEarnIntegral": 48, "dailyUnearnedIntegral": 12}
  }
}
```

> `reward_gained` 只统计本次任务 `getTaskReward` 返回值里的 `awardNumber` 之和；签到奖励看 `adapter.signin.result`，当日总账看 `adapter.daily_stats`。

---

## 5. 定时运行

### 5.1 GitHub Actions（推荐，零成本）

1. 把 `points_task_runner.py`、`pangguai_api.py` 放进仓库根目录（或子目录并在 yml 里改 `working-directory`）。
2. 仓库 Settings → Secrets and variables → Actions 新建：
   - `PG_COOKIE`：Cookie 串或 `token=...`
   - `PG_OAID`（可选）
3. 把 `deploy/github-actions-pangguai-live.yml` 放到 `.github/workflows/`。默认 `cron: "5 0 * * *"`（北京时间 08:05 左右），可改。

### 5.2 本机 Windows 计划任务

```bat
schtasks /Create /TN "PangguaiDaily" /SC DAILY /ST 08:05 /TR "python D:\项目组\胖乖生活\points_task_runner.py --adapter pangguai --cookie-file D:\项目组\胖乖生活\pangguai_cookie.txt --summary-out D:\项目组\胖乖生活\result.json --log-file D:\项目组\胖乖生活\run.log"
```

---

## 6. 限制与排障

| 现象 | 原因 / 处理 |
|---|---|
| 退出码 3，“登录态无效: 未登录” | Cookie/token 过期或复制错；重新抓包，或确认 `--token` 是 `Authorization` 头的完整值 |
| 返回“签名错误”/ 403 | 抓包确认 App 的 `Version` 头和请求字段；尝试 `--app-version 1.60.4 --app-build 126 --legacy-sign`；或贴近抓包里的 `User-Agent`/`phoneBrand`/`deviceId` |
| 某个任务 `task/completed` 返回非 0 | 服务端风控（验证码/资格/时间窗）或该任务需要 App 内真实行为；看 `msg`，该任务会被记为失败，其余继续 |
| 637/638 视频任务始终失败 | 需要激励广告 SDK 播放完成后的服务端回调，纯接口无法伪造；建议默认跳过（不加 `--try-ad`） |
| 社区/邀请/微信阅读任务失败 | 服务端会核对真实发帖/互动/阅读事件，接口只能“申报”，被拒属正常 |
| 银联/云闪付任务被跳过 | 需要银联 SDK 签约；不建议也不应绕过支付类流程 |
| 多频任务只执行了一部分 | `--max-repeat` 上限或服务端每日上限；看 `adapter.tasks_pending` |
| 本机测试/调试慢 | 默认令牌桶 0.5/s 是有意限速；确认账号安全后可加 `--rate 1 --burst 3 --request-interval 0.5` |

**建议**：每天运行 1 次、单账号；`--request-interval` 不低于 0.5s；不要把 Cookie 写进仓库/脚本；GitHub Actions 用 Secrets，本机用文件并限制权限。


---

## 手机号验证码登录（没有 App token 时）

浏览器/H5 抓到的 Cookie（`acw_tc` / `__wpkreporterwid_` / `cna` / `_c_WBKFRo` / `_nb_ioWEgULi` / `user_phone` 等）**不含 App 接口所需的 `token`**，脚本会直接返回 `登录态无效: 未登录`（退出码 3）。

App 私有接口只认请求头 `Authorization: <token>`。用同目录 `pangguai_login.py` 走 App 自身短信登录流程拿 token：

```bash
# 1) 发送登录验证码（common/isNeedCaptcha → common/sms/sendCode，template=ACCOUNT_AUTHORIZATION）
python pangguai_login.py --phone 15531999893

# 2) 收到短信后提交验证码登录（user/reg：channel=android_app, phone, verify）→ 自动写 pangguai_cookie.txt
python pangguai_login.py --phone 15531999893 --code 123456

# 3) 只读自检（user/info + task/list）
python pangguai_login.py --check --cookie-file pangguai_cookie.txt
```

登录成功后 `pangguai_cookie.txt` 里只有一行 `token=<token>`，随后正常跑：

```bash
python points_task_runner.py --adapter pangguai --check
python points_task_runner.py --adapter pangguai --summary-out result.json --log-file run.log
```


## 任务列表范围（v2，2026-12-24 实测补充）

- `task/list` 现在默认合并两个入口：`supportPosition=4`（积分弹窗）+ `supportPosition=1`（首页任务列表，15 条），按 `taskCode` 去重。
- 默认尝试类型新增 `605`（浏览/进群/抢购类，实测 `task/completed` 可直接成功）与 `644`（发帖送硬币，实测成功）；其余如 `604`（活动/外卖券）、`623` 完善个人信息、`627` 领养企鹅、`643` 刷微博、`638` 看视频仍默认跳过或需 `--all-types` 尝试。
- 实测 `638 看视频赚积分` 直接 `getTaskReward` 返回空列表（必须广告 SDK 回调）；`642 邀请好友签到`、`623/627/643` 调 `task/completed` 返回 false。
- 实测账号 2026-12-24：签到 +2；`--all-types` 额外完成 4 个任务（发帖送硬币 +1 硬币、0.1元领大牌猫粮 +2、进群领200积分 +1、低价抢iPhone 17PM +2），`dailyEarnIntegral` 7（含硬币任务不计积分），`dailyUnearnedIntegral` 26182。


## 云端自动执行（v3，2026-12-24 新增）

脱离 PC/真机的云端方案见独立文档 **`README_云端自动执行方案.md`**（含 PgshAutoHelper 仓库研究、触发机制、任务调度、对接契约、迁移步骤、风险清单）。

一句话用法：

```bash
# 本地只读巡检（不写任何数据）
python cloud_daily.py --cookie-file pangguai_cookie.txt --dry-run --summary-out cloud_dry.json

# 云端单账号（环境变量 PG_TOKEN 或 PG_COOKIE）
PG_TOKEN=<token> python cloud_daily.py --summary-out cloud_result.json --state-file cloud_state.json

# 云端多账号（与 PgshAutoHelper / 青龙同名同格式）
PgshAccounts="token1:Xiaomi;token2:HUAWEI" python cloud_daily.py --summary-out cloud_result.json
```

- 新增文件：`cloud_daily.py`（云端编排器，纯标准库）、`deploy/github-actions-cloud-daily.yml`（Actions 定时 workflow）、`deploy/qinglong_cloud_daily.sh`、`deploy/vps-crontab.example`、`deploy/gitignore.example`。
- `pangguai_api.py` 扩展：`channel=alipay` 渠道签名与请求头（`ALIPAY_APP_SECRET` / `with_channel()`）、`bootstrap_acw_tc()`（`/slot/get` 取 `acw_tc`）、`balance()`、`is_captcha()`。
- 退出码：`cloud_daily.py` 0=全部正常，1=有账号失败（看 `accounts[].status`: `auth_expired` / `captcha_blocked` / `error`），2=缺账号配置。
- 638 看视频任务仍需设备侧（广告 SDK + SSV 校验），云端主链路不包含，详见方案 §6.6。

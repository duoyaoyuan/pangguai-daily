#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cloud_daily.py —— 胖乖生活每日任务「云端自动执行」编排器（纯 HTTP，无手机依赖）

设计目标：
  - 把 PC/手机端的签到、日常积分任务搬到云端（GitHub Actions / 青龙面板 / 云函数 / VPS cron）
  - 账号来源兼容 PgshAutoHelper：环境变量 PgshAccounts="token:phoneBrand;token:phoneBrand"
  - 复用本地已还原的 pangguai_api.PangguaiClient / points_task_runner.PangguaiAdapter
  - 吸收 PgshAutoHelper 的思路：/slot/get 取 acw_tc、/integralCaptcha/isCaptcha 风控检测、
    支付宝小程序 channel=alipay 渠道任务、user/balance 前后对账
  - 输出机器可读 JSON 汇总；退出码 0=全部正常 1=有账号异常/登录失效 2=配置错误

用法：
  # 单账号（环境变量 PG_TOKEN，或 PG_COOKIE）
  PG_TOKEN=xxxx python cloud_daily.py --summary-out cloud_result.json

  # 多账号（兼容青龙 / PgshAutoHelper 格式）
  PgshAccounts="token1:Xiaomi;token2:HUAWEI" python cloud_daily.py

  # 只读巡检（不改任何数据）
  python cloud_daily.py --dry-run

不做的部分：
  - 看视频赚积分（taskType 638）：服务端要求广告平台 SSV 回调确认，纯 HTTP 无法完成；
    云端主链路不做。如需这部分收益，见 README_云端自动执行方案.md §6.6「设备节点旁路」。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import random
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import pangguai_api as pg  # noqa: E402
from points_task_runner import (  # noqa: E402
    PangguaiAdapter,
    RetryPolicy,
    Runner,
    TokenBucket,
)

logger = logging.getLogger("pangguai.cloud")

TZ_CST = timezone(timedelta(hours=8))
# 支付宝小程序渠道可尝试的任务：PgshAutoHelper 只用 "9"；实测 type=605（如「养小企鹅赚积分」）可完成并自动到账。
ALIPAY_ATTEMPT_CODES = {"9"}
ALIPAY_ATTEMPT_TYPES = {605}


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, str(level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
        force=True,
    )


def mask_token(token: str) -> str:
    if not token:
        return ""
    if len(token) <= 10:
        return "***"
    return f"{token[:6]}...{token[-4:]}"


def account_key(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:10]


def probe_egress() -> str:
    """诊断用：查询本次运行的公网出口 IP（经当前配置的代理/直连）。

    依次尝试多个回显端点：国内代理线路常屏蔽境外 ipify，因此加入国内可达的 myip.ipip.net。
    """
    for url in (
        "https://myip.ipip.net",
        "https://api-ipv4.ip.sb/ip",
        "https://ifconfig.me/ip",
    ):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "curl/8"})
            with pg._urlopen(req, 10.0) as resp:
                text = resp.read(512).decode("utf-8", errors="replace").strip()
            m = re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", text)
            if m:
                return m.group(0)
        except Exception:  # noqa: BLE001
            continue
    return "probe_failed"


_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def mask_proxy(url: str) -> str:
    """脱敏代理地址：保留协议/主机/端口与用户名，密码替换为 ***（可安全写入 status/latest.json）。"""
    if not url:
        return ""
    try:
        p = urllib.parse.urlparse(url if "://" in url else "http://" + url)
        netloc = p.hostname or ""
        if p.port:
            netloc += f":{p.port}"
        auth = f"{p.username}:***@" if p.username else ""
        return urllib.parse.urlunparse((p.scheme, auth + netloc, "", "", "", ""))
    except Exception:  # noqa: BLE001
        return "<invalid-proxy-url>"


def parse_proxy_from_payload(text: str, protocol: str = "http", auth: str = "") -> str:
    """解析代理提取 API 返回，兼容熊猫代理（xiongmaodaili）等常见格式：

    - 账密 JSON: {"code":"0","obj":[{"ip":"1.2.3.4","port":"8080","account":"u","password":"p"}]}
    - 白名单 JSON: {"code":"0","obj":[{"ip":"1.2.3.4","port":"8080"}]}（需配合外部 auth="user:pass"）
    - TXT 行: ip:port / ip:port:user:pass / http://ip:port
    返回可直接赋给 PG_PROXY_URL 的代理 URL。
    """
    raw = (text or "").strip()
    if not raw:
        raise ValueError("代理 API 返回为空")
    scheme = (protocol or "http").lower()
    items: List[Any] = []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict):
        for key in ("obj", "data", "result", "list", "rows"):
            val = data.get(key)
            if isinstance(val, list) and val:
                items = val
                break
        if not items and (data.get("ip") or data.get("host")):
            items = [data]
        if not items:
            raise ValueError(f"代理 API JSON 中未找到 IP 列表: {raw[:150]}")
    elif isinstance(data, list) and data:
        items = data
    else:
        # 非 JSON 按纯文本处理，保留整行（可能是 "ip:port account password" 三段空格分隔）
        for line in raw.splitlines():
            line = line.strip()
            if line and ":" in line and not line.lower().startswith(("code", "msg", "err")):
                items.append(line)
                break
    if not items:
        raise ValueError(f"无法解析代理 API 返回: {raw[:150]}")

    first = items[0]
    if isinstance(first, dict):
        ip = str(first.get("ip") or first.get("host") or first.get("server") or "").strip()
        port = str(first.get("port") or first.get("httpPort") or "").strip()
        if not ip or not port:
            raise ValueError(f"代理 API 返回缺少 ip/port 字段: {str(first)[:150]}")
        user = str(first.get("account") or first.get("username") or first.get("user") or "").strip()
        pwd = str(first.get("password") or first.get("pwd") or first.get("pass") or "").strip()
        if auth:
            user, _, pwd = auth.partition(":")
        if user:
            return f"{scheme}://{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(pwd, safe='')}@{ip}:{port}"
        return f"{scheme}://{ip}:{port}"

    s = str(first).strip()
    if "://" in s:
        return s
    tokens = s.split()
    if len(tokens) >= 3 and ":" in tokens[0]:
        # 熊猫 TXT「返回账号密码」实测格式：ip:port account password
        host_port = tokens[0]
        u, _, p = (auth.partition(":") if auth else (tokens[1], "", tokens[2]))
        return (
            f"{scheme}://{urllib.parse.quote(u, safe='')}:{urllib.parse.quote(p, safe='')}@{host_port}"
        )
    parts = s.split(":")
    if len(parts) >= 4:
        return f"{scheme}://{parts[2]}:{parts[3]}@{parts[0]}:{parts[1]}"
    if auth and len(parts) == 2:
        user, _, pwd = auth.partition(":")
        return f"{scheme}://{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(pwd, safe='')}@{s}"
    return f"{scheme}://{s}"


def resolve_proxy_from_api(api_url: str, protocol: str = "http", auth: str = "") -> str:
    """从代理提取 API 拉取一个可用代理（提取请求本身直连，避免循环走代理）。"""
    req = urllib.request.Request(api_url, headers={"User-Agent": "pangguai-cloud/1.0"})
    with _DIRECT_OPENER.open(req, timeout=15.0) as resp:
        text = resp.read(65536).decode("utf-8", errors="replace")
    return parse_proxy_from_payload(text, protocol=protocol, auth=auth)


def ensure_proxy(args: argparse.Namespace, summary: Dict[str, Any]) -> None:
    """按优先级确定出口代理并写入环境变量：命令行 --proxy > 环境 PG_PROXY_URL/HTTPS_PROXY > 代理提取 API。"""
    chosen = (getattr(args, "proxy", "") or "").strip() or pg.configured_proxy()
    source = "env" if chosen else "none"
    if not chosen:
        api_url = (getattr(args, "proxy_api", "") or os.environ.get("PG_PROXY_API_URL", "")).strip()
        if api_url:
            try:
                chosen = resolve_proxy_from_api(
                    api_url,
                    protocol=getattr(args, "proxy_protocol", "http"),
                    auth=os.environ.get("PG_PROXY_AUTH", ""),
                )
                source = "api"
                logger.info("已从代理提取 API 获取出口: %s", mask_proxy(chosen))
            except Exception as exc:  # noqa: BLE001
                logger.error("从代理提取 API 获取代理失败: %s: %s", type(exc).__name__, exc)
                summary["proxy_error"] = f"{type(exc).__name__}: {exc}"
                source = "api_failed"
    if chosen:
        os.environ["PG_PROXY_URL"] = chosen
    _PROXY_SOURCE_HOLDER["value"] = source
    summary["proxy_configured"] = bool(chosen)
    summary["proxy_source"] = source
    summary["proxy_masked"] = mask_proxy(chosen)


def parse_accounts(args: argparse.Namespace) -> List[Tuple[str, str]]:
    """返回 [(token, phone_brand)]。优先级：--token/--cookie > PgshAccounts > PG_TOKEN / PG_COOKIE。"""
    accounts: List[Tuple[str, str]] = []
    default_brand = args.phone_brand or "Xiaomi"

    env_accounts = (args.accounts or os.environ.get("PgshAccounts") or os.environ.get("PG_ACCOUNTS") or "").strip()
    if env_accounts:
        for chunk in env_accounts.split(";"):
            chunk = chunk.strip()
            if not chunk:
                continue
            if ":" in chunk:
                tok, brand = chunk.split(":", 1)
            else:
                tok, brand = chunk, default_brand
            creds = pg.parse_credentials(tok.strip(), "")
            token = creds.token or tok.strip()
            if token:
                accounts.append((token, brand.strip() or default_brand))
        if accounts:
            return accounts

    raw = args.cookie or args.token or os.environ.get("PG_COOKIE") or os.environ.get("PG_TOKEN") or ""
    if args.cookie_file:
        with open(args.cookie_file, "r", encoding="utf-8-sig") as fh:
            raw = (raw + "\n" + fh.read()).strip()
    if not raw:
        default_file = os.path.join(HERE, "pangguai_cookie.txt")
        if os.path.exists(default_file):
            with open(default_file, "r", encoding="utf-8-sig") as fh:
                raw = fh.read()
    creds = pg.parse_credentials(raw, args.token or os.environ.get("PG_TOKEN", ""))
    if creds.token:
        accounts.append((creds.token, default_brand))
    return accounts


def wait_if_captcha(client: pg.PangguaiClient, retries: int, log) -> bool:
    """PgshAutoHelper 的 isCaptcha 轮询思想的改进版：返回 True 表示可继续，False 表示仍处于风控中。"""
    for attempt in range(1, retries + 2):
        try:
            risky = client.is_captcha()
        except pg.AuthError:
            raise
        except Exception as exc:  # noqa: BLE001
            log(f"isCaptcha 探测异常（忽略）: {type(exc).__name__}: {exc}")
            return True
        if not risky:
            return True
        if attempt > retries:
            break
        wait = random.randint(65, 125)
        log(f"触发人机验证/风控，{wait}s 后重试（{attempt}/{retries}）")
        time.sleep(wait)
    log("仍处于人机验证/风控状态，本次账号跳过执行")
    return False


def alipay_tasks(client: pg.PangguaiClient, args: argparse.Namespace, log) -> Dict[str, Any]:
    """支付宝小程序渠道（channel=alipay）的轻量任务：只碰可验证的 605 与 PgshAutoHelper 列出的 9。"""
    out: Dict[str, Any] = {"ok": False, "channel": "alipay", "executed": 0, "succeeded": 0, "skipped": [], "items": []}
    if args.no_alipay:
        out["ok"] = True
        out["skipped"].append({"reason": "--no-alipay"})
        return out
    try:
        ca = client.with_channel("alipay")
        raw = ca._raw_call("POST", "task/list", [], retry=False)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"task/list(alipay): {type(exc).__name__}: {exc}"
        log(f"小程序任务列表获取失败: {exc}")
        out["ok"] = True  # 渠道不可用不阻塞主流程
        return out
    items = ((raw.get("data") or {}).get("items") if isinstance(raw.get("data"), dict) else None) or []
    for it in items:
        if not isinstance(it, dict):
            continue
        code = str(it.get("taskCode") or "")
        ttype = int(it.get("type") or it.get("taskType") or 0)
        title = str(it.get("title") or "")
        status = int(it.get("completedStatus") or 0)
        freq = int(it.get("completedFreq") or 0)
        limit = int(it.get("dailyTaskLimit") or 0)
        done = status == 1 or (limit > 0 and freq >= limit)
        eligible = (code in ALIPAY_ATTEMPT_CODES) or (ttype in ALIPAY_ATTEMPT_TYPES)
        if done or not eligible:
            out["skipped"].append({"taskCode": code, "title": title, "type": ttype, "reason": "done" if done else "not_whitelisted"})
            continue
        if args.dry_run:
            out["items"].append({"taskCode": code, "title": title, "type": ttype, "action": "would_complete"})
            continue
        if not wait_if_captcha(ca, args.captcha_retries, log):
            out["items"].append({"taskCode": code, "title": title, "ok": False, "reason": "captcha"})
            continue
        out["executed"] += 1
        try:
            res = ca.task_completed(code)
            ok = res is not False
            out["items"].append({"taskCode": code, "title": title, "type": ttype, "ok": ok, "result": res})
            if ok:
                out["succeeded"] += 1
                log(f"alipay 任务完成: {title} ({code})")
            else:
                log(f"alipay 任务未完成: {title} ({code}) -> {res}")
        except pg.AuthError:
            raise
        except Exception as exc:  # noqa: BLE001
            out["items"].append({"taskCode": code, "title": title, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
            log(f"alipay 任务异常: {title} ({code}): {exc}")
        time.sleep(args.request_interval * random.uniform(0.8, 1.2))
    out["ok"] = True
    return out


def run_account(token: str, phone_brand: str, args: argparse.Namespace) -> Dict[str, Any]:
    """按账号执行；当出口来自代理提取 API 时，若首轮因节点超时/WAF 失败，自动换一个新提取的 IP 重试。"""
    entry = _run_account_once(token, phone_brand, args)
    max_swaps = max(0, int(getattr(args, "proxy_retries", 2) or 0))
    api_mode = (summary_proxy_source() == "api") and bool(os.environ.get("PG_PROXY_API_URL", "").strip())
    swaps = 0
    while (
        api_mode
        and swaps < max_swaps
        and not entry.get("ok")
        and entry.get("status") in ("error", "waf_blocked")
    ):
        swaps += 1
        logger.info(
            "[账号 %s] 首次经代理失败（%s），重新提取新代理 IP 重试（第 %d/%d 次换 IP）",
            entry.get("account"), entry.get("status"), swaps, max_swaps,
        )
        time.sleep(random.uniform(2, 5))
        try:
            new_proxy = resolve_proxy_from_api(
                os.environ["PG_PROXY_API_URL"].strip(),
                protocol=getattr(args, "proxy_protocol", "http"),
                auth=os.environ.get("PG_PROXY_AUTH", ""),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("重新提取代理失败: %s: %s", type(exc).__name__, exc)
            continue
        os.environ["PG_PROXY_URL"] = new_proxy
        entry = _run_account_once(token, phone_brand, args)
    if swaps:
        entry["proxy_retries_used"] = swaps
    return entry


_PROXY_SOURCE_HOLDER = {"value": "none"}


def summary_proxy_source() -> str:
    return _PROXY_SOURCE_HOLDER.get("value", "none")


def _run_account_once(token: str, phone_brand: str, args: argparse.Namespace) -> Dict[str, Any]:
    key = account_key(token)
    log = logger.info
    started = datetime.now(TZ_CST).isoformat(timespec="seconds")
    entry: Dict[str, Any] = {
        "account": key,
        "token_masked": mask_token(token),
        "phone_brand": phone_brand,
        "started_at": started,
        "status": "error",
        "ok": False,
    }
    client = pg.PangguaiClient(
        token=token,
        phone_brand=phone_brand,
        app_version=args.app_version,
        app_build=args.app_build,
        timeout=args.timeout,
        log_fn=lambda m: logger.warning("%s", m),
    )
    # 1) WAF 会话 Cookie（复用 PgshAutoHelper 的 /slot/get 思路）
    try:
        acw = client.bootstrap_acw_tc()
        entry["acw_tc"] = bool(acw)
    except Exception as exc:  # noqa: BLE001
        entry["acw_tc_error"] = f"{type(exc).__name__}: {exc}"
    # 2) 账号身份 + 执行前余额
    try:
        info = client.user_info()
        entry["user"] = {"userName": info.get("userName"), "id": info.get("id")}
        before = client.balance()
        entry["balance_before"] = {k: before.get(k) for k in ("integral", "tokenCoin", "cumulateIntegral") if k in before}
    except pg.AuthError as exc:
        entry["status"] = "auth_expired"
        entry["error"] = f"登录态失效（需重新短信登录并更新密钥）: {exc}"
        log(f"[{key}] 登录态失效: {exc}")
        return entry
    except Exception as exc:  # noqa: BLE001
        msg = f"初始化失败: {type(exc).__name__}: {exc}"
        entry["error"] = msg
        # 阿里云 WAF 对境外/数据中心 IP 返回 405 HTML 拦截页（含 data-spm），识别后给出可操作结论
        if "405" in msg or "data-spm" in msg or "返回非 JSON" in msg:
            entry["status"] = "waf_blocked"
            entry["waf_blocked"] = True
            entry["error"] = msg + (
                " | 命中阿里云 WAF 出口 IP 拦截（典型于 GitHub Actions 境外 runner）；"
                "修复：配置 Secret PG_PROXY_URL 指向国内出口代理，或改用国内节点（青龙面板/VPS/云函数），"
                "详见 README_云端自动执行方案.md「境外 IP 与 WAF」章节"
            )
        log(f"[{key}] 初始化失败: {exc}")
        return entry

    # 3) 风控检测
    try:
        if not wait_if_captcha(client, args.captcha_retries, log):
            entry["status"] = "captcha_blocked"
            entry["error"] = "风控/人机验证未解除，跳过本次"
            return entry
    except pg.AuthError as exc:
        entry["status"] = "auth_expired"
        entry["error"] = str(exc)
        return entry

    # 4) 构建适配器 + 执行器（复用 points_task_runner 完整流程：签到 -> 合并任务 -> completed -> getTaskReward -> 回查）
    adapter = PangguaiAdapter(
        client,
        do_signin=(not args.no_signin) and (not args.dry_run),
        try_ad=args.try_ad,
        all_types=args.all_types,
        max_repeat=args.max_repeat,
        request_interval=args.request_interval,
        log_fn=lambda m: log("%s", m),
    )
    try:
        if args.dry_run:
            report = adapter.inspect()
            entry["inspect"] = report
            entry["status"] = "ok" if report.get("ok") else "error"
            entry["ok"] = bool(report.get("ok"))
        else:
            bucket = TokenBucket(rate=args.rate, capacity=args.burst)
            retry = RetryPolicy(max_attempts=1, base_delay=args.base_delay, max_delay=args.max_delay)
            runner = Runner(
                adapter=adapter,
                bucket=bucket,
                retry=retry,
                max_tasks=args.max_tasks,
                dry_run=False,
                min_interval=args.min_interval,
            )
            stats = runner.run()
            entry["runner"] = stats
            entry["status"] = "ok"
            entry["ok"] = True
            # 5) 小程序渠道任务（PG 的支付宝小程序有独立任务列表与签名）
            try:
                entry["alipay"] = alipay_tasks(client, args, log)
            except pg.AuthError as exc:
                entry["alipay"] = {"ok": False, "error": str(exc)}
    except pg.AuthError as exc:
        entry["status"] = "auth_expired"
        entry["error"] = str(exc)
        entry["ok"] = False
        log(f"[{key}] 执行中登录态失效: {exc}")
    except Exception as exc:  # noqa: BLE001
        entry["status"] = "error"
        entry["ok"] = False
        entry["error"] = f"{type(exc).__name__}: {exc}"
        log(f"[{key}] 执行异常: {exc}")

    # 6) 执行后余额对账
    try:
        after = client.balance()
        entry["balance_after"] = {k: after.get(k) for k in ("integral", "tokenCoin", "cumulateIntegral") if k in after}
        b = entry.get("balance_before") or {}
        if "integral" in after and isinstance(b.get("integral"), (int, float)):
            entry["integral_delta"] = after["integral"] - b["integral"]
    except Exception as exc:  # noqa: BLE001
        entry["balance_after_error"] = f"{type(exc).__name__}: {exc}"
    entry["finished_at"] = datetime.now(TZ_CST).isoformat(timespec="seconds")
    return entry


def update_state(state_file: str, summary: Dict[str, Any]) -> None:
    if not state_file:
        return
    data: Dict[str, Any] = {}
    if os.path.exists(state_file):
        try:
            with open(state_file, "r", encoding="utf-8") as fh:
                data = json.load(fh) or {}
        except Exception:  # noqa: BLE001
            data = {}
    data["last_run"] = summary.get("generated_at")
    data.setdefault("accounts", {})
    for acc in summary.get("accounts", []):
        data["accounts"][acc["account"]] = {
            "last_run": acc.get("finished_at") or acc.get("started_at"),
            "status": acc.get("status"),
            "integral_delta": acc.get("integral_delta"),
            "integral_after": (acc.get("balance_after") or {}).get("integral"),
        }
    try:
        with open(state_file, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    except Exception as exc:  # noqa: BLE001
        logger.warning("写 state 文件失败: %s", exc)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="胖乖生活每日任务云端编排器（纯 HTTP）")
    p.add_argument("--accounts", default="", help="多账号串 token:phoneBrand;token:phoneBrand（默认读环境变量 PgshAccounts/PG_ACCOUNTS）")
    p.add_argument("--token", default="", help="单账号 token（默认读 PG_TOKEN）")
    p.add_argument("--cookie", default="", help="单账号 Cookie/含 Authorization 文本（默认读 PG_COOKIE）")
    p.add_argument("--cookie-file", default="", help="token/cookie 文件")
    p.add_argument("--phone-brand", default=os.environ.get("PG_PHONE_BRAND", "Xiaomi"))
    p.add_argument("--app-version", default=os.environ.get("PG_APP_VERSION", pg.DEFAULT_VERSION))
    p.add_argument("--app-build", type=int, default=int(os.environ.get("PG_APP_BUILD", str(pg.DEFAULT_BUILD))))
    p.add_argument("--timeout", type=float, default=15.0)
    p.add_argument("--rate", type=float, default=0.5, help="令牌桶速率（次/秒）")
    p.add_argument("--burst", type=float, default=2.0)
    p.add_argument("--base-delay", type=float, default=0.5)
    p.add_argument("--max-delay", type=float, default=8.0)
    p.add_argument("--max-tasks", type=int, default=None)
    p.add_argument("--min-interval", type=float, default=0.0, help="每次任务后的随机间隔（秒）")
    p.add_argument("--request-interval", type=float, default=0.8, help="接口调用基础间隔（秒，带抖动）")
    p.add_argument("--max-repeat", type=int, default=5)
    p.add_argument("--captcha-retries", type=int, default=2, help="命中人机验证时的重试次数（每次等待 65-125s）")
    p.add_argument("--no-signin", action="store_true")
    p.add_argument("--no-alipay", action="store_true", help="跳过支付宝小程序渠道任务")
    p.add_argument("--all-types", action="store_true", help="对未知/广告类任务也尝试 task/completed")
    p.add_argument("--try-ad", action="store_true", help="对 637/638 视频任务尝试直接领奖（通常失败）")
    p.add_argument("--dry-run", action="store_true", help="只读巡检，不做任何写操作")
    p.add_argument("--proxy", default="", help="出口代理 URL，支持 http://user:pass@host:port 与 socks5://user:pass@host:port（默认读 PG_PROXY_URL）")
    p.add_argument("--proxy-api", default="", help="代理提取 API 地址（默认读环境变量 PG_PROXY_API_URL；兼容熊猫代理 JSON/TXT 返回）")
    p.add_argument("--proxy-retries", type=int, default=int(os.environ.get("PG_PROXY_RETRIES", "2")),
                   help="代理 API 模式下首轮失败时自动换 IP 重试的次数（默认 2，设 0 关闭）")
    p.add_argument("--proxy-protocol", default=os.environ.get("PG_PROXY_PROTOCOL", "http"),
                   choices=["http", "socks5", "socks5h"], help="代理 API 提取出的代理使用的协议（默认 http）")
    p.add_argument("--summary-out", default="", help="汇总 JSON 输出路径")
    p.add_argument("--state-file", default="", help="跨次运行状态文件（记录账号上次运行/积分变化）")
    p.add_argument("--log-level", default="INFO")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args.log_level)

    accounts = parse_accounts(args)
    summary: Dict[str, Any] = {
        "ok": False,
        "generated_at": datetime.now(TZ_CST).isoformat(timespec="seconds"),
        "mode": "dry-run" if args.dry_run else "run",
        "accounts_total": len(accounts),
        "accounts_ok": 0,
        "accounts_failed": 0,
        "accounts": [],
    }
    if not accounts:
        summary["error"] = "缺少账号：设置环境变量 PgshAccounts 或 PG_TOKEN/PG_COOKIE，或传 --token/--cookie"
        logger.error(summary["error"])
        _emit(summary, args.summary_out)
        return 2

    # 出口代理（支持 PG_PROXY_URL 固定代理 或 PG_PROXY_API_URL 动态提取，兼容熊猫代理等格式）
    ensure_proxy(args, summary)
    # 出口诊断：便于区分「境外 IP 被 WAF 拦」与「token 失效 / 接口变更」
    if os.environ.get("PG_DIAGNOSE_EGRESS", "").strip().lower() in ("1", "true", "yes"):
        summary["egress_ip"] = probe_egress()
        logger.info("本次出口 IP: %s（代理: %s）", summary["egress_ip"], summary["proxy_configured"])

    # 多账号默认串行 + 账号间随机抖动，避免同 IP 并发特征
    for idx, (token, brand) in enumerate(accounts):
        if idx > 0:
            pause = random.uniform(5, 15)
            logger.info("等待 %.1fs 后处理下一个账号（降低同 IP 并发特征）", pause)
            time.sleep(pause)
        try:
            entry = run_account(token, brand, args)
        except Exception as exc:  # noqa: BLE001
            entry = {"account": account_key(token), "status": "error", "ok": False, "error": f"{type(exc).__name__}: {exc}"}
        summary["accounts"].append(entry)
        if entry.get("ok"):
            summary["accounts_ok"] += 1
        else:
            summary["accounts_failed"] += 1

    summary["ok"] = summary["accounts_failed"] == 0
    update_state(args.state_file, summary)
    _emit(summary, args.summary_out)
    return 0 if summary["ok"] else 1


def _emit(summary: Dict[str, Any], summary_out: str) -> None:
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    if summary_out:
        try:
            parent = os.path.dirname(os.path.abspath(summary_out))
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(summary_out, "w", encoding="utf-8") as fh:
                fh.write(text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("写 summary 文件失败: %s", exc)
    # 控制台只打印精简版，完整版在 summary_out
    brief = {k: v for k, v in summary.items() if k != "accounts"}
    brief["accounts"] = [
        {
            "account": a.get("account"),
            "status": a.get("status"),
            "ok": a.get("ok"),
            "integral_delta": a.get("integral_delta"),
            "error": a.get("error"),
        }
        for a in summary.get("accounts", [])
    ]
    print(json.dumps(brief, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())

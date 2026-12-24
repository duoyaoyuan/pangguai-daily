#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pangguai_login.py — 胖乖生活 App 手机号验证码登录助手（获取 App 接口所需的 token）

背景：App 私有接口（https://userapi.qiekj.com/）用请求头 Authorization: <token> 认证；
浏览器/H5 的 Cookie（acw_tc / cna / _c_WBKFRo 等）不是 App token，无法直接调 App 接口。
本脚本按 App 自身流程完成短信登录，拿到 token 后写入 pangguai_cookie.txt，供
points_task_runner.py --adapter pangguai 使用。

用法：
  # 1) 发送短信验证码（App 登录页流程：common/isNeedCaptcha → common/sms/sendCode）
  python pangguai_login.py --phone 15531999893

  # 2) 输入收到的验证码完成登录（App 接口 user/reg：channel=android_app, phone, verify）
  python pangguai_login.py --phone 15531999893 --code 123456

  # 3) 保存后自检（会调用 user/info + task/list 只读接口）
  python pangguai_login.py --check --cookie-file pangguai_cookie.txt
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Optional, Sequence

import pangguai_api as pg

DEFAULT_TOKEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pangguai_cookie.txt")


def save_token(path: str, token: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f"token={token}\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def cmd_send_code(phone: str, timeout: float) -> int:
    """按 App 登录页流程发短信验证码：先 isNeedCaptcha，再 common/sms/sendCode。"""
    client = pg.PangguaiClient(token="", timeout=timeout)
    scene_params = [("phone", phone), ("businessType", "ACCOUNT_AUTHORIZATION"), ("authorizationClientType", "401")]
    need_captcha = None
    try:
        need_captcha = client.call("common/isNeedCaptcha", scene_params)
    except Exception as exc:  # noqa: BLE001
        need_captcha = f"probe_failed: {type(exc).__name__}: {exc}"

    attempts = [
        ("common/sms/sendCode", [("phone", phone), ("template", "ACCOUNT_AUTHORIZATION")]),
        ("common/sms/sendCode/captcha", scene_params),
    ]
    errors = []
    for path, params in attempts:
        try:
            data = client.call(path, params, mutating=True)
        except pg.ApiError as exc:
            errors.append({"path": path, "code": exc.code, "msg": exc.msg})
            continue
        except Exception as exc:  # noqa: BLE001
            errors.append({"path": path, "error": f"{type(exc).__name__}: {exc}"})
            continue
        print(json.dumps({
            "ok": True,
            "step": path,
            "phone": phone,
            "needCaptcha": need_captcha,
            "data": data,
            "next": "把收到的短信验证码用 --code 传入完成登录：python pangguai_login.py --phone %s --code <验证码>" % phone,
        }, ensure_ascii=False, indent=2))
        return 0

    print(json.dumps({
        "ok": False,
        "step": "sendCode",
        "phone": phone,
        "needCaptcha": need_captcha,
        "attempts": errors,
        "hint": "若 isNeedCaptcha=true 需先过阿里云验证码；否则请改用抓包方式提供 App token",
    }, ensure_ascii=False, indent=2))
    return 1


def cmd_login(phone: str, code: str, token_file: str, timeout: float) -> int:
    client = pg.PangguaiClient(token="", timeout=timeout)
    params = [("channel", pg.CHANNEL), ("phone", phone), ("verify", code)]
    try:
        data = client.call("user/reg", params, mutating=True)
    except pg.ApiError as exc:
        print(json.dumps({"ok": False, "step": "user/reg", "code": exc.code, "error": exc.msg}, ensure_ascii=False))
        return 1
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "step": "user/reg", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1

    bean = data if isinstance(data, dict) else {}
    token = str(bean.get("token") or "").strip()
    if not token:
        print(json.dumps({"ok": False, "step": "user/reg", "error": "登录响应中没有 token", "data": bean}, ensure_ascii=False))
        return 1

    save_token(token_file, token)
    out = {
        "ok": True,
        "step": "user/reg",
        "token_file": token_file,
        "token_preview": token[:6] + "..." + token[-4:] if len(token) > 12 else "***",
        "newRegister": bean.get("newRegister"),
        "forcedBind": bean.get("forcedBind"),
        "homeType": bean.get("homeType"),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_check(cookie_file: str, cookie_arg: str, token_arg: str, timeout: float) -> int:
    raw = cookie_arg
    if not raw and token_arg:
        raw = token_arg
    if not raw and cookie_file and os.path.exists(cookie_file):
        with open(cookie_file, encoding="utf-8") as fh:
            raw = fh.read()
    creds = pg.parse_credentials(raw, token_arg)
    if not creds.token:
        print(json.dumps({"ok": False, "error": "未提供有效 token（Cookie 中不含 App token）"}, ensure_ascii=False))
        return 2
    client = pg.PangguaiClient(token=creds.token, cookie_header=creds.cookie_header, timeout=timeout)
    result = {"ok": False, "token_preview": creds.token[:6] + "..."}
    try:
        info = client.user_info()
        result["user_info"] = info if isinstance(info, dict) else str(info)[:300]
        tasks = client.task_list()
        result["task_count"] = len((tasks or {}).get("items") or [])
        result["ok"] = True
    except pg.AuthError as exc:
        result["error"] = str(exc)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 3
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {exc}"
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="胖乖生活 App 短信验证码登录助手（获取 token）")
    p.add_argument("--phone", default=os.environ.get("PG_PHONE", ""), help="手机号（11 位）")
    p.add_argument("--code", default="", help="收到的短信验证码（不传则只发送验证码）")
    p.add_argument("--token-file", default=DEFAULT_TOKEN_FILE, help="token 输出文件（默认同目录 pangguai_cookie.txt）")
    p.add_argument("--cookie-file", default="", help="check 时读取的 cookie/token 文件")
    p.add_argument("--cookie", default="", help="check 时直接传入 cookie/token 文本")
    p.add_argument("--token", default="", help="check 时直接传入 token")
    p.add_argument("--check", action="store_true", help="只读自检：用已保存 token 调 user/info + task/list")
    p.add_argument("--timeout", type=float, default=15.0)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.check:
        return cmd_check(args.cookie_file, args.cookie, args.token, args.timeout)
    phone = (args.phone or "").strip()
    if not phone:
        print(json.dumps({"ok": False, "error": "缺少 --phone 手机号"}, ensure_ascii=False))
        return 2
    if not args.code:
        return cmd_send_code(phone, args.timeout)
    return cmd_login(phone, args.code.strip(), args.token_file, args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())

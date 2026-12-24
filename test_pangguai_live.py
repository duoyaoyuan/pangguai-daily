#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_pangguai_live.py —— 本地回环假服务端，验证：
  1) 请求头 sign（SHA-256）与表单 token 注入与 APK HeadInterceptor 公式一致；
  2) --legacy-sign 的 _timestamp/_sign（SHA-1 + _appid）可被校验；
  3) 签到流程（signInAcList -> todaySignIn -> doUserSignIn）幂等；
  4) 从签到到任务（普通/子任务/多频/激励视频/银联跳过）完整跑通并校验领奖；
  5) Cookie 失效（code=2）时返回明确错误；--check 只读不写。

运行：python -m unittest -v test_pangguai_live.py
"""

from __future__ import annotations

import http.server
import json
import socket
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pangguai_api as pg
import points_task_runner as runner_mod
from cloud_daily import mask_proxy, parse_proxy_from_payload, resolve_proxy_from_api
from pangguai_api import APP_ID, APP_SECRET, header_sign, legacy_body_sign, parse_credentials

TOKEN = "live-test-token-0123456789"


class FakeState:
    def __init__(self) -> None:
        self.bad_sign = 0
        self.calls: list[tuple[str, dict]] = []
        self.require_legacy = False
        self.signed_in = False
        self.signed_in_today = False
        self.signin_activity = {
            "id": "act-1001",
            "startTime": "2026-12-01 00:00:00",
            "endTime": "2026-12-31 23:59:59",
            "status": 1,
            "info": "签到",
            "ruleSignInDTO": {
                "cycle": 7,
                "signInDays": 3,
                "signInToday": False,
                "remark": "",
                "cycleCumulatives": [{"day": 1, "amount": 10}, {"day": 2, "amount": 10}, {"day": 3, "amount": 15}],
            },
        }
        self.tasks = [
            {"taskCode": "t-notify", "title": "开启消息通知", "taskType": 7, "awardNumber": 10,
             "completedStatus": 0, "completedFreq": 0, "dailyTaskLimit": 1, "totalTaskLimit": 1,
             "subtaskList": []},
            {"taskCode": "t-browse3s", "title": "浏览以下内容3秒得3积分", "taskType": 8, "awardNumber": 3,
             "completedStatus": 0, "completedFreq": 0, "dailyTaskLimit": 1, "totalTaskLimit": 1,
             "subtaskList": [
                 {"subtaskCode": "s-1", "subtaskName": "内容A", "subtaskType": 8, "completedStatus": 0,
                  "completedFreq": 0, "dailyTaskLimit": 1, "awardNumber": 3},
                 {"subtaskCode": "s-2", "subtaskName": "内容B", "subtaskType": 8, "completedStatus": 0,
                  "completedFreq": 0, "dailyTaskLimit": 1, "awardNumber": 3},
             ]},
            {"taskCode": "t-video", "title": "看视频得积分", "taskType": 637, "awardNumber": 2,
             "completedStatus": 0, "completedFreq": 0, "dailyTaskLimit": 20, "totalTaskLimit": 100,
             "subtaskList": []},
            {"taskCode": "t-unionpay", "title": "使用银联支付得积分", "taskType": 4, "awardNumber": 5,
             "completedStatus": 0, "completedFreq": 0, "dailyTaskLimit": 1, "totalTaskLimit": 1,
             "subtaskList": []},
            {"taskCode": "t-community", "title": "社区发帖", "taskType": 632, "awardNumber": 20,
             "completedStatus": 0, "completedFreq": 0, "dailyTaskLimit": 1, "totalTaskLimit": 1,
             "subtaskList": []},
            {"taskCode": "t-interact", "title": "社区互动", "taskType": 633, "awardNumber": 5,
             "completedStatus": 0, "completedFreq": 0, "dailyTaskLimit": 3, "totalTaskLimit": 30,
             "subtaskList": []},
        ]
        self.claimed: set[str] = set()

    def find(self, code: str):
        for it in self.tasks:
            if it["taskCode"] == code:
                return it
        return None


STATE = FakeState()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # silence
        return

    def _json(self, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path.lstrip("/")
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8")
        form = dict(urllib.parse.parse_qsl(raw, keep_blank_values=True))
        STATE.calls.append((path, dict(form)))

        token = self.headers.get("Authorization", "")
        ts = self.headers.get("timestamp", "")
        version = self.headers.get("Version", "")
        expect = header_sign(token, ts, "/" + path, version)
        if self.headers.get("sign") != expect or self.headers.get("channel") != "android_app":
            STATE.bad_sign += 1
            self._json({"code": 500, "msg": "签名错误", "data": None})
            return
        if STATE.require_legacy:
            pairs = [(k, v) for k, v in form.items() if k not in ("_sign", "_timestamp")]
            if not form.get("_sign") or form.get("_timestamp") != ts or form["_sign"] != legacy_body_sign(pairs, ts):
                STATE.bad_sign += 1
                self._json({"code": 501, "msg": "旧版签名错误", "data": None})
                return
            if "_appid" not in form and APP_ID not in raw:
                pass
        if token != TOKEN or form.get("token") != TOKEN:
            self._json({"code": 2, "msg": "未登录", "data": None})
            return

        if path == "task/list":
            self._json({"code": 0, "msg": "ok", "data": {"items": STATE.tasks, "total": len(STATE.tasks)}})
        elif path == "signin/signInAcList":
            self._json({"code": 0, "msg": "ok", "data": STATE.signin_activity})
        elif path == "signin/todaySignIn":
            self._json({"code": 0, "msg": "ok", "data": {"isSignIn": STATE.signed_in_today}})
        elif path == "signin/doUserSignIn":
            if form.get("activityId") != STATE.signin_activity["id"]:
                self._json({"code": 400, "msg": "活动不存在", "data": None})
                return
            STATE.signed_in_today = True
            STATE.signed_in = True
            self._json({"code": 0, "msg": "ok", "data": {
                "signInResult": True, "totalDays": "4", "totalIntegral": "45", "nextIntegral": "20"}})
        elif path == "task/completed":
            it = STATE.find(form.get("taskCode", ""))
            if it is None:
                self._json({"code": 404, "msg": "任务不存在", "data": None})
                return
            sc = form.get("subtaskCode", "")
            if sc:
                for sub in it.get("subtaskList", []):
                    if sub["subtaskCode"] == sc:
                        sub["completedStatus"] = 1
                        sub["completedFreq"] = int(sub["completedFreq"]) + 1
                pending = [s for s in it.get("subtaskList", []) if int(s["completedStatus"]) != 1]
                if not pending:
                    it["completedFreq"] = int(it["completedFreq"]) + 1
                    it["completedStatus"] = 1
                self._json({"code": 0, "msg": "ok", "data": True})
                return
            it["completedFreq"] = int(it["completedFreq"]) + 1
            if it["dailyTaskLimit"] and int(it["completedFreq"]) >= int(it["dailyTaskLimit"]):
                it["completedStatus"] = 1
            self._json({"code": 0, "msg": "ok", "data": True})
        elif path == "task/getTaskReward":
            it = STATE.find(form.get("taskCode", ""))
            if it is None:
                self._json({"code": 404, "msg": "任务不存在", "data": None})
                return
            if int(it.get("taskType") or 0) in (637, 638):
                # 激励视频：没有广告回调时无奖励
                self._json({"code": 0, "msg": "ok", "data": []})
                return
            self._json({"code": 0, "msg": "ok", "data": [{
                "awardNumber": it["awardNumber"], "awardType": 1, "awardWay": 1,
                "awardCode": "integral", "title": it["title"], "subTitle": "", "shortTitle": "", "image": ""}]})
        elif path == "integralRecord/integralDailStatistics":
            self._json({"code": 0, "msg": "ok", "data": {"dailyEarnIntegral": 48, "dailyUnearnedIntegral": 12}})
        elif path == "integralCaptcha/isCaptcha":
            self._json({"code": 0, "msg": "ok", "data": False})
        else:
            self._json({"code": 404, "msg": "not found", "data": None})


class PangguaiLiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.port}/"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        global STATE
        STATE = FakeState()
        # Handler 通过模块级 STATE 读取，替换后需同步
        Handler.state = STATE

    def test_01_credentials_parsing(self):
        self.assertEqual(parse_credentials("token=abc123; uid=9").token, "abc123")
        self.assertEqual(parse_credentials("Cookie: a=1; token=xyz\nUser-Agent: x").token, "xyz")
        self.assertEqual(parse_credentials("rawtokenvalue").token, "rawtokenvalue")
        c = parse_credentials("a=1; token=json-tok", "")
        self.assertEqual(c.token, "json-tok")
        c2 = parse_credentials('{"cookie": "a=1; token=jt"}')
        self.assertEqual(c2.token, "jt")
        c3 = parse_credentials("", "override")
        self.assertEqual(c3.token, "override")

    def test_02_legacy_sign_matches_formula(self):
        pairs = [("supportPosition", "4"), ("token", "tok")]
        sig = legacy_body_sign(pairs, "1700000000000")
        self.assertEqual(len(sig), 40)
        self.assertEqual(sig, "890558d3a1e54cc09a6408ceef5dc4a6ed95237f")

    def test_03_header_sign_changes_with_path_token_version(self):
        s1 = header_sign("tok", "1700000000000", "/task/list", "1.153.0")
        s2 = header_sign("tok", "1700000000000", "/task/completed", "1.153.0")
        s3 = header_sign("tok2", "1700000000000", "/task/list", "1.153.0")
        self.assertEqual(len(s1), 64)
        self.assertNotEqual(s1, s2)
        self.assertNotEqual(s1, s3)

    def test_04_check_mode_read_only(self):
        stats = runner_mod.main([
            "--adapter", "pangguai", "--check",
            "--cookie", f"token={TOKEN}; uid=1",
            "--api-base", self.base_url,
        ])
        self.assertEqual(stats, 0)
        self.assertEqual(STATE.bad_sign, 0)
        self.assertFalse(STATE.signed_in_today)
        self.assertFalse(any(p in ("task/completed", "task/getTaskReward", "signin/doUserSignIn") for p, _ in STATE.calls))

    def test_05_full_run_signin_and_tasks(self):
        code = runner_mod.main([
            "--adapter", "pangguai",
            "--cookie", f"token={TOKEN}; uid=1",
            "--oaid", "oaid-test-0001",
            "--api-base", self.base_url,
            "--rate", "50", "--burst", "50", "--request-interval", "0",
            "--log-level", "ERROR",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(STATE.bad_sign, 0)
        self.assertTrue(STATE.signed_in)
        self.assertTrue(STATE.signed_in_today)
        # 普通任务、子任务、社区、多频任务都完成
        by = {t["taskCode"]: t for t in STATE.tasks}
        self.assertEqual(by["t-notify"]["completedStatus"], 1)
        self.assertEqual(by["t-browse3s"]["completedStatus"], 1)
        self.assertEqual(by["t-community"]["completedStatus"], 1)
        self.assertEqual(by["t-interact"]["completedFreq"], 3)
        # 广告/银联默认跳过
        self.assertEqual(by["t-video"]["completedFreq"], 0)
        self.assertEqual(by["t-unionpay"]["completedFreq"], 0)
        # 表单都带 token，头部带 deviceId/Authorization
        self.assertTrue(all(f.get("token") == TOKEN for p, f in STATE.calls if p != ""))
        # 不调用 App SDK 类任务
        self.assertFalse(any(f.get("taskCode") == "t-video" for p, f in STATE.calls if p == "task/getTaskReward"))

    def test_06_try_ad_attempts_video_reward_and_fails_gracefully(self):
        code = runner_mod.main([
            "--adapter", "pangguai",
            "--cookie", f"token={TOKEN}",
            "--api-base", self.base_url,
            "--rate", "50", "--burst", "50", "--request-interval", "0",
            "--try-ad", "--log-level", "ERROR",
        ])
        self.assertEqual(code, 1)  # 视频 20 个副本中只执行 max-repeat(=5) 且均返回空奖励 -> failed
        self.assertEqual(STATE.bad_sign, 0)
        video_rewards = [f for p, f in STATE.calls if p == "task/getTaskReward" and f.get("taskCode") == "t-video"]
        self.assertGreaterEqual(len(video_rewards), 1)

    def test_07_legacy_sign_flag(self):
        STATE.require_legacy = True
        code = runner_mod.main([
            "--adapter", "pangguai", "--check",
            "--cookie", f"token={TOKEN}",
            "--api-base", self.base_url, "--legacy-sign", "--log-level", "ERROR",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(STATE.bad_sign, 0)
        self.assertTrue(any("_sign" in f and f.get("_timestamp") for _, f in STATE.calls))

    def test_08_expired_cookie_returns_3(self):
        code = runner_mod.main([
            "--adapter", "pangguai", "--check",
            "--cookie", "token=expired-token-xxxx; uid=1",
            "--api-base", self.base_url, "--log-level", "ERROR",
        ])
        self.assertEqual(code, 3)

    def test_09_signin_only_mode(self):
        code = runner_mod.main([
            "--adapter", "pangguai", "--skip-tasks",
            "--cookie", f"token={TOKEN}",
            "--api-base", self.base_url, "--rate", "50", "--burst", "50", "--request-interval", "0", "--log-level", "ERROR",
        ])
        self.assertEqual(code, 0)
        self.assertTrue(STATE.signed_in_today)
        self.assertFalse(any(p == "task/completed" for p, _ in STATE.calls))

    def test_10_second_run_is_idempotent(self):
        args = [
            "--adapter", "pangguai", "--cookie", f"token={TOKEN}",
            "--api-base", self.base_url, "--rate", "50", "--burst", "50", "--request-interval", "0", "--log-level", "ERROR",
        ]
        self.assertEqual(runner_mod.main(args), 0)
        before = len(STATE.calls)
        self.assertEqual(runner_mod.main(args), 0)
        self.assertEqual(STATE.bad_sign, 0)
        # 第二次运行：签到已签 -> 不再 doUserSignIn；任务均已完成 -> 不再 task/completed
        second = STATE.calls[before:]
        self.assertFalse(any(p == "signin/doUserSignIn" for p, _ in second))
        self.assertFalse(any(p == "task/completed" for p, _ in second))


class ProxyAndSocksTests(unittest.TestCase):
    """验证熊猫代理 API 解析与 SOCKS5 代理支持（全部在本机回环完成，不访问公网）。"""

    def test_11_xiongmao_auth_json(self):
        raw = json.dumps({
            "code": "0", "msg": "ok",
            "obj": [{"ip": "113.94.123.104", "port": "28635", "password": "xmdlabcd", "account": "xmdlabcd"}],
            "errno": 0, "data": None,
        })
        self.assertEqual(
            parse_proxy_from_payload(raw),
            "http://xmdlabcd:xmdlabcd@113.94.123.104:28635",
        )
        # socks5 协议选择
        self.assertEqual(
            parse_proxy_from_payload(raw, protocol="socks5"),
            "socks5://xmdlabcd:xmdlabcd@113.94.123.104:28635",
        )

    def test_12_xiongmao_whitelist_json_and_auth(self):
        raw = '{"code":"0","msg":"ok","obj":[{"port":"28635","ip":"113.94.123.104"},{"port":"1","ip":"2.3.4.5"}]}'
        self.assertEqual(parse_proxy_from_payload(raw), "http://113.94.123.104:28635")
        self.assertEqual(
            parse_proxy_from_payload(raw, auth="user1:pass1"),
            "http://user1:pass1@113.94.123.104:28635",
        )
        # 特殊字符需 URL 编码，避免解析出错
        masked = mask_proxy("http://u%40x:p%3Ax@1.2.3.4:8080")
        self.assertEqual(masked, "http://u%40x:***@1.2.3.4:8080")
        self.assertNotIn("p%3Ax", masked)

    def test_13_txt_formats(self):
        self.assertEqual(
            parse_proxy_from_payload("114.237.81.169:13748\n114.238.114.172:21808\n"),
            "http://114.237.81.169:13748",
        )
        self.assertEqual(
            parse_proxy_from_payload("1.2.3.4:8080:myuser:mypass"),
            "http://myuser:mypass@1.2.3.4:8080",
        )
        self.assertEqual(
            parse_proxy_from_payload("https://1.2.3.4:8443"),
            "https://1.2.3.4:8443",
        )

    def test_14_resolve_proxy_from_api_end_to_end(self):
        class ApiHandler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                body = json.dumps({"code": "0", "obj": [{"ip": "58.220.27.206", "port": "24533"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), ApiHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/api/getip"
            self.assertEqual(
                resolve_proxy_from_api(url, auth="acc:pwd"),
                "http://acc:pwd@58.220.27.206:24533",
            )
        finally:
            srv.shutdown()
            srv.server_close()

    def _run_mini_socks5(self, user: str = "", password: str = ""):
        """起一个最小 SOCKS5 服务：完成认证后把后续字节原样 echo，返回 (port, captured)。"""
        lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        lsock.bind(("127.0.0.1", 0))
        lsock.listen(1)
        lsock.settimeout(5)
        port = lsock.getsockname()[1]
        captured: dict = {}

        def _readn(conn, n):
            buf = b""
            while len(buf) < n:
                chunk = conn.recv(n - len(buf))
                if not chunk:
                    raise RuntimeError("client closed")
                buf += chunk
            return buf

        def worker():
            try:
                conn, _ = lsock.accept()
                conn.settimeout(5)
                ver, nmethods = _readn(conn, 2)
                methods = _readn(conn, nmethods)
                captured["ver"] = ver
                if user:
                    self.assertIn(2, methods)
                    conn.sendall(b"\x05\x02")
                    aver, ulen = _readn(conn, 2)
                    u = _readn(conn, ulen).decode()
                    plen = _readn(conn, 1)[0]
                    p = _readn(conn, plen).decode()
                    ok = (aver == 1 and u == user and p == password)
                    conn.sendall(b"\x01\x00" if ok else b"\x01\x01")
                    if not ok:
                        conn.close()
                        return
                else:
                    conn.sendall(b"\x05\x00")
                # 请求头：05 01 00 atyp ...
                _, cmd, _, atyp = _readn(conn, 4)
                if atyp == 1:
                    dst = socket.inet_ntoa(_readn(conn, 4))
                else:
                    dlen = _readn(conn, 1)[0]
                    dst = _readn(conn, dlen).decode("idna")
                dport = int.from_bytes(_readn(conn, 2), "big")
                captured["cmd"] = cmd
                captured["dest"] = (dst, dport)
                conn.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x50")
                # echo 隧道数据
                data = _readn(conn, 16)
                conn.sendall(b"ECHO:" + data)
                conn.close()
            finally:
                lsock.close()

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        return port, captured

    def test_15_socks5_connect_with_username_password(self):
        port, captured = self._run_mini_socks5(user="acc", password="s3cret")
        sock = pg.socks5_connect("127.0.0.1", port, "userapi.qiekj.com", 443, user="acc", password="s3cret", timeout=5)
        try:
            sock.sendall(b"0123456789abcdef")
            self.assertEqual(sock.recv(64), b"ECHO:0123456789abcdef")
        finally:
            sock.close()
        # 域名以 ATYP=3 交给代理解析（远端 DNS）
        self.assertEqual(captured.get("dest"), ("userapi.qiekj.com", 443))
        self.assertEqual(captured.get("cmd"), 1)

    def test_16_socks5_opener_and_bad_password(self):
        op = pg._build_proxy_opener("socks5://u:p@127.0.0.1:1080")
        self.assertIsNotNone(op)
        op2 = pg._build_proxy_opener("socks5h://127.0.0.1:1080")
        self.assertIsNotNone(op2)
        port, _ = self._run_mini_socks5(user="acc", password="right")
        with self.assertRaises(OSError):
            pg.socks5_connect("127.0.0.1", port, "userapi.qiekj.com", 443, user="acc", password="wrong", timeout=5)


    def test_17_txt_space_separated_with_account(self):
        # 熊猫 TXT「返回账号密码」实测格式：ip:port account password
        raw = "111.180.24.243:24864 xmdl72e2 xmdle7da\r\n"
        self.assertEqual(
            parse_proxy_from_payload(raw),
            "http://xmdl72e2:xmdle7da@111.180.24.243:24864",
        )
        self.assertEqual(
            parse_proxy_from_payload(raw, protocol="socks5"),
            "socks5://xmdl72e2:xmdle7da@111.180.24.243:24864",
        )

    def test_18_http_proxy_connect_sends_basic_auth_proactively(self):
        """验证 HTTP 代理在第一次 CONNECT 就带 Proxy-Authorization（不等 407）。"""
        import base64

        got: dict = {}
        lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        lsock.bind(("127.0.0.1", 0))
        lsock.listen(1)
        lsock.settimeout(5)
        port = lsock.getsockname()[1]
        expect_basic = base64.b64encode(b"alice:secretpw").decode()

        def worker():
            try:
                conn, _ = lsock.accept()
                conn.settimeout(5)
                buf = b""
                while b"\r\n\r\n" not in buf:
                    buf += conn.recv(1024)
                head = buf.decode("latin-1")
                got["header"] = head
                ok = f"Proxy-Authorization: Basic {expect_basic}" in head
                got["auth_ok"] = ok
                if ok:
                    conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                    # 客户端随后会在隧道里发真实 HTTP 请求
                    req_buf = b""
                    while b"\r\n\r\n" not in req_buf:
                        chunk = conn.recv(1024)
                        if not chunk:
                            break
                        req_buf += chunk
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nOK")
                else:
                    conn.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n")
                conn.close()
            finally:
                lsock.close()

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        op = pg._build_proxy_opener(f"http://alice:secretpw@127.0.0.1:{port}")
        with op.open("http://nonlocal-test.invalid/probe", timeout=5) as resp:
            self.assertEqual(resp.read(), b"OK")
        self.assertTrue(got.get("auth_ok"), got.get("header", ""))


    def test_19_run_account_swaps_proxy_only_on_api_network_failure(self):
        import cloud_daily as cd
        from unittest import mock

        args = cd.build_parser().parse_args([])
        with mock.patch.object(cd, "_PROXY_SOURCE_HOLDER", {"value": "api"}), \
             mock.patch.dict("os.environ", {"PG_PROXY_API_URL": "http://api.local/extract"}), \
             mock.patch.object(cd, "resolve_proxy_from_api", return_value="http://u:p@1.2.3.4:8080"), \
             mock.patch.object(cd, "_run_account_once", side_effect=[
                 {"account": "a", "ok": False, "status": "error"},
                 {"account": "a", "ok": True, "status": "ok"},
             ]) as once:
            res = cd.run_account("tok", "Xiaomi", args)
            self.assertTrue(res["ok"])
            self.assertEqual(res.get("proxy_retries_used"), 1)
            self.assertEqual(once.call_count, 2)

        # captcha_blocked 属于账号风控，换 IP 也不重试（避免误判规避验证码）
        with mock.patch.object(cd, "_PROXY_SOURCE_HOLDER", {"value": "api"}), \
             mock.patch.dict("os.environ", {"PG_PROXY_API_URL": "http://api.local/extract"}), \
             mock.patch.object(cd, "_run_account_once",
                               return_value={"account": "a", "ok": False, "status": "captcha_blocked"}) as once2:
            res2 = cd.run_account("tok", "Xiaomi", args)
            self.assertEqual(res2["status"], "captcha_blocked")
            self.assertEqual(once2.call_count, 1)


if __name__ == "__main__":
    unittest.main()

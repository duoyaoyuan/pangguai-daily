#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pangguai_api.py —— 胖乖生活（com.qiekj.user）私有接口客户端（仅标准库）

来源：对 D:\\项目组\\胖乖生活\\胖乖生活_com.qiekj.user_v1.153.0_base.apk 反编译 smali 的静态还原
  - 域名与拦截器：com/qiekj/user/http/NetworkApiKt.smali、http/interceptor/HeadInterceptor.smali
  - 请求头签名：sign = sha256("appSecret=<secret>&channel=android_app&timestamp=<ms>&token=<token>&version=<ver>&<path>")
  - 表单签名（旧版 SignInterceptor，默认关闭，--legacy-sign 开启）：
        items = [k=v ...] + token=<token> + _timestamp=<ms> + _appid=44efec05494c4ca3a4a7ada47722a1a8
        _sign = sha1("&".join(sorted(items)))，body 追加 _timestamp、_sign
  - 响应包：{"code": 0, "msg": "...", "data": ..., "t": <ms>}，code==0 成功，code==2 未登录

提供：
  - parse_credentials() / PangguaiClient：Cookie/token 登录态、签名、各业务接口
  - run_signin()：签到活动查询 + 今日签到 + 执行签到
  - CLI：python pangguai_api.py check --cookie "..."  |  raw --path task/list --param supportPosition=4
"""

from __future__ import annotations

import argparse
import base64
import functools
import hashlib
import http.client
import ipaddress
import json
import os
import random
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

BASE_URL = "https://userapi.qiekj.com/"
APP_SECRET = "nFU9pbG8YQoAe1kFh+E7eyrdlSLglwEJeA0wwHB1j5o="
# 支付宝小程序渠道（channel=alipay）使用独立签名密钥，签名字符串不含 version
# 来源：PgshAutoHelper（https://github.com/Illustar0/PgshAutoHelper）ALIPAY_APP_SECRET
ALIPAY_APP_SECRET = "Ew+ZSuppXZoA9YzBHgHmRvzt0Bw1CpwlQQtSl49QNhY="
ALIPAY_CHANNEL = "alipay"
APP_ID = "44efec05494c4ca3a4a7ada47722a1a8"
DEFAULT_VERSION = "1.153.0"
DEFAULT_BUILD = 405
DEFAULT_ANDROID = "13"
CHANNEL = "android_app"
DEFAULT_OAID = ""  # 可填抓包得到的 OAID；为空时按空串发送（与未取到 OAID 的客户端一致）

# TaskType 枚举（v1.153.0 com/qiekj/user/enum/TaskType.smali）
TASK_TYPE_NAMES: Dict[int, str] = {
    1: "GAIN_INTEGRAL",
    4: "CUP_UNION_PAY",
    7: "MSG_NOTIFY",
    8: "H5_URL",
    606: "INTERSTITIAL",
    632: "COMMUNITY_SEND_POST",
    633: "COMMUNITY_INTERACTION",
    635: "COMMUNITY_POST_LIKE",
    637: "REWARD_VIDEO",
    638: "REWARD_VIDEO_2",
    640: "WECHAT_READ",
    641: "COMMUNITY_POST_COMMENT",
    642: "COMMUNITY_INVITE_FRIENDS",
    644: "SEND_POST_REWARD_COIN",
    645: "GET_10_COMMENT_REWARD_COIN",
    646: "DAILY_REWARD_COIN",
    647: "BAIDU_ADX",
    648: "XIANYU_AD",
    -1: "SLIDE_UP",
}


def task_type_name(task_type: int) -> str:
    return TASK_TYPE_NAMES.get(int(task_type), f"TYPE_{task_type}")


_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
# 云端出口代理：GitHub Actions 的境外 IP 会被 userapi.qiekj.com 的阿里云 WAF 返回 405 拦截页，
# 通过 PG_PROXY_URL / HTTPS_PROXY 把请求转到国内出口即可恢复；支持 user:pass@host:port 形式。
_PROXY_ENV_KEYS = ("PG_PROXY_URL", "PG_HTTPS_PROXY", "HTTPS_PROXY", "https_proxy")
_PROXY_OPENER_CACHE = None
_PROXY_OPENER_KEY = ""


def configured_proxy() -> str:
    """返回显式配置的代理 URL（未配置返回空串）。"""
    for key in _PROXY_ENV_KEYS:
        value = (os.environ.get(key) or "").strip()
        if value:
            return value
    return ""


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("SOCKS5 连接被对端提前关闭")
        buf.extend(chunk)
    return bytes(buf)


def socks5_connect(
    proxy_host: str,
    proxy_port: int,
    dest_host: str,
    dest_port: int,
    user: str = "",
    password: str = "",
    timeout: float = 15.0,
) -> socket.socket:
    """纯标准库 SOCKS5（RFC 1928/1929）TCP CONNECT；始终由代理解析域名（ATYP=domain），避免境外 DNS 污染。"""
    sock = socket.create_connection((proxy_host, int(proxy_port)), timeout=timeout)
    try:
        sock.settimeout(timeout)
        sock.sendall(b"\x05\x01\x02" if user else b"\x05\x01\x00")
        ver, method = _recv_exact(sock, 2)
        if ver != 5:
            raise OSError(f"SOCKS5 版本异常: {ver}")
        if method == 2:
            u = user.encode("utf-8")
            p = (password or "").encode("utf-8")
            sock.sendall(b"\x01" + bytes([len(u)]) + u + bytes([len(p)]) + p)
            _, status = _recv_exact(sock, 2)
            if status != 0:
                raise OSError("SOCKS5 用户名密码认证失败（账号或密码不正确）")
        elif method != 0:
            raise OSError(f"SOCKS5 代理要求的认证方式不支持: {method}")
        # CONNECT：域名用 ATYP=3（代理解析）；IP 字面量用 ATYP=1
        try:
            ipaddress.IPv4Address(dest_host)
            addr = b"\x01" + socket.inet_aton(dest_host)
        except ValueError:
            raw_host = dest_host.encode("idna") if isinstance(dest_host, str) else dest_host
            addr = b"\x03" + bytes([len(raw_host)]) + raw_host
        sock.sendall(b"\x05\x01\x00" + addr + int(dest_port).to_bytes(2, "big"))
        header = _recv_exact(sock, 4)
        if header[1] != 0:
            raise OSError(f"SOCKS5 CONNECT 失败，rep={header[1]}（1=general failure,2=not allowed,5=refused）")
        atyp = header[3]
        if atyp == 1:
            _recv_exact(sock, 4 + 2)
        elif atyp == 3:
            length = _recv_exact(sock, 1)[0]
            _recv_exact(sock, length + 2)
        elif atyp == 4:
            _recv_exact(sock, 16 + 2)
        return sock
    except Exception:
        sock.close()
        raise


class _Socks5HTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, proxy: tuple, timeout: float = 15.0) -> None:
        super().__init__(host, timeout=timeout)
        self._proxy = proxy

    def connect(self) -> None:
        ph, pp, user, pwd = self._proxy
        sock = socks5_connect(ph, pp, self.host, self.port, user, pwd, self.timeout or 15.0)
        sock.settimeout(self.timeout or 15.0)
        self.sock = sock


class _Socks5HTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, proxy: tuple, timeout: float = 15.0) -> None:
        super().__init__(host, timeout=timeout)
        self._proxy = proxy

    def connect(self) -> None:
        ph, pp, user, pwd = self._proxy
        sock = socks5_connect(ph, pp, self.host, self.port, user, pwd, self.timeout or 15.0)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _Socks5HTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, proxy: tuple) -> None:
        self._proxy = proxy
        super().__init__()

    def http_open(self, req):
        return self.do_open(functools.partial(_Socks5HTTPConnection, proxy=self._proxy), req)


class _Socks5HTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, proxy: tuple) -> None:
        self._proxy = proxy
        super().__init__()

    def https_open(self, req):
        return self.do_open(functools.partial(_Socks5HTTPSConnection, proxy=self._proxy), req)


class _HttpTunnelConnection(http.client.HTTPConnection):
    """HTTP 代理 CONNECT 隧道（主动携带 Proxy-Authorization: Basic，避免 urllib 被动 407 重试失败）。"""

    def __init__(self, host: str, proxy: tuple, timeout: float = 15.0) -> None:
        super().__init__(host, timeout=timeout)
        self._proxy = proxy  # (phost, pport, basic_token)

    def connect(self) -> None:
        ph, pp, basic = self._proxy
        sock = socket.create_connection((ph, pp), timeout=self.timeout or 15.0)
        try:
            sock.settimeout(self.timeout or 15.0)
            target = f"{self.host}:{self.port}"
            lines = [
                f"CONNECT {target} HTTP/1.1",
                f"Host: {target}",
                "Proxy-Connection: keep-alive",
            ]
            if basic:
                lines.append(f"Proxy-Authorization: Basic {basic}")
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise OSError("代理 CONNECT 响应被提前关闭")
                buf.extend(chunk)
                if len(buf) > 65536:
                    raise OSError("代理 CONNECT 响应头过大")
            header_part = bytes(buf).split(b"\r\n\r\n", 1)[0].decode("latin-1", "replace")
            status_line = header_part.split("\r\n", 1)[0]
            sp = status_line.split(" ")
            code = int(sp[1]) if len(sp) > 1 and sp[1].isdigit() else 0
            if code != 200:
                raise OSError(f"代理 CONNECT 失败：HTTP {code}（{status_line}）")
            self.sock = sock
        except Exception:
            sock.close()
            raise


class _HttpTunnelHTTPSConnection(_HttpTunnelConnection, http.client.HTTPSConnection):
    def connect(self) -> None:
        super().connect()  # 建立 CONNECT 隧道（self.sock 已就绪）
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


class _HttpTunnelHandler(urllib.request.HTTPHandler):
    def __init__(self, proxy: tuple) -> None:
        self._proxy = proxy
        super().__init__()

    def http_open(self, req):
        return self.do_open(functools.partial(_HttpTunnelConnection, proxy=self._proxy), req)


class _HttpTunnelHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, proxy: tuple) -> None:
        self._proxy = proxy
        super().__init__()

    def https_open(self, req):
        return self.do_open(functools.partial(_HttpTunnelHTTPSConnection, proxy=self._proxy), req)


def _build_proxy_opener(proxy_url: str):
    url = proxy_url if "://" in proxy_url else "http://" + proxy_url
    parsed = urllib.parse.urlparse(url)
    scheme = (parsed.scheme or "http").lower()
    if scheme in ("socks5", "socks5h"):
        pport = parsed.port or 1080
        info = (parsed.hostname or "", pport, urllib.parse.unquote(parsed.username or ""), urllib.parse.unquote(parsed.password or ""))
        return urllib.request.build_opener(
            _Socks5HTTPHandler(info), _Socks5HTTPSHandler(info), urllib.request.ProxyHandler({})
        )
    basic = ""
    if parsed.username:
        token = f"{urllib.parse.unquote(parsed.username)}:{urllib.parse.unquote(parsed.password or '')}".encode("utf-8")
        basic = base64.b64encode(token).decode("ascii")
    pport = parsed.port or 8080
    info = (parsed.hostname or "", pport, basic)
    return urllib.request.build_opener(
        _HttpTunnelHandler(info), _HttpTunnelHTTPSHandler(info), urllib.request.ProxyHandler({})
    )


def _urlopen(req: urllib.request.Request, timeout: float):
    """本机地址绕过代理；其余请求在配置 PG_PROXY_URL/HTTPS_PROXY 时走指定出口。"""
    host = (urllib.parse.urlparse(req.full_url).hostname or "").lower()
    if host in _LOCAL_HOSTS:
        return _NO_PROXY_OPENER.open(req, timeout=timeout)
    proxy = configured_proxy()
    if proxy:
        global _PROXY_OPENER_CACHE, _PROXY_OPENER_KEY
        if _PROXY_OPENER_CACHE is None or _PROXY_OPENER_KEY != proxy:
            _PROXY_OPENER_CACHE = _build_proxy_opener(proxy)
            _PROXY_OPENER_KEY = proxy
        return _PROXY_OPENER_CACHE.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


class PangguaiError(RuntimeError):
    """客户端基础异常。"""


class PangguaiNetworkError(PangguaiError):
    """网络层错误（连接失败/超时/非 JSON 响应）。"""


class AuthError(PangguaiError):
    """登录态无效、Cookie/token 过期（code=2 未登录）。"""

    def __init__(self, msg: str, code: int = 2, path: str = "", data: Any = None):
        super().__init__(f"登录态无效: {msg or '未登录'}（{path}）")
        self.msg = msg
        self.code = code
        self.path = path
        self.data = data


class ApiError(PangguaiError):
    """业务错误：code != 0。"""

    def __init__(self, code: int, msg: str, data: Any = None, path: str = ""):
        super().__init__(f"[{code}] {msg or '接口返回错误'}（{path}）")
        self.code = code
        self.msg = msg
        self.data = data
        self.path = path


# --------------------------------------------------------------------------- #
# 凭证解析：支持 Cookie 串、Cookie 头、Authorization 头、裸 token、JSON 配置
# --------------------------------------------------------------------------- #
@dataclass
class Credentials:
    token: str = ""
    cookie_header: str = ""
    raw_keys: List[str] = field(default_factory=list)

    @property
    def token_masked(self) -> str:
        return mask_secret(self.token)


_TOKEN_KEYS = (
    "token",
    "authorization",
    "access_token",
    "accesstoken",
    "qe_token",
    "qetoken",
    "x-token",
    "x_token",
    "user_token",
    "usertoken",
    "session",
    "sessionid",
    "jsessionid",
    "sid",
)


def mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return value[:4] + "****" + value[-4:]


def _pick_token(pairs: Sequence[Tuple[str, str]]) -> str:
    lowered = [(k.strip().lower(), v.strip()) for k, v in pairs if k.strip()]
    for key in _TOKEN_KEYS:
        for k, v in lowered:
            if k == key and v:
                return v
    for k, v in lowered:
        if "token" in k and v:
            return v
    return ""


def parse_cookie_pairs(cookie_header: str) -> List[Tuple[str, str]]:
    pairs: List[Tuple[str, str]] = []
    for chunk in (cookie_header or "").split(";"):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        k, v = chunk.split("=", 1)
        pairs.append((k.strip(), v.strip()))
    return pairs


def parse_credentials(text: str, token_override: str = "") -> Credentials:
    """把用户粘贴的 Cookie / 请求头 / token 解析为 (token, cookie_header)。"""
    raw = (text or "").strip().lstrip("\ufeff")
    if "\n" in raw:
        raw = "\n".join(ln for ln in raw.splitlines() if not ln.strip().startswith("#")).strip()
    token = (token_override or "").strip()
    cookie_header = ""

    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict):
            cookie_header = str(obj.get("cookie") or obj.get("cookie_header") or "").strip()
            token = token or str(obj.get("token") or obj.get("authorization") or "").strip()

    if not cookie_header and not token and raw:
        header_token = ""
        cookie_parts: List[str] = []
        plain_parts: List[str] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            low = line.lower()
            if low.startswith("cookie:"):
                cookie_parts.append(line.split(":", 1)[1].strip())
            elif low.startswith("authorization:") or low.startswith("token:"):
                header_token = header_token or line.split(":", 1)[1].strip()
            else:
                plain_parts.append(line)
        if cookie_parts:
            cookie_header = "; ".join(cookie_parts)
        elif plain_parts:
            candidate = " ".join(plain_parts).strip()
            if "=" in candidate:
                cookie_header = candidate
            else:
                token = token or candidate
        if header_token and not token:
            token = header_token

    if cookie_header and "=" not in cookie_header and not token:
        token = cookie_header
        cookie_header = ""

    pairs = parse_cookie_pairs(cookie_header)
    if not token and pairs:
        token = _pick_token(pairs)
    if token and not cookie_header and raw and "=" in raw and ";" in raw:
        cookie_header = raw

    # 规整 Cookie 头（去掉换行）
    cookie_header = "; ".join(f"{k}={v}" for k, v in pairs) if pairs else ""
    return Credentials(token=token.strip(), cookie_header=cookie_header, raw_keys=[k for k, _ in pairs])


# --------------------------------------------------------------------------- #
# 签名
# --------------------------------------------------------------------------- #
def header_sign(token: str, ts: str, path: str, version: str, channel: str = CHANNEL) -> str:
    """sign 头（SHA-256，小写 hex）。path 形如 /task/list。

    channel=android_app: appSecret + channel + timestamp + token + version + path（HeadInterceptor）
    channel=alipay:      appSecret(小程序独立密钥) + channel + timestamp + token + path（无 version）
    """
    if str(channel).lower() == ALIPAY_CHANNEL:
        raw = (
            f"appSecret={ALIPAY_APP_SECRET}&channel={ALIPAY_CHANNEL}&timestamp={ts}"
            f"&token={token}&{path}"
        )
    else:
        raw = (
            f"appSecret={APP_SECRET}&channel={CHANNEL}&timestamp={ts}"
            f"&token={token}&version={version}&{path}"
        )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def legacy_body_sign(pairs: Sequence[Tuple[str, str]], ts: str) -> str:
    """SignInterceptor 的 _sign（SHA-1，小写 hex）。pairs 应为“已放入 body 的全部字段”（含 token）。"""
    items = [f"{k}={v}" for k, v in pairs]
    items.append(f"_timestamp={ts}")
    items.append(f"_appid={APP_ID}")
    items.sort()
    return hashlib.sha1("&".join(items).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# 客户端
# --------------------------------------------------------------------------- #
class PangguaiClient:
    def __init__(
        self,
        token: str = "",
        cookie_header: str = "",
        oaid: str = "",
        phone_brand: str = "Xiaomi",
        app_version: str = DEFAULT_VERSION,
        app_build: int = DEFAULT_BUILD,
        base_url: str = BASE_URL,
        timeout: float = 15.0,
        legacy_sign: bool = False,
        retries: int = 2,
        channel: str = CHANNEL,
        log_fn: Optional[Callable[[str], None]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ):
        self.token = (token or "").strip()
        self.cookie_header = (cookie_header or "").strip()
        self.oaid = (oaid or "").strip()
        self.phone_brand = (phone_brand or "Xiaomi").strip() or "Xiaomi"
        self.app_version = str(app_version or DEFAULT_VERSION).strip() or DEFAULT_VERSION
        self.app_build = int(app_build or DEFAULT_BUILD)
        self.base_url = (base_url or BASE_URL).rstrip("/") + "/"
        self.timeout = float(timeout)
        self.legacy_sign = bool(legacy_sign)
        self.retries = max(0, int(retries))
        self.channel = str(channel or CHANNEL).strip() or CHANNEL
        self.log = log_fn or (lambda _msg: None)
        self.sleep = sleep_fn

    # ---- 基础 ----
    @property
    def user_agent(self) -> str:
        return (
            f"QEUser/{self.app_version} (com.qiekj.user; build:{self.app_build}; "
            f"Android {DEFAULT_ANDROID}; userChannel:{CHANNEL}; version:{self.app_version}) OkHttp/4.12.0"
        )

    def _headers(self, path: str, ts: str) -> Dict[str, str]:
        headers = {
            "Authorization": self.token,
            "channel": self.channel,
            "deviceId": self.oaid,
            "timestamp": ts,
            "sign": header_sign(self.token, ts, path, self.app_version, self.channel),
            "Accept": "application/json",
        }
        if str(self.channel).lower() == ALIPAY_CHANNEL:
            # 小程序渠道不带 Version / phoneBrand，UA 固定 okhttp
            headers["User-Agent"] = "okhttp/4.12.0"
        else:
            headers["Version"] = self.app_version
            headers["phoneBrand"] = self.phone_brand
            headers["User-Agent"] = self.user_agent
        if self.cookie_header:
            headers["Cookie"] = self.cookie_header
        return headers

    def with_channel(self, channel: str) -> "PangguaiClient":
        """返回共享登录态、切换 channel（android_app / alipay）的客户端副本。"""
        return PangguaiClient(
            token=self.token,
            cookie_header=self.cookie_header,
            oaid=self.oaid,
            phone_brand=self.phone_brand,
            app_version=self.app_version,
            app_build=self.app_build,
            base_url=self.base_url,
            timeout=self.timeout,
            legacy_sign=self.legacy_sign,
            retries=self.retries,
            channel=channel,
            log_fn=self.log,
            sleep_fn=self.sleep,
        )

    def bootstrap_acw_tc(self, slot_key: str = "android_open_screen_1_35_0") -> str:
        """调用 /slot/get 取 WAF 会话 Cookie（acw_tc），写入 self.cookie_header。

        复用自 PgshAutoHelper `_get_acw_tc()`：云端/新 IP 直连时先拿 acw_tc 可降低被 WAF 拦截概率。
        返回完整的 acw_tc cookie 值（失败返回空串，不抛异常）。
        """
        path = "/slot/get"
        ts = str(int(time.time() * 1000))
        headers = self._headers(path, ts)
        headers["Content-Type"] = "application/x-www-form-urlencoded;charset=UTF-8"
        pairs = [("slotKey", slot_key)]
        if self.token:
            pairs.append(("token", self.token))
        data = urllib.parse.urlencode(pairs).encode("utf-8")
        req = urllib.request.Request(self.base_url + "slot/get", data=data, headers=headers, method="POST")
        try:
            with _urlopen(req, self.timeout) as resp:
                set_cookies = resp.headers.get_all("Set-Cookie") or []
        except Exception as exc:  # noqa: BLE001
            self.log(f"slot/get 获取 acw_tc 失败: {type(exc).__name__}: {exc}")
            return ""
        acw = ""
        for sc in set_cookies:
            first = sc.split(";", 1)[0].strip()
            if first.lower().startswith("acw_tc="):
                acw = first
                break
        if acw:
            existing = [p.strip() for p in self.cookie_header.split(";") if p.strip() and not p.strip().lower().startswith("acw_tc=")]
            existing.append(acw)
            self.cookie_header = "; ".join(existing)
        return acw

    def balance(self) -> Dict[str, Any]:
        """用户余额：tokenCoin（通用小票，分）、integral（积分）等，用于执行前后对账。"""
        data = self.call("user/balance", [], mutating=False)
        return data if isinstance(data, dict) else {}

    def _build_body(self, params: Sequence[Tuple[str, str]], ts: str) -> List[Tuple[str, str]]:
        pairs: List[Tuple[str, str]] = [(str(k), "" if v is None else str(v)) for k, v in params]
        if self.token:
            pairs.append(("token", self.token))
        if self.legacy_sign:
            sign = legacy_body_sign(pairs, ts)
            pairs.append(("_timestamp", ts))
            pairs.append(("_sign", sign))
        return pairs

    def _send(self, method: str, path: str, body_bytes: Optional[bytes], headers: Dict[str, str]) -> Tuple[int, bytes]:
        url = self.base_url + path
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
        try:
            with _urlopen(req, self.timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def _raw_call(
        self,
        method: str,
        path: str,
        params: Sequence[Tuple[str, str]] = (),
        retry: bool = True,
    ) -> Dict[str, Any]:
        clean_path = "/" + path.lstrip("/")
        rel_path = clean_path.lstrip("/")
        attempts = (self.retries + 1) if retry else 1
        last_exc: Optional[Exception] = None
        for attempt in range(1, attempts + 1):
            ts = str(int(time.time() * 1000))
            headers = self._headers(clean_path, ts)
            if method.upper() == "GET":
                query = list(params)
                if self.token:
                    query.append(("token", self.token))
                url = self.base_url + rel_path
                if query:
                    url += "?" + urllib.parse.urlencode(query)
                req = urllib.request.Request(url, headers=headers, method="GET")
                try:
                    with _urlopen(req, self.timeout) as resp:
                        status, raw = resp.status, resp.read()
                except urllib.error.HTTPError as exc:
                    status, raw = exc.code, exc.read()
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    last_exc = exc
                    if attempt < attempts:
                        delay = min(4.0, 0.6 * (2 ** (attempt - 1))) + random.uniform(0, 0.2)
                        self.log(f"retry GET /{rel_path} after {type(exc).__name__}, wait {delay:.2f}s")
                        self.sleep(delay)
                        continue
                    raise PangguaiNetworkError(f"GET /{rel_path} 网络失败: {exc}") from exc
            else:
                pairs = self._build_body(params, ts)
                data = urllib.parse.urlencode(pairs, doseq=True).encode("utf-8")
                headers["Content-Type"] = "application/x-www-form-urlencoded;charset=UTF-8"
                try:
                    status, raw = self._send("POST", rel_path, data, headers)
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    last_exc = exc
                    if attempt < attempts:
                        delay = min(4.0, 0.6 * (2 ** (attempt - 1))) + random.uniform(0, 0.2)
                        self.log(f"retry POST /{rel_path} after {type(exc).__name__}, wait {delay:.2f}s")
                        self.sleep(delay)
                        continue
                    raise PangguaiNetworkError(f"POST /{rel_path} 网络失败: {exc}") from exc
            text = raw.decode("utf-8", errors="replace")
            if status in (502, 503, 504) and attempt < attempts:
                delay = min(4.0, 0.6 * (2 ** (attempt - 1))) + random.uniform(0, 0.2)
                self.log(f"retry /{rel_path} HTTP {status}, wait {delay:.2f}s")
                self.sleep(delay)
                continue
            try:
                payload = json.loads(text) if text else {}
            except json.JSONDecodeError as exc:
                raise PangguaiNetworkError(
                    f"/{rel_path} 返回非 JSON（HTTP {status}）: {text[:200]!r}"
                ) from exc
            if not isinstance(payload, dict):
                raise PangguaiNetworkError(f"/{rel_path} 返回结构异常（HTTP {status}）: {text[:200]!r}")
            payload.setdefault("_http_status", status)
            return payload
        raise PangguaiNetworkError(f"/{rel_path} 重试耗尽: {last_exc}")

    def call(
        self,
        path: str,
        params: Optional[Iterable[Tuple[str, str]]] = None,
        method: str = "POST",
        mutating: bool = False,
    ) -> Any:
        """调用接口并解包 data；失败抛 AuthError / ApiError / PangguaiNetworkError。"""
        payload = self._raw_call(method, path, list(params or []), retry=not mutating)
        code = payload.get("code")
        try:
            code_int = int(code)
        except (TypeError, ValueError):
            code_int = -1
        msg = str(payload.get("msg") or "")
        if code_int == 0:
            return payload.get("data")
        if code_int == 2 or any(k in msg for k in ("未登录", "登录失效", "重新登录", "token失效", "token已失效")):
            raise AuthError(msg or "未登录", code=code_int, path=path, data=payload.get("data"))
        raise ApiError(code_int, msg, payload.get("data"), path)

    # ---- 业务接口（参数与 v1.153.0 客户端调用点一致）----
    def task_list(self, support_position: Optional[int] = 4, device_id: str = "") -> Dict[str, Any]:
        """POST task/list。supportPosition=4（积分弹窗入口）或 deviceId=<OAID>（首页入口）。"""
        if support_position is None:
            data = self.call("task/list", [("deviceId", device_id or self.oaid)], mutating=False)
        else:
            data = self.call("task/list", [("supportPosition", str(support_position))], mutating=False)
        return data if isinstance(data, dict) else {"items": data or [], "total": len(data or [])}

    def task_completed(self, task_code: str, subtask_code: str = "") -> Any:
        params = [("taskCode", task_code)]
        if subtask_code:
            params.append(("subtaskCode", subtask_code))
        return self.call("task/completed", params, mutating=True)

    def task_reward(self, task_code: str) -> List[Dict[str, Any]]:
        data = self.call("task/getTaskReward", [("taskCode", task_code)], mutating=True)
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
        if isinstance(data, dict):
            return [data]
        return []

    def sign_in_activities(self) -> List[Dict[str, Any]]:
        data = self.call("signin/signInAcList", [], mutating=False)
        if isinstance(data, dict):
            return [data] if data else []
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
        return []

    def today_sign_in(self) -> Dict[str, Any]:
        data = self.call("signin/todaySignIn", [], mutating=False)
        return data if isinstance(data, dict) else {"isSignIn": bool(data)}

    def do_sign_in(self, activity_id: str) -> Dict[str, Any]:
        data = self.call("signin/doUserSignIn", [("activityId", str(activity_id))], mutating=True)
        return data if isinstance(data, dict) else {"signInResult": bool(data)}

    def weekly_con_days(self, activity_id: str) -> Any:
        return self.call("signin/weeklyConDays", [("activityId", str(activity_id))], mutating=False)

    def daily_statistics(self) -> Dict[str, Any]:
        data = self.call("integralRecord/integralDailStatistics", [], mutating=False)
        return data if isinstance(data, dict) else {}

    def is_captcha(self) -> Any:
        return self.call("integralCaptcha/isCaptcha", [], mutating=False)

    def timed_benefit(self) -> Any:
        return self.call("timedBenefit/queryTimedBenefit", [], method="GET", mutating=False)

    def user_info(self) -> Dict[str, Any]:
        data = self.call("user/info", [], mutating=False)
        return data if isinstance(data, dict) else {}

    def integral_daily(self) -> Dict[str, Any]:
        return self.daily_statistics()


# --------------------------------------------------------------------------- #
# 业务辅助
# --------------------------------------------------------------------------- #
def reward_points(rewards: Sequence[Dict[str, Any]]) -> int:
    total = 0
    for item in rewards or []:
        if not isinstance(item, dict):
            continue
        try:
            total += int(item.get("awardNumber") or 0)
        except (TypeError, ValueError):
            continue
    return total


def run_signin(client: PangguaiClient, log: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """签到流程：活动列表 -> 今日状态 -> doUserSignIn(activityId)。幂等。"""
    log = log or (lambda _m: None)
    out: Dict[str, Any] = {
        "activities": [],
        "already_signed": None,
        "did_signin": False,
        "activity_id": None,
        "result": None,
        "errors": [],
    }
    try:
        acts = client.sign_in_activities()
    except PangguaiError as exc:
        out["errors"].append({"step": "signin/signInAcList", "error": str(exc)})
        log(f"签到活动查询失败: {exc}")
        return out
    out["activities"] = [
        {
            "id": a.get("id"),
            "status": a.get("status"),
            "startTime": a.get("startTime"),
            "endTime": a.get("endTime"),
            "cycle": (a.get("ruleSignInDTO") or {}).get("cycle") if isinstance(a.get("ruleSignInDTO"), dict) else None,
            "signInDays": (a.get("ruleSignInDTO") or {}).get("signInDays") if isinstance(a.get("ruleSignInDTO"), dict) else None,
            "signInToday": (a.get("ruleSignInDTO") or {}).get("signInToday") if isinstance(a.get("ruleSignInDTO"), dict) else None,
            "cycleCumulatives": (a.get("ruleSignInDTO") or {}).get("cycleCumulatives") if isinstance(a.get("ruleSignInDTO"), dict) else None,
        }
        for a in acts
    ]
    try:
        today = client.today_sign_in()
        out["already_signed"] = bool(today.get("isSignIn"))
    except PangguaiError as exc:
        out["errors"].append({"step": "signin/todaySignIn", "error": str(exc)})
        log(f"今日签到状态查询失败: {exc}")
        return out
    log(f"今日签到状态: {'已签到' if out['already_signed'] else '未签到'}")
    if out["already_signed"]:
        return out

    candidates: List[str] = []
    for act in acts:
        aid = act.get("id") or act.get("activityId")
        if aid:
            candidates.append(str(aid))
    if not candidates:
        out["errors"].append({"step": "signin/doUserSignIn", "error": "签到活动列表为空，找不到 activityId"})
        log("找不到可用的 activityId")
        return out

    for aid in candidates:
        try:
            result = client.do_sign_in(aid)
        except AuthError:
            raise
        except PangguaiError as exc:
            out["errors"].append({"step": f"signin/doUserSignIn({aid})", "error": str(exc)})
            log(f"activityId={aid} 签到失败: {exc}")
            continue
        ok_flag = result.get("signInResult")
        if ok_flag is False:
            out["errors"].append({"step": f"signin/doUserSignIn({aid})", "error": f"signInResult=false: {result}"})
            log(f"activityId={aid} 返回 signInResult=false")
            continue
        out.update({"did_signin": True, "activity_id": aid, "result": result})
        log(
            f"签到成功 activityId={aid} 连续{result.get('totalDays')}天 "
            f"累计{result.get('totalIntegral')} 下次{result.get('nextIntegral')}"
        )
        return out
    return out


def describe_tasks(items: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把 task/list 的原始任务整理成可读摘要。"""
    rows: List[Dict[str, Any]] = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        ttype = int(it.get("taskType") or 0)
        subs = []
        for sub in it.get("subtaskList") or []:
            if not isinstance(sub, dict):
                continue
            subs.append(
                {
                    "subtaskCode": sub.get("subtaskCode"),
                    "subtaskName": sub.get("subtaskName"),
                    "subtaskType": sub.get("subtaskType"),
                    "completedStatus": sub.get("completedStatus"),
                    "completedFreq": sub.get("completedFreq"),
                    "dailyTaskLimit": sub.get("dailyTaskLimit"),
                    "awardNumber": sub.get("awardNumber"),
                }
            )
        rows.append(
            {
                "taskCode": it.get("taskCode"),
                "title": it.get("title"),
                "taskType": ttype,
                "taskTypeName": task_type_name(ttype),
                "awardNumber": it.get("awardNumber"),
                "status": it.get("status"),
                "completedStatus": it.get("completedStatus"),
                "completedFreq": it.get("completedFreq"),
                "dailyTaskLimit": it.get("dailyTaskLimit"),
                "totalTaskLimit": it.get("totalTaskLimit"),
                "jumpLink": it.get("jumpLink"),
                "subtasks": subs,
            }
        )
    return rows


# --------------------------------------------------------------------------- #
# 独立 CLI：check / raw
# --------------------------------------------------------------------------- #
def _collect_cookie_text(args: argparse.Namespace) -> str:
    parts: List[str] = []
    if args.cookie:
        parts.append(args.cookie)
    if args.cookie_file:
        with open(args.cookie_file, "r", encoding="utf-8") as fh:
            parts.append(fh.read())
    return "\n".join(parts)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="胖乖生活私有接口客户端（仅自有账号、仅标准库）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--cookie", default=os.environ.get("PG_COOKIE", ""), help="Cookie 串 / 含 Cookie 头的文本")
        p.add_argument("--cookie-file", default=os.environ.get("PG_COOKIE_FILE", ""))
        p.add_argument("--token", default=os.environ.get("PG_TOKEN", ""), help="直接指定 token（优先于 Cookie 内的 token）")
        p.add_argument("--oaid", default=os.environ.get("PG_OAID", ""), help="设备 OAID（可空）")
        p.add_argument("--phone-brand", default=os.environ.get("PG_PHONE_BRAND", "Xiaomi"))
        p.add_argument("--app-version", default=os.environ.get("PG_APP_VERSION", DEFAULT_VERSION))
        p.add_argument("--app-build", type=int, default=int(os.environ.get("PG_APP_BUILD", str(DEFAULT_BUILD))))
        p.add_argument("--legacy-sign", action="store_true", help="同时在表单追加 _timestamp/_sign（旧版 SignInterceptor 方案）")
        p.add_argument("--timeout", type=float, default=15.0)

    p_check = sub.add_parser("check", help="校验登录态并输出任务/签到/当日统计（只读）")
    add_common(p_check)
    p_check.add_argument("--raw", action="store_true", help="输出 task/list 原始 data")

    p_raw = sub.add_parser("raw", help="直接调用任意接口（调试用）")
    add_common(p_raw)
    p_raw.add_argument("--path", required=True, help="如 task/list")
    p_raw.add_argument("--param", action="append", default=[], help="k=v，可重复")
    p_raw.add_argument("--method", default="POST", choices=["POST", "GET"])
    p_raw.add_argument("--mutating", action="store_true", help="标记为写操作（关闭自动重试）")

    args = parser.parse_args(argv)
    creds = parse_credentials(_collect_cookie_text(args), args.token)
    if not creds.token and not creds.cookie_header:
        print(json.dumps({"ok": False, "error": "缺少 Cookie/token：请用 --cookie、--token 或 --cookie-file 提供"}, ensure_ascii=False))
        return 2
    client = PangguaiClient(
        token=creds.token,
        cookie_header=creds.cookie_header,
        oaid=args.oaid,
        phone_brand=args.phone_brand,
        app_version=args.app_version,
        app_build=args.app_build,
        timeout=args.timeout,
        legacy_sign=args.legacy_sign,
        log_fn=lambda m: print(m, file=sys.stderr),
    )

    if args.cmd == "raw":
        params = []
        for kv in args.param:
            if "=" in kv:
                k, v = kv.split("=", 1)
                params.append((k, v))
        try:
            data = client.call(args.path, params, method=args.method, mutating=args.mutating)
            print(json.dumps({"ok": True, "data": data}, ensure_ascii=False, indent=2))
            return 0
        except PangguaiError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
            return 1

    result: Dict[str, Any] = {"ok": False, "token_masked": creds.token_masked, "cookie_keys": creds.raw_keys}
    try:
        data = client.task_list()
        if args.raw:
            result["task_list_raw"] = data
        items = data.get("items") or []
        result["login_ok"] = True
        result["tasks"] = describe_tasks(items)
        result["pending_count"] = sum(
            1 for t in result["tasks"]
            if int(t.get("completedStatus") or 0) != 1
            and not (int(t.get("dailyTaskLimit") or 0) > 0 and int(t.get("completedFreq") or 0) >= int(t.get("dailyTaskLimit") or 0))
        )
    except AuthError as exc:
        result["error"] = str(exc)
        result["hint"] = "Cookie/token 已失效或不是该账号的登录态，请重新抓包获取"
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 3
    except PangguaiError as exc:
        result["error"] = str(exc)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1

    for key, fn in (("signin_activities", client.sign_in_activities), ("today_signin", client.today_sign_in), ("daily_stats", client.daily_statistics)):
        try:
            result[key] = fn()
        except PangguaiError as exc:
            result[key] = {"error": str(exc)}
    result["ok"] = True
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

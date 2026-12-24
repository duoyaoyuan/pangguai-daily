#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
points_task_runner.py
积分任务自动化执行器

适配器：
  - mock     ：本地模拟演示（默认）
  - http     ：官方开放接口骨架（按文档填端点）
  - pangguai ：胖乖生活真实账号适配器（Cookie/token 登录态 + 私有接口 task/list、task/completed、
               task/getTaskReward、signin/*，签名实现见同目录 pangguai_api.py）

pangguai 适配器只操作自己的账号：签到、拉取任务列表、对可完成的任务提交完成并领奖；
不包含多账号、不绕过验证码/广告回调，遇到风控拦截（服务端返回错误码）只记录并跳过。
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import os
import random
import sys
import threading
import time
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional

logger = logging.getLogger("points_runner")


# --------------------------------------------------------------------------- #
# 数据模型
# --------------------------------------------------------------------------- #
@dataclasses.dataclass
class Task:
    task_id: str
    name: str
    task_type: str
    reward: int
    done: bool = False
    cooldown_seconds: int = 0
    payload: Dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class ExecutionResult:
    ok: bool
    message: str = ""
    detail: Dict[str, Any] = dataclasses.field(default_factory=dict)


# --------------------------------------------------------------------------- #
# 限流：令牌桶
# --------------------------------------------------------------------------- #
class TokenBucket:
    """线程安全的令牌桶限流器。rate 单位：令牌/秒；capacity 为突发容量。"""

    def __init__(self, rate: float, capacity: float):
        if rate <= 0 or capacity <= 0:
            raise ValueError("rate 与 capacity 必须为正数")
        self.rate = float(rate)
        self.capacity = float(capacity)
        self._tokens = float(capacity)
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def _refill(self) -> None:
        now = time.monotonic()
        delta = now - self._last
        if delta > 0:
            self._tokens = min(self.capacity, self._tokens + delta * self.rate)
            self._last = now

    def acquire(self, tokens: float = 1.0, timeout: Optional[float] = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._lock:
                self._refill()
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return True
            if deadline is not None and time.monotonic() >= deadline:
                return False
            time.sleep(min(0.05, 1.0 / max(self.rate, 1e-6)))


# --------------------------------------------------------------------------- #
# 重试策略：指数退避 + 抖动
# --------------------------------------------------------------------------- #
class RetryPolicy:
    def __init__(
        self,
        max_attempts: int = 3,
        base_delay: float = 0.5,
        max_delay: float = 8.0,
        jitter: float = 0.3,
    ):
        if max_attempts < 1:
            raise ValueError("max_attempts 必须 >= 1")
        self.max_attempts = max_attempts
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.jitter = jitter

    def delay_for(self, attempt: int) -> float:
        raw = min(self.max_delay, self.base_delay * (2 ** (attempt - 1)))
        return raw * (1.0 + random.uniform(-self.jitter, self.jitter))


# --------------------------------------------------------------------------- #
# 适配器抽象
# --------------------------------------------------------------------------- #
class TaskAdapter(ABC):
    """积分平台适配层。接入官方接口时实现本类即可，Runner 不感知具体协议。"""

    @abstractmethod
    def authenticate(self) -> None:
        """校验/刷新登录态；失败时抛出异常。"""

    @abstractmethod
    def list_tasks(self) -> List[Task]:
        """返回当前账号的积分任务列表。"""

    @abstractmethod
    def execute(self, task: Task) -> ExecutionResult:
        """执行单个任务。"""

    @abstractmethod
    def verify(self, task: Task) -> bool:
        """回查任务是否已计入积分。"""


# --------------------------------------------------------------------------- #
# 本地模拟适配器（可运行演示）
# --------------------------------------------------------------------------- #
class MockAdapter(TaskAdapter):
    def __init__(self, seed: Optional[int] = None, fail_rate: float = 0.2):
        self._rng = random.Random(seed)
        self._fail_rate = fail_rate
        self._done: set[str] = set()
        self._tasks = [
            Task("sign_in_daily", "每日签到", "checkin", 10, cooldown_seconds=86400),
            Task("browse_60s", "浏览推荐内容 60 秒", "browse", 5, cooldown_seconds=86400),
            Task("share_to_friend", "分享内容给好友", "share", 8, cooldown_seconds=86400),
            Task(
                "survey_weekly",
                "完成每周问卷",
                "survey",
                20,
                cooldown_seconds=604800,
                payload={"questions": 5},
            ),
            Task("watch_ad", "观看激励视频", "video", 15, cooldown_seconds=3600),
        ]

    def authenticate(self) -> None:
        logger.info("mock authenticate: ok (demo account)")

    def list_tasks(self) -> List[Task]:
        return list(self._tasks)

    def execute(self, task: Task) -> ExecutionResult:
        time.sleep(self._rng.uniform(0.05, 0.15))
        if self._rng.random() < self._fail_rate:
            return ExecutionResult(False, "mock transient failure")
        if task.task_id in self._done:
            return ExecutionResult(True, "already completed", {"task_id": task.task_id})
        self._done.add(task.task_id)
        return ExecutionResult(True, "ok", {"task_id": task.task_id})

    def verify(self, task: Task) -> bool:
        return task.task_id in self._done


# --------------------------------------------------------------------------- #
# 官方接口适配器骨架（按官方文档填写端点与字段）
# --------------------------------------------------------------------------- #
class HttpTaskAdapter(TaskAdapter):
    """
    通过官方开放平台接口执行任务。
    端点路径、请求字段、鉴权方式均需对照官方文档填写；
    此处仅为结构示例，不包含任何第三方私有接口信息。
    """

    def __init__(self, base_url: str, token: str, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._http = None
        self._verified: set[str] = set()

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def authenticate(self) -> None:
        if not self.base_url or not self.token:
            raise RuntimeError("缺少 POINTS_API_BASE 或 POINTS_API_TOKEN")
        try:
            import requests  # noqa: PLC0415
        except ImportError as exc:
            raise RuntimeError("需要安装依赖: pip install requests") from exc
        self._http = requests.Session()
        self._http.headers.update(self._headers())

    def list_tasks(self) -> List[Task]:
        resp = self._http.get(f"{self.base_url}/v1/points/tasks", timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
        items = data.get("data", data) if isinstance(data, dict) else data
        tasks: List[Task] = []
        for item in items:
            tasks.append(
                Task(
                    task_id=str(item["task_id"]),
                    name=str(item.get("name", "")),
                    task_type=str(item.get("type", "unknown")),
                    reward=int(item.get("reward", 0)),
                    done=bool(item.get("done", False)),
                    cooldown_seconds=int(item.get("cooldown_seconds", 0)),
                    payload=dict(item.get("payload", {})),
                )
            )
        return tasks

    def execute(self, task: Task) -> ExecutionResult:
        resp = self._http.post(
            f"{self.base_url}/v1/points/tasks/{task.task_id}/complete",
            json={"task_id": task.task_id, "payload": task.payload},
            timeout=self.timeout,
        )
        if resp.status_code in (200, 201, 202):
            body = resp.json() if resp.content else {}
            ok = bool(body.get("success", True))
            return ExecutionResult(ok, str(body.get("message", "ok")), body)
        return ExecutionResult(False, f"HTTP {resp.status_code}: {resp.text[:200]}")

    def verify(self, task: Task) -> bool:
        resp = self._http.get(
            f"{self.base_url}/v1/points/tasks/{task.task_id}/status",
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            return False
        body = resp.json()
        status = body.get("data", body) if isinstance(body, dict) else {}
        return bool(status.get("completed", False))


# --------------------------------------------------------------------------- #
# 胖乖生活真实账号适配器（改造自 open-api 骨架，走 pangguai_api.py 的客户端）
# --------------------------------------------------------------------------- #
# taskType 分支策略（来自 v1.153.0 APK 的 taskEvent 分发）：
#   可由接口直接完成：7 通知 / 8 H5 / 3、6、10..200 网页类 / 社区类 632,633,635,640,641,642
#   仅能由 App SDK/广告回调完成：637、638 激励视频（直接调 getTaskReward）；606/647/648/-1 广告位
#   需 App 内签约或活动页：4 银联、1 积分活动页
PG_ATTEMPT_TYPES = {3, 5, 6, 7, 8} | set(range(10, 201)) | {605, 632, 633, 635, 640, 641, 644}
PG_VIDEO_TYPES = {637, 638}
PG_APP_ONLY_TYPES = {1, 4, 606, 647, 648, -1}


class PangguaiAdapter(TaskAdapter):
    """把胖乖生活 task/list 的任务映射到 TaskAdapter 接口。"""

    def __init__(
        self,
        client: Any,
        do_signin: bool = True,
        try_ad: bool = False,
        all_types: bool = False,
        list_by_oaid: bool = False,
        max_repeat: int = 5,
        request_interval: float = 0.8,
        log_fn: Optional[Any] = None,
    ):
        self.client = client
        self.do_signin = bool(do_signin)
        self.try_ad = bool(try_ad)
        self.all_types = bool(all_types)
        self.list_by_oaid = bool(list_by_oaid)
        self.max_repeat = max(1, int(max_repeat))
        self.request_interval = max(0.0, float(request_interval))
        self._log = log_fn or (lambda _msg: None)
        self._items: List[Dict[str, Any]] = []
        self._raw_by_code: Dict[str, Dict[str, Any]] = {}
        self.skipped: List[Dict[str, Any]] = []
        self.signin: Dict[str, Any] = {}
        self._video_ok: set[str] = set()
        self._reward_total = 0
        self._reward_log: List[Dict[str, Any]] = []
        self._last_tasks_raw: Dict[str, Any] = {}
        self._summary_cache: Optional[Dict[str, Any]] = None

    # ---- 内部 ----
    def _pause(self) -> None:
        if self.request_interval > 0:
            time.sleep(self.request_interval * random.uniform(0.85, 1.15))

    def _fetch_task_data(self) -> Dict[str, Any]:
        if self.list_by_oaid:
            data = self.client.task_list(support_position=None, device_id=getattr(self.client, "oaid", ""))
            self._last_tasks_raw = data or {}
            items = self._last_tasks_raw.get("items") if isinstance(self._last_tasks_raw, dict) else None
            self._items = [it for it in (items or []) if isinstance(it, dict)]
        else:
            # 合并两个入口：supportPosition=4（积分弹窗）与 1（首页任务列表），按 taskCode 去重
            merged: List[Dict[str, Any]] = []
            seen: set[str] = set()
            errors: List[Dict[str, Any]] = []
            for pos in (4, 1):
                try:
                    data = self.client.task_list(support_position=pos)
                except Exception as exc:  # noqa: BLE001
                    errors.append({"supportPosition": pos, "error": f"{type(exc).__name__}: {exc}"})
                    if pos == 4:
                        raise
                    continue
                items = data.get("items") if isinstance(data, dict) else None
                for it in items or []:
                    if not isinstance(it, dict):
                        continue
                    code = str(it.get("taskCode") or "")
                    if code and code in seen:
                        continue
                    if code:
                        seen.add(code)
                    it = dict(it)
                    it.setdefault("_supportPosition", pos)
                    merged.append(it)
            self._items = merged
            self._last_tasks_raw = {"items": merged, "total": len(merged), "errors": errors}
        self._raw_by_code = {}
        for it in self._items:
            code = str(it.get("taskCode") or "")
            if code and code not in self._raw_by_code:
                self._raw_by_code[code] = it
        return self._last_tasks_raw

    @staticmethod
    def _sub_pending(sub: Dict[str, Any]) -> bool:
        if int(sub.get("completedStatus") or 0) == 1:
            return False
        limit = int(sub.get("dailyTaskLimit") or 0)
        freq = int(sub.get("completedFreq") or 0)
        return not (limit > 0 and freq >= limit)

    def _classify(self, ttype: int, pending_subs: List[Dict[str, Any]]) -> Tuple[str, str]:
        """返回 (mode, reason)。mode: attempt / skip。"""
        if pending_subs:
            return "attempt", ""
        if self.all_types:
            return "attempt", ""
        if ttype in PG_VIDEO_TYPES:
            if self.try_ad:
                return "attempt", ""
            return "skip", "rewarded_video_needs_ad_sdk_callback（可加 --try-ad 仅尝试直接领奖）"
        if ttype in PG_APP_ONLY_TYPES:
            return "skip", "ad_or_unionpay_or_activity_page_not_api_only"
        if ttype in PG_ATTEMPT_TYPES:
            return "attempt", ""
        return "skip", "unknown_task_type（可加 --all-types 尝试）"

    @staticmethod
    def _task_state(it: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "completedStatus": int(it.get("completedStatus") or 0),
            "completedFreq": int(it.get("completedFreq") or 0),
            "dailyTaskLimit": int(it.get("dailyTaskLimit") or 0),
            "status": int(it.get("status") or 0),
        }

    def _is_done(self, it: Dict[str, Any]) -> bool:
        st = self._task_state(it)
        if st["completedStatus"] == 1:
            return True
        if st["dailyTaskLimit"] > 0 and st["completedFreq"] >= st["dailyTaskLimit"]:
            return True
        return False

    # ---- TaskAdapter 接口 ----
    def authenticate(self) -> None:
        self._fetch_task_data()  # AuthError 会在这里抛出
        if self.do_signin:
            try:
                from pangguai_api import run_signin  # noqa: PLC0415

                self.signin = run_signin(self.client, log=self._log)
            except Exception as exc:  # noqa: BLE001
                self.signin = {"errors": [{"step": "signin", "error": f"{type(exc).__name__}: {exc}"}]}
                self._log(f"签到流程异常: {exc}")
            self._fetch_task_data()
        self._log(f"已加载任务 {len(self._items)} 条")

    def list_tasks(self) -> List[Task]:
        if not self._items:
            self._fetch_task_data()
        tasks: List[Task] = []
        self.skipped = []
        used_ids: set[str] = set()
        for idx, it in enumerate(self._items):
            code = str(it.get("taskCode") or f"idx{idx}")
            ttype = int(it.get("taskType") or 0)
            title = str(it.get("title") or "")
            state = self._task_state(it)
            subs = [s for s in (it.get("subtaskList") or []) if isinstance(s, dict)]
            pending_subs = [s for s in subs if self._sub_pending(s)]
            done = self._is_done(it)
            reward = int(it.get("awardNumber") or 0)
            if done:
                task_id = code if code not in used_ids else f"{code}#{idx}"
                used_ids.add(task_id)
                tasks.append(
                    Task(task_id, title, str(ttype), reward, done=True, payload={"raw": it, "before": state})
                )
                continue
            mode, reason = self._classify(ttype, pending_subs)
            if mode != "attempt":
                self.skipped.append(
                    {
                        "taskCode": code,
                        "title": title,
                        "taskType": ttype,
                        "taskTypeName": _pg_type_name(ttype),
                        "awardNumber": reward,
                        "reason": reason,
                    }
                )
                continue
            if pending_subs:
                copies = 1
            else:
                limit = state["dailyTaskLimit"]
                remaining = max(1, limit - state["completedFreq"]) if limit > 0 else 1
                copies = min(self.max_repeat, remaining)
            for k in range(copies):
                task_id = code if (k == 0 and code not in used_ids) else f"{code}#{idx}-{k}"
                used_ids.add(task_id)
                tasks.append(
                    Task(
                        task_id,
                        title,
                        str(ttype),
                        reward,
                        done=False,
                        payload={"raw": it, "before": state, "copy": k},
                    )
                )
        return tasks

    def execute(self, task: Task) -> ExecutionResult:
        raw = task.payload.get("raw") or {}
        code = str(raw.get("taskCode") or "")
        ttype = int(raw.get("taskType") or 0)
        detail: Dict[str, Any] = {"taskCode": code, "taskType": ttype, "taskTypeName": _pg_type_name(ttype)}
        if not code:
            return ExecutionResult(False, "缺少 taskCode，跳过", detail)

        # 子任务列表（若有）
        subs = [s for s in (raw.get("subtaskList") or []) if isinstance(s, dict)]
        pending_subs = [s for s in subs if self._sub_pending(s)]

        # 1) 激励视频：客户端在广告回调后直接 getTaskReward，不调 task/completed
        if ttype in PG_VIDEO_TYPES and not pending_subs:
            try:
                rewards = self.client.task_reward(code)
            except Exception as exc:  # noqa: BLE001
                return ExecutionResult(False, f"getTaskReward 失败: {exc}", detail)
            pts = _pg_reward_points(rewards)
            detail.update({"rewards": rewards, "reward_points": pts, "path": "getTaskReward"})
            self._pause()
            if not rewards:
                return ExecutionResult(False, "getTaskReward 返回空列表（需广告 SDK 回调/未满足条件）", detail)
            self._video_ok.add(task.task_id)
            self._record_reward(task, pts, rewards)
            return ExecutionResult(True, f"reward +{pts}", detail)

        # 2) 普通任务：先完成（含子任务），再领奖
        detail["subtasks"] = []
        try:
            if pending_subs:
                for sub in pending_subs:
                    scode = str(sub.get("subtaskCode") or "")
                    res = self.client.task_completed(code, scode)
                    ok = res is not False
                    detail["subtasks"].append({"subtaskCode": scode, "name": sub.get("subtaskName"), "ok": ok, "result": res})
                    self._log(f"  subtask {scode} -> {res}")
                    self._pause()
                    if not ok:
                        return ExecutionResult(False, f"子任务 {scode} 返回 false", detail)
            else:
                res = self.client.task_completed(code)
                detail["completed_result"] = res
                self._pause()
                if res is False:
                    return ExecutionResult(False, "task/completed 返回 false", detail)
        except Exception as exc:  # noqa: BLE001
            detail["error"] = str(exc)
            return ExecutionResult(False, f"task/completed 失败: {exc}", detail)

        try:
            rewards = self.client.task_reward(code)
        except Exception as exc:  # noqa: BLE001
            detail["reward_error"] = str(exc)
            self._log(f"  task {code} 完成但领奖失败: {exc}")
            return ExecutionResult(True, f"completed; reward claim error: {exc}", detail)
        pts = _pg_reward_points(rewards)
        detail.update({"rewards": rewards, "reward_points": pts})
        self._record_reward(task, pts, rewards)
        self._pause()
        return ExecutionResult(True, f"completed, reward +{pts}", detail)

    def verify(self, task: Task) -> bool:
        raw = task.payload.get("raw") or {}
        code = str(raw.get("taskCode") or "")
        if task.task_id in self._video_ok:
            return True
        before = task.payload.get("before") or {}
        try:
            self._fetch_task_data()
        except Exception as exc:  # noqa: BLE001
            self._log(f"verify 刷新 task/list 失败: {exc}")
            return False
        now = self._raw_by_code.get(code)
        if now is None:
            return False
        after = self._task_state(now)
        if self._is_done(now):
            return True
        if after["completedFreq"] > int(before.get("completedFreq") or 0):
            return True
        # 子任务型：核对此前未完成的子任务是否都推进了
        subs = [s for s in (now.get("subtaskList") or []) if isinstance(s, dict)]
        if subs:
            return all(not self._sub_pending(s) for s in subs)
        return False

    # ---- 汇总 ----
    def _record_reward(self, task: Task, pts: int, rewards: List[Dict[str, Any]]) -> None:
        if pts:
            self._reward_total += pts
        self._reward_log.append(
            {
                "taskCode": str((task.payload.get("raw") or {}).get("taskCode") or ""),
                "title": task.name,
                "taskType": int(task.task_type or 0),
                "rewardPoints": pts,
                "rewards": rewards,
            }
        )

    def summary(self) -> Dict[str, Any]:
        if self._summary_cache is not None:
            return self._summary_cache
        out: Dict[str, Any] = {
            "token_masked": getattr(self.client, "token_masked", "") or _mask(getattr(self.client, "token", "")),
            "signin": self.signin,
            "skipped": self.skipped,
            "rewards_claimed_points": self._reward_total,
            "rewards": self._reward_log,
        }
        try:
            self._fetch_task_data()
            rows = [
                {
                    "taskCode": it.get("taskCode"),
                    "title": it.get("title"),
                    "taskType": int(it.get("taskType") or 0),
                    "taskTypeName": _pg_type_name(int(it.get("taskType") or 0)),
                    "awardNumber": it.get("awardNumber"),
                    "completedStatus": it.get("completedStatus"),
                    "completedFreq": it.get("completedFreq"),
                    "dailyTaskLimit": it.get("dailyTaskLimit"),
                    "done": self._is_done(it),
                }
                for it in self._items
            ]
            out["tasks_after"] = rows
            out["tasks_total"] = len(rows)
            out["tasks_done"] = sum(1 for r in rows if r["done"])
            out["tasks_pending"] = len(rows) - out["tasks_done"]
        except Exception as exc:  # noqa: BLE001
            out["tasks_after_error"] = str(exc)
        try:
            out["daily_stats"] = self.client.daily_statistics()
        except Exception as exc:  # noqa: BLE001
            out["daily_stats_error"] = str(exc)
        self._summary_cache = out
        return out

    # ---- check 模式：只读巡检 ----
    def inspect(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"ok": False}
        try:
            self._fetch_task_data()
        except Exception as exc:  # noqa: BLE001
            out["error"] = str(exc)
            return out
        out["ok"] = True
        out["tasks"] = [
            {
                "taskCode": it.get("taskCode"),
                "title": it.get("title"),
                "taskType": int(it.get("taskType") or 0),
                "taskTypeName": _pg_type_name(int(it.get("taskType") or 0)),
                "awardNumber": it.get("awardNumber"),
                "completedStatus": it.get("completedStatus"),
                "completedFreq": it.get("completedFreq"),
                "dailyTaskLimit": it.get("dailyTaskLimit"),
                "done": self._is_done(it),
                "subtaskList": it.get("subtaskList") or [],
            }
            for it in self._items
        ]
        out["tasks_total"] = len(out["tasks"])
        out["tasks_done"] = sum(1 for t in out["tasks"] if t["done"])
        out["tasks_pending"] = out["tasks_total"] - out["tasks_done"]
        for key, fn in (
            ("signin_activities", self.client.sign_in_activities),
            ("today_signin", self.client.today_sign_in),
            ("daily_stats", self.client.daily_statistics),
        ):
            try:
                out[key] = fn()
            except Exception as exc:  # noqa: BLE001
                out[key] = {"error": str(exc)}
        return out


def _mask(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return value[:4] + "****" + value[-4:]


def _pg_type_name(ttype: int) -> str:
    try:
        from pangguai_api import task_type_name  # noqa: PLC0415

        return task_type_name(ttype)
    except Exception:  # noqa: BLE001
        return f"TYPE_{ttype}"


def _pg_reward_points(rewards: List[Dict[str, Any]]) -> int:
    try:
        from pangguai_api import reward_points  # noqa: PLC0415

        return reward_points(rewards)
    except Exception:  # noqa: BLE001
        return 0


# --------------------------------------------------------------------------- #
# 执行器
# --------------------------------------------------------------------------- #
class Runner:
    def __init__(
        self,
        adapter: TaskAdapter,
        bucket: TokenBucket,
        retry: RetryPolicy,
        max_tasks: Optional[int] = None,
        dry_run: bool = False,
        min_interval: float = 0.0,
    ):
        self.adapter = adapter
        self.bucket = bucket
        self.retry = retry
        self.max_tasks = max_tasks
        self.dry_run = dry_run
        self.min_interval = min_interval

    def _with_retry(self, task: Task) -> bool:
        for attempt in range(1, self.retry.max_attempts + 1):
            try:
                res = self.adapter.execute(task)
                if res.ok:
                    if self.adapter.verify(task):
                        logger.info(
                            "task=%s attempt=%d verified reward=+%d",
                            task.task_id,
                            attempt,
                            task.reward,
                        )
                        return True
                    logger.warning(
                        "task=%s attempt=%d verify failed", task.task_id, attempt
                    )
                else:
                    logger.warning(
                        "task=%s attempt=%d execute failed msg=%s",
                        task.task_id,
                        attempt,
                        res.message,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "task=%s attempt=%d exception=%s: %s",
                    task.task_id,
                    attempt,
                    type(exc).__name__,
                    exc,
                )
            if attempt < self.retry.max_attempts:
                delay = self.retry.delay_for(attempt)
                logger.debug("backoff %.2fs before next attempt", delay)
                time.sleep(delay)
        return False

    def run(self) -> Dict[str, Any]:
        stats: Dict[str, Any] = {
            "total": 0,
            "skipped_done": 0,
            "executed": 0,
            "succeeded": 0,
            "failed": 0,
            "reward_gained": 0,
        }
        self.adapter.authenticate()
        tasks = self.adapter.list_tasks()
        stats["total"] = len(tasks)
        pending = [t for t in tasks if not t.done]
        stats["skipped_done"] = len(tasks) - len(pending)
        logger.info("fetched tasks=%d pending=%d", len(tasks), len(pending))

        processed = 0
        for task in pending:
            if self.max_tasks is not None and processed >= self.max_tasks:
                logger.info("reached max_tasks=%d, stop", self.max_tasks)
                break
            if not self.bucket.acquire(1.0, timeout=30.0):
                logger.warning("rate limit wait exhausted, skip task=%s", task.task_id)
                stats["failed"] += 1
                continue
            if self.dry_run:
                logger.info(
                    "[dry-run] would execute task=%s name=%s reward=+%d",
                    task.task_id,
                    task.name,
                    task.reward,
                )
                processed += 1
                continue
            processed += 1
            stats["executed"] += 1
            if self._with_retry(task):
                stats["succeeded"] += 1
                stats["reward_gained"] += task.reward
            else:
                stats["failed"] += 1
            if self.min_interval > 0:
                time.sleep(self.min_interval * random.uniform(0.8, 1.2))
        summary_fn = getattr(self.adapter, "summary", None)
        if callable(summary_fn):
            try:
                stats["adapter"] = summary_fn()
            except Exception as exc:  # noqa: BLE001
                stats["adapter_summary_error"] = f"{type(exc).__name__}: {exc}"
        return stats


# --------------------------------------------------------------------------- #
# 日志与脱敏
# --------------------------------------------------------------------------- #
def mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}****{value[-4:]}"


def setup_logging(level: str, log_file: Optional[str] = None) -> None:
    handlers: List[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_file:
        parent = os.path.dirname(os.path.abspath(log_file))
        os.makedirs(parent, exist_ok=True)
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=handlers,
        force=True,
    )


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="积分任务自动化执行器（mock 演示 / http 开放接口 / pangguai 胖乖生活真实账号）"
    )
    p.add_argument("--adapter", choices=["mock", "http", "pangguai"], default="mock")
    p.add_argument("--rate", type=float, default=0.5, help="令牌桶速率（次/秒）")
    p.add_argument("--burst", type=float, default=2.0, help="令牌桶突发容量")
    p.add_argument("--max-attempts", type=int, default=None, help="单任务最大尝试次数（默认 mock/http=3，pangguai=1）")
    p.add_argument("--base-delay", type=float, default=0.5)
    p.add_argument("--max-delay", type=float, default=8.0)
    p.add_argument("--max-tasks", type=int, default=None)
    p.add_argument("--min-interval", type=float, default=0.0, help="每次执行后的最小随机间隔（秒）")
    p.add_argument("--dry-run", action="store_true", help="只读：只登录/拉取任务并打印计划，不执行")
    p.add_argument("--fail-rate", type=float, default=0.2, help="mock 适配器失败概率")
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--log-level", default="INFO")
    p.add_argument("--log-file", default=None)

    # ---- pangguai 适配器参数（Cookie 登录态 + 私有接口）----
    g = p.add_argument_group("pangguai（胖乖生活真实账号）")
    g.add_argument("--cookie", default=os.environ.get("PG_COOKIE", ""), help="Cookie 串或含 Cookie/Authorization 头的文本")
    g.add_argument("--cookie-file", default=os.environ.get("PG_COOKIE_FILE", ""), help="Cookie 文本文件（默认找脚本同目录 pangguai_cookie.txt）")
    g.add_argument("--token", default=os.environ.get("PG_TOKEN", ""), help="直接指定 token（优先于 Cookie 内的 token）")
    g.add_argument("--oaid", default=os.environ.get("PG_OAID", ""), help="设备 OAID（deviceId 头，可空）")
    g.add_argument("--phone-brand", default=os.environ.get("PG_PHONE_BRAND", "Xiaomi"))
    g.add_argument("--app-version", default=os.environ.get("PG_APP_VERSION", "1.153.0"))
    g.add_argument("--app-build", type=int, default=int(os.environ.get("PG_APP_BUILD", "405")))
    g.add_argument("--legacy-sign", action="store_true", help="表单追加 _timestamp/_sign（旧版 SignInterceptor 方案）")
    g.add_argument("--api-base", default=os.environ.get("PG_API_BASE", ""), help="接口根地址，默认 https://userapi.qiekj.com/")
    g.add_argument("--timeout", type=float, default=15.0)
    g.add_argument("--no-signin", action="store_true", help="跳过每日签到")
    g.add_argument("--skip-tasks", action="store_true", help="只签到，不做任务")
    g.add_argument("--try-ad", action="store_true", help="对 637/638 激励视频任务尝试直接 getTaskReward")
    g.add_argument("--all-types", action="store_true", help="对未知/仅 App 类型任务也尝试 task/completed")
    g.add_argument("--list-by-oaid", action="store_true", help="task/list 使用 deviceId=<OAID> 而非 supportPosition=4")
    g.add_argument("--max-repeat", type=int, default=5, help="多频任务单次运行最多执行次数")
    g.add_argument("--request-interval", type=float, default=0.8, help="接口调用间隔（秒，带抖动）")
    g.add_argument("--check", action="store_true", help="只读巡检：校验 Cookie、列出任务/签到/当日统计")
    g.add_argument("--summary-out", default="", help="把最终 JSON 汇总写入该文件")
    return p


def _build_pangguai_adapter(args: argparse.Namespace):
    """构建 PangguaiClient + PangguaiAdapter；凭证缺失/无效时抛 RuntimeError。"""
    from pangguai_api import PangguaiClient, parse_credentials  # noqa: PLC0415

    cookie_text = args.cookie or ""
    cookie_file = args.cookie_file
    if not cookie_text and not cookie_file:
        default_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pangguai_cookie.txt")
        if os.path.exists(default_file):
            cookie_file = default_file
    if cookie_file:
        with open(cookie_file, "r", encoding="utf-8-sig") as fh:
            cookie_text = (cookie_text + "\n" + fh.read()).strip()

    creds = parse_credentials(cookie_text, args.token)
    if not creds.token and not creds.cookie_header:
        raise RuntimeError(
            "缺少胖乖生活 Cookie/token：用 --cookie '...'、--cookie-file 路径、环境变量 PG_COOKIE，"
            "或把 Cookie 放进脚本同目录 pangguai_cookie.txt"
        )
    logger.info(
        "pangguai credentials: token=%s cookie_keys=%s",
        mask_secret(creds.token),
        ",".join(creds.raw_keys) or "-",
    )
    client = PangguaiClient(
        token=creds.token,
        cookie_header=creds.cookie_header,
        oaid=args.oaid,
        phone_brand=args.phone_brand,
        app_version=args.app_version,
        app_build=args.app_build,
        base_url=args.api_base or "https://userapi.qiekj.com/",
        timeout=args.timeout,
        legacy_sign=args.legacy_sign,
        log_fn=lambda m: logger.warning("%s", m),
    )
    do_signin = (not args.no_signin) and (not args.check) and (not args.dry_run)
    adapter = PangguaiAdapter(
        client,
        do_signin=do_signin,
        try_ad=args.try_ad,
        all_types=args.all_types,
        list_by_oaid=args.list_by_oaid,
        max_repeat=args.max_repeat,
        request_interval=args.request_interval,
        log_fn=lambda m: logger.info("%s", m),
    )
    return adapter, client, creds


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args.log_level, args.log_file)

    actual_attempts = args.max_attempts if args.max_attempts is not None else (1 if args.adapter == "pangguai" else 3)

    if args.adapter == "mock":
        adapter: TaskAdapter = MockAdapter(seed=args.seed, fail_rate=args.fail_rate)
    elif args.adapter == "http":
        base = os.environ.get("POINTS_API_BASE", "")
        token = os.environ.get("POINTS_API_TOKEN", "")
        logger.info("http adapter base=%s token=%s", base, mask_secret(token))
        adapter = HttpTaskAdapter(base, token)
    else:
        try:
            adapter, _client, _creds = _build_pangguai_adapter(args)
        except Exception as exc:  # noqa: BLE001
            logger.error("pangguai init failed: %s", exc)
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 2
        if args.check:
            report = adapter.inspect()
            text = json.dumps(report, ensure_ascii=False, indent=2)
            print(text)
            if args.summary_out:
                _write_text(args.summary_out, text)
            return 0 if report.get("ok") else 3
        if args.skip_tasks:
            try:
                adapter.authenticate()
            except Exception as exc:  # noqa: BLE001
                logger.error("signin-only failed: %s", exc)
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
                return 1
            result = {"ok": not any(e.get("error") for e in (adapter.signin.get("errors") or [])), "mode": "signin_only", "adapter": adapter.summary()}
            text = json.dumps(result, ensure_ascii=False, indent=2)
            print(text)
            if args.summary_out:
                _write_text(args.summary_out, text)
            return 0 if result["ok"] else 1

    bucket = TokenBucket(rate=args.rate, capacity=args.burst)
    retry = RetryPolicy(
        max_attempts=actual_attempts,
        base_delay=args.base_delay,
        max_delay=args.max_delay,
    )
    runner = Runner(
        adapter=adapter,
        bucket=bucket,
        retry=retry,
        max_tasks=args.max_tasks,
        dry_run=args.dry_run,
        min_interval=args.min_interval,
    )

    try:
        stats = runner.run()
    except KeyboardInterrupt:
        logger.info("interrupted by user")
        return 130
    except Exception as exc:  # noqa: BLE001
        logger.exception("fatal error: %s", exc)
        if args.summary_out:
            _write_text(args.summary_out, json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1

    stats.setdefault("ok", not stats.get("failed"))
    logger.info("done stats=%s", json.dumps(stats, ensure_ascii=False))
    text = json.dumps(stats, ensure_ascii=False, indent=2)
    print(text)
    if args.summary_out:
        _write_text(args.summary_out, text)
    return 0 if stats.get("ok") else 1


def _write_text(path: str, text: str) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


if __name__ == "__main__":
    raise SystemExit(main())

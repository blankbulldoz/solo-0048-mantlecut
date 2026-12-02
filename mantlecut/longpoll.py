"""领取流程的可选等待方式（长轮询）。

不愿升级的代理仍然像以前一样直接 ``POST /agents/<slug>/<node>/pull``，
服务端立即返回领取件或空闲原因。愿意升级的代理在拉取时附上等待意愿
（JSON 体 ``{"wait_ms": 毫秒}``、``{"wait": true}``，或等价的查询参数 /
请求头）。当本次拉取没有可立即交付的领取件、且空闲原因属于可等待状态
时，请求会在服务端挂起，直到该端的适用目标发生变化、端被暂停，或等待
时限到达；醒来后复用 :func:`mantlecut.offers.pull` 的同一套判定与发件
逻辑，因此不会绕过领取、过期、幂等和撤回语义。

等待循环的每次复查都在独立的短事务中完成，挂起期间不持有数据库连接或
写锁，控制面的扩大、撤回、暂停等写入可以正常提交。
"""

import time
from dataclasses import dataclass

from . import offers, subscribers
from .errors import Rejected
from .waitbus import WaitHub

DEFAULT_WAIT_MS = 20_000
MIN_WAIT_MS = 100
MAX_WAIT_MS = 300_000
# 事件广播丢失时的持久状态复查节拍；服务端内部低频复查，对 SQLite 很轻。
TICK_SECONDS = 0.5

# 这些空闲结果表示“当前没有待应用件，但未来目标变化可能带来新件”，值得挂起。
WAITABLE_IDLE = {"no_target", "current", "rejected"}

_TRUE = {"1", "true", "yes", "on", "long", "wait"}
_FALSE = {"0", "false", "no", "off"}

_DURATION_KEYS = ("wait_ms", "wait-ms", "waitMs", "long_poll_ms", "long-poll-ms")
_FLAG_KEYS = ("wait", "long_poll", "long-poll", "longpoll")


@dataclass(frozen=True)
class WaitOptions:
    wait_ms: int


def _duration_ms(value, where: str) -> int:
    if isinstance(value, bool):
        raise Rejected("invalid_wait", "等待时长必须是整数毫秒", 400)
    if isinstance(value, int):
        ms = value
    elif isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        ms = int(value.strip())
    else:
        raise Rejected("invalid_wait", f"{where} 必须是整数毫秒", 400)
    if not MIN_WAIT_MS <= ms <= MAX_WAIT_MS:
        raise Rejected(
            "invalid_wait",
            f"等待时长须在 {MIN_WAIT_MS} 至 {MAX_WAIT_MS} 毫秒之间",
            400,
        )
    return ms


def _flag(value) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        # JSON 里的 1/0 常被当作布尔式开关；显式时长请使用 wait_ms。
        return value != 0
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _TRUE:
            return True
        if token in _FALSE:
            return False
    return None


def parse_wait(query, body, headers) -> WaitOptions | None:
    """从查询串、JSON 体和请求头解析等待意愿；未要求等待时返回 ``None``。"""
    query = query or {}
    body = body if isinstance(body, dict) else {}
    duration = None
    requested = False
    explicitly_off = False

    for key in _DURATION_KEYS:
        if key in query:
            duration = _duration_ms(query[key], key)
            requested = True
            break
    if duration is None:
        for key in _DURATION_KEYS:
            if key in body:
                duration = _duration_ms(body[key], key)
                requested = True
                break
    if duration is None and "wait_seconds" in body:
        seconds = body["wait_seconds"]
        if isinstance(seconds, bool) or not isinstance(seconds, int) or not 1 <= seconds <= 300:
            raise Rejected("invalid_wait", "wait_seconds 必须是 1 至 300 的整数秒", 400)
        duration = seconds * 1000
        requested = True
    if duration is None and "wait_seconds" in query:
        raw = query["wait_seconds"]
        if not (isinstance(raw, str) and raw.strip().isascii() and raw.strip().isdigit()):
            raise Rejected("invalid_wait", "wait_seconds 必须是整数秒", 400)
        seconds = int(raw.strip())
        if not 1 <= seconds <= 300:
            raise Rejected("invalid_wait", "wait_seconds 须在 1 至 300 秒之间", 400)
        duration = seconds * 1000
        requested = True

    for key in _FLAG_KEYS:
        if key in body:
            flag = _flag(body[key])
            if flag is True:
                requested = True
            elif flag is False:
                explicitly_off = True
        if key in query:
            raw = query[key]
            flag = _flag(raw)
            if flag is None and isinstance(raw, str) and raw.strip().isascii() and raw.strip().isdigit():
                # 查询串里的裸数字按毫秒时长理解（?wait=20000）。
                duration = _duration_ms(raw, key)
                requested = True
                break
            if flag is True:
                requested = True
            elif flag is False:
                explicitly_off = True

    header_ms = headers.get("X-Wait-Ms") if headers is not None else None
    if header_ms is not None and duration is None:
        duration = _duration_ms(header_ms, "X-Wait-Ms")
        requested = True
    header_flag = headers.get("X-Long-Poll") if headers is not None else None
    if header_flag is not None:
        flag = _flag(header_flag)
        if flag is True:
            requested = True
        elif flag is False:
            explicitly_off = True

    if duration is not None:
        return WaitOptions(wait_ms=duration)
    if requested and not explicitly_off:
        return WaitOptions(wait_ms=DEFAULT_WAIT_MS)
    return None


def _attempt(storage, subscriber, ttl_ms):
    """在独立写事务中跑一次现有领取判定。

    订阅端的暂停状态可能在等待期间被控制面改变，因此每次复查都重新读取
    端记录；标签与协议代际自登记起固定，鉴权仍以等待开始时的凭据为准。
    """
    with storage.transaction(write=True) as (db, now):
        fresh = subscribers.get(db, subscriber["slug"], subscriber["node"])
        return offers.pull(db, now, fresh, ttl_ms)


def _signature(reply):
    if reply.get("kind") == "offer":
        return ("offer", reply.get("seq"))
    return ("idle", reply.get("reason"), reply.get("release"))


def wait_pull(storage, hub: WaitHub, subscriber, ttl_ms: int, options: WaitOptions, *,
              monotonic=time.monotonic):
    """挂起等待目标变化并在结束时返回与普通拉取同形的回复。"""
    slug = subscriber["slug"]
    deadline = monotonic() + options.wait_ms / 1000.0

    reply = _attempt(storage, subscriber, ttl_ms)
    if reply.get("kind") == "offer" or reply.get("reason") not in WAITABLE_IDLE:
        # 已有可交付件，或端被暂停等不应等待的状态：立即按现有流程返回。
        return reply

    baseline = _signature(reply)
    seen_version = hub.version(slug)
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            return _attempt(storage, subscriber, ttl_ms)
        # 版本守卫的条件等待：发布与等待之间不会丢唤醒；节拍超时仅作兜底。
        hub.wait_changed(slug, min(TICK_SECONDS, remaining), seen_version)
        seen_version = hub.version(slug)
        reply = _attempt(storage, subscriber, ttl_ms)
        if reply.get("kind") == "offer":
            return reply
        if reply.get("reason") not in WAITABLE_IDLE:
            # 例如等待期间端被暂停：把当前空闲结论及时交还给代理。
            return reply
        if _signature(reply) != baseline:
            # 目标身份或空闲结论已变化（例如新目标其实已被其他通道签收）。
            return reply
        # 仍是同一个可等待空闲：更新游标后继续挂起。

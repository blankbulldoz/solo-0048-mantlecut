"""只读实例客户端。

只发起 GET 请求，不发送任何写入凭据或请求体。网络不可达、超时和业务
错误都归一为带 ``error`` 的结果，由上层决定降级到快照还是标记无证据。
"""

import json
import socket
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from ..errors import Rejected

CONNECT_TIMEOUT_S = 2.5
READ_TIMEOUT_S = 4.0


class InstanceError(Exception):
    """实例无法提供新鲜证据（离线、超时或返回错误）。"""

    def __init__(self, code, message, *, status=None):
        super().__init__(message)
        self.code = code
        self.status = status


def fetch_json(url):
    request = Request(url, method="GET", headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=READ_TIMEOUT_S) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            raw = response.read().decode(charset)
    except HTTPError as exc:
        detail = ""
        try:
            payload = json.loads(exc.read().decode("utf-8"))
            detail = payload.get("message", "")
        except (ValueError, UnicodeError):
            pass
        raise InstanceError("instance_http_error",
                            f"实例返回 HTTP {exc.code}" + (f"：{detail}" if detail else ""),
                            status=exc.code) from exc
    except (URLError, TimeoutError, socket.timeout, ConnectionError, OSError) as exc:
        reason = exc.reason if isinstance(exc, URLError) else exc
        raise InstanceError("instance_unreachable", f"实例不可达：{reason}") from exc
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise InstanceError("instance_bad_payload", "实例返回的内容不是合法 JSON") from exc


def require_channel(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("channel"), dict):
        raise InstanceError("instance_bad_payload", "实例返回缺少配置线信息")
    return payload


def get_overview(instance):
    return require_channel(fetch_json(instance.api()))


def get_revision(instance, revision_id):
    payload = fetch_json(instance.api("revisions", str(revision_id)))
    required = {"id", "title", "generation", "signature", "base", "layers"}
    if not isinstance(payload, dict) or not required <= set(payload):
        raise InstanceError("instance_bad_payload", "版本应答字段不完整")
    return payload


def get_preview(instance, revision_id, node):
    query = urlencode({"node": node})
    return fetch_json(instance.api("revisions", str(revision_id), "preview") + "?" + query)


def get_subscriber(instance, node):
    return fetch_json(instance.api("subscribers", node))


def get_release(instance, release_id):
    return fetch_json(instance.api("releases", str(release_id)))


def checked_number(value, label):
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        raise Rejected("invalid_number", f"{label}须为有效的正整数", 400)
    number = int(value)
    if not 1 <= number <= 2**63 - 1:
        raise Rejected("invalid_number", f"{label}须为有效的正整数", 400)
    return number

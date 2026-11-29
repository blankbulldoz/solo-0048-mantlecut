"""层签代理接口的最小 HTTP 客户端。

只使用标准库，针对回环地址的层签服务。封装领取与回执两个端点，
并把 HTTP 层失败（连接不上、超时、5xx）与业务拒绝（4xx 带 error 体）区分开。
"""

import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class TransportError(RuntimeError):
    """传输层失败：进程重启后应当重试，不能当作业务终局。"""


class BusinessReject(RuntimeError):
    """服务端业务拒绝（4xx），携带结构化错误码。"""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class Client:
    def __init__(self, base_url: str, slug: str, node: str, key: str, timeout: float = 6.0):
        self.base_url = base_url.rstrip("/")
        self.slug = slug
        self.node = node
        self.key = key
        self.timeout = timeout

    def _post(self, path: str, payload: dict) -> dict:
        data = json.dumps(payload).encode("utf-8")
        request = Request(
            self.base_url + path,
            data=data,
            headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8")
                return json.loads(body)
        except HTTPError as exc:
            with exc:
                body = exc.read().decode("utf-8")
            try:
                detail = json.loads(body)
            except ValueError:
                detail = {}
            raise BusinessReject(exc.code, detail.get("error", "unknown"), detail.get("message", body)) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise TransportError(f"无法到达层签服务 {path}: {exc}") from exc

    def pull(self) -> dict:
        return self._post(f"/agents/{self.slug}/{self.node}/pull", {})

    def receipt(self, seq: int, sha256: str, result: str, reason: str | None = None) -> dict:
        payload = {"seq": seq, "sha256": sha256, "result": result}
        if reason is not None:
            payload["reason"] = reason
        return self._post(f"/agents/{self.slug}/{self.node}/receipts", payload)

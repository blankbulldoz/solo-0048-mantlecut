"""联合审阅台 HTTP 入口。

与主服务一样仅监听回环地址，且只暴露 GET：没有任何写入路由、表单或
代理密钥。注册簿和缓存路径由启动参数固定。
"""

import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ..errors import Rejected
from ..http_input import request_target
from . import client, console, registry
from .evidence import EvidenceCache


class FederationServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, instances, cache_path):
        self.instances = instances
        self.cache = EvidenceCache(cache_path)
        self.clock = lambda: time.time_ns() // 1_000_000
        self.hosts = set()
        super().__init__(("127.0.0.1", port), FederationHandler)
        self.hosts = {f"127.0.0.1:{self.server_port}", f"localhost:{self.server_port}"}


class FederationHandler(BaseHTTPRequestHandler):
    server_version = "Mantlecut-Federation"
    sys_version = ""
    timeout = 12

    def _send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, value, code=200):
        data = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._send(code, data, "application/json; charset=utf-8")

    def _html(self, value, code=200):
        self._send(code, value.encode("utf-8"), "text/html; charset=utf-8")

    def do_GET(self):
        try:
            hosts = self.headers.get_all("Host", [])
            if len(hosts) != 1 or hosts[0] not in self.server.hosts:
                raise Rejected("invalid_host", "请通过本机地址访问联合审阅台", 403)
            path, query = request_target(self.path)
            if path == ["health"]:
                return self._json({"status": "ready", "instances": len(self.server.instances)})
            if path == ["assets", "federation.css"]:
                css = Path(__file__).with_name("static") / "federation.css"
                return self._send(200, css.read_bytes(), "text/css; charset=utf-8")
            if path and path[0] == "api":
                return self._handle_api(path[1:], query)
            return self._handle_page(path, query)
        except Rejected as exc:
            if self.path.startswith(("/api/", "/health")):
                return self._json({"error": exc.code, "message": str(exc)}, exc.status)
            from .pages import error_page
            return self._html(error_page(str(exc)), exc.status)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
            return None
        except Exception as exc:  # 审阅台自身故障不影响被审实例
            if self.path.startswith(("/api/", "/health")):
                return self._json({"error": "review_failed", "message": f"联合审阅失败：{exc}"}, 500)
            from .pages import error_page
            return self._html(error_page(f"联合审阅失败：{exc}"), 500)

    def _now(self):
        return self.server.clock()

    def _handle_api(self, path, query):
        server = self.server
        match path:
            case ["instances"]:
                return self._json(console.review_index(server.instances, server.cache, self._now()))
            case ["revisions", value]:
                revision_id = client.checked_number(value, "版本号")
                return self._json(console.review_revision(server.instances, revision_id,
                                                          server.cache, self._now()))
            case ["revisions", value, "trace"]:
                revision_id = client.checked_number(value, "版本号")
                node = query.get("node", "")
                if not node or len(node) > 48:
                    raise Rejected("invalid_node", "查询参数 node 须指定样本端", 400)
                return self._json(console.trace_sample(server.instances, revision_id, node,
                                                       server.cache, self._now()))
            case _:
                raise Rejected("not_found", "未找到接口", 404)

    def _handle_page(self, path, query):
        from . import pages
        server = self.server
        match path:
            case []:
                model = console.review_index(server.instances, server.cache, self._now())
                return self._html(pages.index_page(model))
            case ["revisions", value]:
                revision_id = client.checked_number(value, "版本号")
                model = console.review_revision(server.instances, revision_id,
                                                server.cache, self._now())
                return self._html(pages.revision_page(model))
            case ["revisions", value, "trace"]:
                revision_id = client.checked_number(value, "版本号")
                node = query.get("node", "")
                if not node or len(node) > 48:
                    raise Rejected("invalid_node", "查询参数 node 须指定样本端", 400)
                model = console.trace_sample(server.instances, revision_id, node,
                                             server.cache, self._now())
                return self._html(pages.trace_page(model))
            case _:
                raise Rejected("not_found", "未找到页面", 404)

    def do_POST(self):
        self.send_response(405)
        self.send_header("Allow", "GET")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_):
        pass


def serve_forever(port, registry_path, cache_path):
    instances = registry.load_path(registry_path)
    server = FederationServer(port, instances, Path(cache_path))
    return server

"""启动只读联合审阅台。

示例：
    python3 -m mantlecut.federation --registry .mantlecut/federation.json --port 8810

注册簿为 JSON，列出测试与预发布实例的回环基地址和各自配置线 ID，例如：

    {"instances": [
      {"name": "testing",    "base_url": "http://127.0.0.1:8794", "slug": "carbon-ridge"},
      {"name": "prerelease", "base_url": "http://127.0.0.1:8795", "slug": "carbon-ridge"}
    ]}
"""

import argparse
from pathlib import Path

from .registry import DEFAULT_PATH
from .server import serve_forever


def main():
    parser = argparse.ArgumentParser(description="启动层签只读联合审阅台")
    parser.add_argument("--port", type=int, default=8810, help="本机 HTTP 端口")
    parser.add_argument("--registry", type=Path, default=DEFAULT_PATH, help="实例注册簿 JSON 路径")
    parser.add_argument("--cache", type=Path, default=Path(".mantlecut/federation-cache.sqlite3"),
                        help="审阅台本地证据快照缓存（与被审实例独立）")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("端口必须介于 0 和 65535")
    server = serve_forever(args.port, args.registry, args.cache)
    print(f"层签联合审阅台运行于 http://127.0.0.1:{server.server_port}（只读）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

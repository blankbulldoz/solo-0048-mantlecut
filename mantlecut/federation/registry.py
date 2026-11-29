"""实例注册簿。

注册簿只描述只读入口：每个实例一个名称、一个本机回环基地址和一条配置线 ID。
测试与预发布实例可以使用相似的配置线名，注册簿不做同名归并，逐实例独立列出。
"""

import ipaddress
import json
from pathlib import Path
from urllib.parse import urlsplit

from ..errors import Rejected

DEFAULT_PATH = Path(".mantlecut/federation.json")
# 与主服务一致，联合审阅只面向受信本机环境。
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}


class Instance:
    def __init__(self, name, base_url, slug, *, title=""):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.slug = slug
        self.title = title

    def api(self, *parts):
        return self.base_url + "/api/channels/" + self.slug + "".join("/" + part for part in parts)

    def origin_url(self, *parts):
        """沿原环境查证用的页面地址。"""
        return self.base_url + "/lines/" + self.slug + "".join("/" + part for part in parts)

    def as_dict(self):
        return {"name": self.name, "base_url": self.base_url, "slug": self.slug, "title": self.title}


def _validate_base_url(raw):
    if not isinstance(raw, str) or not raw:
        raise Rejected("invalid_registry", "实例 base_url 须为非空字符串")
    try:
        url = urlsplit(raw)
    except ValueError as exc:
        raise Rejected("invalid_registry", "实例基地址无法解析") from exc
    if url.scheme != "http" or not url.hostname or not url.port:
        raise Rejected("invalid_registry", "实例基地址须为带端口的 http:// 本机地址")
    host = url.hostname.strip("[]").lower()
    if host not in ALLOWED_HOSTS:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            raise Rejected("invalid_registry", "联合审阅只允许本机回环实例") from None
        if not ipaddress.ip_address(host).is_loopback:
            raise Rejected("invalid_registry", "联合审阅只允许本机回环实例")
    if url.query or url.fragment:
        raise Rejected("invalid_registry", "实例基地址不应包含查询参数或片段")
    return f"http://{url.netloc}"


def load(raw):
    """解析注册簿 JSON 文本（dict 或实例列表均可）。"""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise Rejected("invalid_registry", "注册簿不是合法 JSON") from exc
    if isinstance(data, dict):
        data = data.get("instances")
    if not isinstance(data, list) or not data:
        raise Rejected("invalid_registry", "注册簿须包含至少一个实例")
    instances, names = [], set()
    for item in data:
        if not isinstance(item, dict) or set(item) - {"name", "base_url", "slug", "title"}:
            raise Rejected("invalid_registry", "实例条目字段应为 name、base_url、slug、title")
        name = item.get("name")
        slug = item.get("slug")
        if not isinstance(name, str) or not name.strip() or len(name) > 40:
            raise Rejected("invalid_registry", "实例名称须为 1 至 40 字符的字符串")
        if not isinstance(slug, str) or not slug.strip():
            raise Rejected("invalid_registry", "实例缺少配置线 ID")
        if name in names:
            raise Rejected("invalid_registry", f"实例名称重复：{name}")
        names.add(name)
        base_url = _validate_base_url(item["base_url"])
        instances.append(Instance(name.strip(), base_url, slug.strip(),
                                  title=item.get("title") if isinstance(item.get("title"), str) else ""))
    return instances


def load_path(path):
    target = Path(path)
    if not target.exists():
        raise Rejected("invalid_registry", f"注册簿不存在：{target}", 404)
    return load(target.read_text(encoding="utf-8"))

"""跨实例只读联合审阅。

本包只通过各实例既有的只读 GET 接口取数，不持有任何写入凭据。
- ``registry``：解析和校验实例注册簿
- ``client``：带超时和本机地址约束的只读 JSON 客户端
- ``evidence``：新鲜证据、旧快照、无证据三态分级
- ``console``：联合聚合与逐端配置溯源
"""

from .evidence import FRESH, STALE, UNVERIFIED, classify

__all__ = ["FRESH", "STALE", "UNVERIFIED", "classify"]

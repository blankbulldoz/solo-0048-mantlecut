"""r051 旧端回单取证诊断样本（层签 Mantlecut 配套）。

入口：

- ``python3 -m forensics.cli run``     一键重建临时样本并跑全部自证检查
- ``python3 -m forensics.cli build``    在仓库内生成可复查的样本库与证据包
- ``python3 -m forensics.cli diagnose`` 用 ``brief.json`` 的同一份简讯做一轮诊断

取证说明见 ``forensics/README.md``。
"""

__all__ = ["case", "builder", "engine", "cli"]

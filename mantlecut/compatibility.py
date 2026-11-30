"""「这份配置对这个端能不能用」的内部统一契约。

预览、封存、登记和领件四条线原本各自拼接 ``rules.resolve`` 与
``wire.encode``，本模块把这条判断收拢为唯一入口，调用方仍自行决定要检查
哪些版本和代理：

- :func:`effective_value`：只做叠层合成与规范值校验，与协议代际无关。
  新增字段形状、取值范围或跨字段约束时，应放到 ``contract`` / ``rules``，
  这里自动覆盖，调用顺序保持不变。
- :func:`expressible`：在有效值之上判断某一协议代际能否编码。新增协议或
  某代际的表达限制时，只改 ``wire.encode``，这里委托给它并保持同样的错误
  代码与顺序。
- :func:`evaluate`：按先有效值、后可编码性的顺序回答完整问题。两条检查的
  错误代码、消息和先后顺序与重构前完全一致，因此封存的字节、HTTP 成功结果
  和第一处失败都不变。
- :func:`compile`：在 :func:`evaluate` 之上产出确定的 UTF-8 制品字节，供
  登记核对与实际领件共用，保证「检查通过的」和「真正发出的」是同一套规则。
"""

from .rules import resolve
from .wire import encode


def effective_value(base, layers, tags):
    """合成叠层并校验规范值，返回（有效配置，命中叠层顺序）。

    校验失败时抛出 :class:`Rejected`，错误代码由 ``rules`` / ``contract``
    决定；这一层不感知协议代际。
    """
    return resolve(base, layers, tags)


def expressible(value, protocol):
    """判断一份有效配置能否被指定协议代际编码。

    成功返回确定的 UTF-8 字节，失败按 ``wire.encode`` 的原顺序抛出
    :class:`Rejected`（如旧代际的压缩或精度限制）。
    """
    return encode(value, protocol)


def evaluate(base, layers, tags, protocol):
    """完整兼容判断：先规范值，再协议可表达性。"""
    value, matched = effective_value(base, layers, tags)
    payload = expressible(value, protocol)
    return value, matched, payload


def compile(base, layers, tags, protocol):
    """兼容判断通过后返回（有效值，命中叠层，制品字节）。

    与 :func:`evaluate` 同一路径，确保预检查询与真实发件对同一端、同一版本
    使用完全一致的规则和字节。
    """
    return evaluate(base, layers, tags, protocol)


__all__ = ["effective_value", "expressible", "evaluate", "compile"]

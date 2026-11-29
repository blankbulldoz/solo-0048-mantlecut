"""标签换代的纯函数影响分析。

旧登记标签使用 ``site``，新规则与新登记使用 ``region``。本模块不触碰数据库，
只对「某一叠层集合」和「某一组端标签」做两套命中试算，产出逐叠层、逐端的
差异证据，供控制台、API 和换代批次共用。所有结果可由输入完全复算。

判定口径（与 :mod:`mantlecut.rules` 的匹配语义一致）：

* ``site`` 视图：只读取端标签里的 ``site`` 键，模拟换代前的旧规则世界。
* ``region`` 视图：只读取端标签里的 ``region`` 键，模拟换代后的新规则世界。
* 同端同时带 ``site`` 与 ``region`` 且取值不同即为「冲突标签」，两套视图
  可能选出不同命中，差异会逐端标注，不由工具静默合并。
"""

OLD_KEY = "site"
NEW_KEY = "region"


def projected_tags(tags, key):
    """返回端标签在单一标签语言下的视图，保留与换代键无关的其它标签。"""
    view = {name: value for name, value in tags.items() if name not in (OLD_KEY, NEW_KEY)}
    if key in tags:
        view[key] = tags[key]
    return view


def selector_language(selector):
    """叠层条件使用哪种标签语言；与换代键无关的条件返回 ``mixed`` 之外的判定。"""
    uses_old = OLD_KEY in selector
    uses_new = NEW_KEY in selector
    if uses_old and uses_new:
        return "both"
    if uses_new:
        return NEW_KEY
    if uses_old:
        return OLD_KEY
    return "other"


def _matches(selector, tags):
    return all(tags.get(name) == value for name, value in selector.items())


def matched_layers(layers, tags):
    """按叠层优先顺序返回命中的叠层 ID（与 rules.resolve 的遍历顺序一致）。"""
    ordered = sorted(layers, key=lambda layer: layer["priority"])
    return [layer["id"] for layer in ordered if _matches(layer["when"], tags)]


def conflicted_endpoints(endpoints):
    """同时登记两个换代键且取值不一致的端。"""
    result = []
    for endpoint in endpoints:
        tags = endpoint["tags"]
        if OLD_KEY in tags and NEW_KEY in tags and tags[OLD_KEY] != tags[NEW_KEY]:
            result.append({
                "node": endpoint["node"],
                OLD_KEY: tags[OLD_KEY],
                NEW_KEY: tags[NEW_KEY],
            })
    return result


def analyze(layers, endpoints):
    """对全部叠层和端做换代前后两套命中试算。

    返回结构：

    * ``layers``：每个引用换代键的叠层，及其在两套视图下分别命中哪些端。
    * ``endpoints``：每个端在两套视图下的命中清单、是否改变命中、冲突标记。
    * ``conflicts``：携带不一致双标签的端清单。
    * ``changed_endpoints`` / ``changed_layers``：便于批次切分的摘要。
    """
    layer_rows = []
    for layer in sorted(layers, key=lambda item: item["priority"]):
        language = selector_language(layer["when"])
        if language == "other":
            continue
        old_hits, new_hits = [], []
        for endpoint in endpoints:
            if _matches(layer["when"], projected_tags(endpoint["tags"], OLD_KEY)):
                old_hits.append(endpoint["node"])
            if _matches(layer["when"], projected_tags(endpoint["tags"], NEW_KEY)):
                new_hits.append(endpoint["node"])
        layer_rows.append({
            "id": layer["id"],
            "priority": layer["priority"],
            "when": layer["when"],
            "language": language,
            "old_hits": old_hits,
            "new_hits": new_hits,
            "hit_changes": sorted(set(new_hits) ^ set(old_hits)),
        })

    conflicts = {item["node"]: item for item in conflicted_endpoints(endpoints)}
    endpoint_rows = []
    for endpoint in sorted(endpoints, key=lambda item: item["node"]):
        tags = endpoint["tags"]
        old_view = projected_tags(tags, OLD_KEY)
        new_view = projected_tags(tags, NEW_KEY)
        old_matched = matched_layers(layers, old_view)
        new_matched = matched_layers(layers, new_view)
        endpoint_rows.append({
            "node": endpoint["node"],
            "wire": endpoint.get("wire"),
            "tags": tags,
            "old_language_hits": old_matched,
            "new_language_hits": new_matched,
            "hit_changed": old_matched != new_matched,
            "conflict": conflicts.get(endpoint["node"]),
        })

    changed_endpoints = [row["node"] for row in endpoint_rows if row["hit_changed"]]
    changed_layers = [row["id"] for row in layer_rows if row["hit_changes"]]
    return {
        "old_key": OLD_KEY,
        "new_key": NEW_KEY,
        "layers": layer_rows,
        "endpoints": endpoint_rows,
        "conflicts": list(conflicts.values()),
        "changed_endpoints": changed_endpoints,
        "changed_layers": changed_layers,
    }


def translate_selector(selector, *, old_key=OLD_KEY, new_key=NEW_KEY):
    """把单个叠层条件里的旧键改写为新键，非换代键保持不变。"""
    translated = {}
    for key, value in selector.items():
        translated[new_key if key == old_key else key] = value
    return translated


def translate_layers(layers):
    """整组叠层换代：仅替换选择器中的旧标签键，patch 与优先序原样保留。"""
    return [
        {**layer, "when": translate_selector(layer["when"])}
        for layer in layers
    ]

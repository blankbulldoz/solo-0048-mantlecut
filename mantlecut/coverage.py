from .errors import Rejected, conflict
from .inputs import identifier, integer

KEYS = ("site", "wire")


def normalize(value):
    """规范化试发覆盖要求：每条要求指定站点标签和/或协议代际。"""
    if value is None:
        return []
    if not isinstance(value, list) or not value or len(value) > 16:
        raise Rejected("invalid_coverage", "覆盖要求使用 1 至 16 条要求的 JSON 数组")
    requirements = []
    seen = set()
    for item in value:
        if not isinstance(item, dict) or not set(item) <= set(KEYS):
            raise Rejected("invalid_coverage", "每条覆盖要求只能包含 site 和 wire")
        site = item.get("site")
        wire = item.get("wire")
        if site is None and wire is None:
            raise Rejected("invalid_coverage", "覆盖要求至少指定站点或协议代际")
        if site is not None:
            site = identifier(site, "站点")
        if wire is not None:
            wire = integer(wire, 1, 2, "协议代际")
        key = (site, wire)
        if key in seen:
            raise Rejected("duplicate_coverage", "覆盖要求不得重复")
        seen.add(key)
        requirements.append({"site": site, "wire": wire})
    return requirements


def matches(requirement, endpoint):
    if requirement["site"] is not None and endpoint["tags"].get("site") != requirement["site"]:
        return False
    if requirement["wire"] is not None and endpoint["wire"] != requirement["wire"]:
        return False
    return True


def describe(requirement):
    parts = []
    if requirement["site"] is not None:
        parts.append(f"站点 {requirement['site']}")
    if requirement["wire"] is not None:
        parts.append(f"协议 v{requirement['wire']}")
    return "／".join(parts)


def explain(requirements, endpoint):
    """返回该席位满足的覆盖要求（按下标），用于复核冻结名单。"""
    return [index for index, requirement in enumerate(requirements) if matches(requirement, endpoint)]


def assert_satisfiable(requirements, endpoints, budget):
    """在真正启动前说明覆盖冲突，不写入任何状态。"""
    required = []
    unmatched = []
    for index, requirement in enumerate(requirements):
        picked = next((endpoint["node"] for endpoint in endpoints if matches(requirement, endpoint)), None)
        if picked is None:
            unmatched.append(describe(requirement))
        elif picked not in required:
            required.append(picked)
    if unmatched:
        raise conflict("coverage_unmatched", "当前启用端无法覆盖：" + "、".join(unmatched))
    if len(required) > budget:
        raise conflict(
            "coverage_budget",
            f"试发席位仅 {budget} 个，覆盖要求至少需要 {len(required)} 个不同订阅端：{'、'.join(required)}",
        )
    return required

"""配置合成与下发的交叉验证。

同一份样本（基底 + 叠层 + 订阅端）依次复放到这些验证入口：

- fixture    样本自洽：字面预期与规格参照实现（tests.reference）一致；
- synthesis  规则合成：rules.normalize + rules.resolve 的有效值与命中清单；
- encoding   协议编码：wire.compile_for 的字节与摘要；
- preflight  封存预检：revisions.preflight 的按端失败与封存阻断；
- claim      实际领取：offers.pull 下发的制品字节或最小失败。

预期值不来自产品代码：有效值与协议字节是样本里的字面值，摘要由字面值
经标准库 hashlib 现算，参照实现只依据 PROJECT_SPEC.md 的文字约定。

用法：
    python3 -m tests                     全部样本 × 全部入口
    python3 -m tests <样本> [入口]       复放一个失败样本到指定验证入口
    python3 -m tests --list              列出样本
"""

import argparse
import base64
import hashlib
import json
import sys
import tempfile
from pathlib import Path

from mantlecut import channels, offers, revisions, rollout, rules, subscribers, wire
from mantlecut.errors import Rejected
from mantlecut.storage import Storage

from . import reference

NOW = 1760000000000
TTL_MS = 45000
SLUG = "xcheck-line"
CASES_DIR = Path(__file__).with_name("cases")
MISSING = object()


def _fmt(value):
    if value is MISSING:
        return "<无>"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


class Mismatch:
    """一处最小失败：样本、入口、端、方面、预期与实际。"""

    def __init__(self, case_id, entry, node, aspect, expected, actual):
        self.case_id, self.entry, self.node = case_id, entry, node
        self.aspect, self.expected, self.actual = aspect, expected, actual

    def render(self):
        node = f" node={self.node}" if self.node else ""
        return (f"失败 case={self.case_id} entry={self.entry}{node} aspect={self.aspect}\n"
                f"  预期: {_fmt(self.expected)}\n  实际: {_fmt(self.actual)}")


def _diff(expected, actual, path=""):
    """递归求最小差异，产出 (方面路径, 预期, 实际)。"""
    if isinstance(expected, dict) and isinstance(actual, dict):
        pairs = []
        for key in sorted(set(expected) | set(actual)):
            pairs += _diff(expected.get(key, MISSING), actual.get(key, MISSING),
                           f"{path}.{key}" if path else str(key))
        return pairs
    return [] if expected == actual else [(path, expected, actual)]


def check_endpoint(case_id, entry, node, expect, outcome):
    """对照字面预期检查单端点结果，只保留该入口负责的方面。"""
    wanted = {}
    if "effective" in expect and entry in ("fixture", "synthesis"):
        wanted["matched"] = expect["matched"]
        wanted["effective"] = expect["effective"]
    if "error" in expect and ("effective" not in expect or entry != "synthesis"):
        wanted["error"] = expect["error"]
    if "error" not in expect and entry in ("fixture", "encoding", "claim"):
        wanted["payload_text"] = expect["payload"]
        if entry != "fixture":
            wanted["sha256"] = hashlib.sha256(expect["payload"].encode("utf-8")).hexdigest()
    if "error" in wanted or "error" in outcome:
        if outcome.get("error", MISSING) != wanted.get("error", MISSING):
            return [Mismatch(case_id, entry, node, "error",
                             wanted.get("error", MISSING), outcome.get("error", MISSING))]
        wanted.pop("error", None)
    projected = {key: outcome.get(key, MISSING) for key in wanted}
    return [Mismatch(case_id, entry, node, aspect, e, a)
            for aspect, e, a in _diff(wanted, projected)]


def check_preflight(case, outcome):
    """预检入口：按端失败集合与封存阻断须与字面预期一致。"""
    case_id = case["id"]
    mismatches = []
    expected_failures = {ep["node"]: ep["expect"]["error"]
                         for ep in case["endpoints"] if "error" in ep["expect"]}
    actual_failures = outcome["failures"]
    for node in sorted(set(expected_failures) | set(actual_failures), key=lambda n: (n is None, n)):
        expected, actual = expected_failures.get(node, MISSING), actual_failures.get(node, MISSING)
        if expected != actual:
            mismatches.append(Mismatch(case_id, "preflight", node, "error", expected, actual))
    if outcome["checked"] != len(case["endpoints"]):
        mismatches.append(Mismatch(case_id, "preflight", None, "checked",
                                   len(case["endpoints"]), outcome["checked"]))
    expected_seal = "compatibility_blocked" if expected_failures else "封存通过"
    actual_seal = outcome["seal_error"] or "封存通过"
    if actual_seal != expected_seal:
        mismatches.append(Mismatch(case_id, "preflight", None, "seal", expected_seal, actual_seal))
    return mismatches


def force_release(db, now, slug, revision_id, nodes):
    """绕过封存门放行不可封存草稿：模拟配置进入投递路径，验证实际领取入口的防御一致性。"""
    release_id = db.execute(
        "INSERT INTO releases(slug, revision, fraction, stage, started_ms) VALUES (?, ?, 100, 'trial', ?)",
        (slug, revision_id, now),
    ).lastrowid
    for rank, node in enumerate(sorted(nodes), 1):
        db.execute("INSERT INTO seats(release, slug, node, rank, trial) VALUES (?, ?, ?, ?, 1)",
                   (release_id, slug, node, rank))
    return release_id


class CaseState:
    """单个样本的真实 SQLite 状态：配置线、订阅端、草稿与（封存或绕行的）发布。"""

    def __init__(self, case):
        self.case = case
        self._tmp = None
        self.storage = None
        self.preflight_report = None
        self.seal_error = None

    def build(self):
        if self.storage is not None:
            return
        self._tmp = tempfile.TemporaryDirectory(prefix="mantlecut-xcheck-")
        self.storage = Storage(Path(self._tmp.name) / "state.sqlite3", clock=lambda: NOW)
        with self.storage.transaction(write=True) as (db, now):
            channels.create(db, now, SLUG, "交叉验证配置线")
            for ep in self.case["endpoints"]:
                subscribers.register(db, now, SLUG, ep["node"], ep["tags"], ep["wire"],
                                     demo_key=f"xcheck-key-{ep['node']}")
            revision = revisions.create(db, now, SLUG, self.case["title"],
                                        self.case["base"], self.case["layers"])
            self.preflight_report = revisions.preflight(db, revision)
            try:
                revisions.seal(db, now, SLUG, revision["id"], revision["generation"])
            except Rejected as exc:
                self.seal_error = exc.code
            if self.seal_error is None:
                rollout.start(db, now, SLUG, revision["id"], 100)
            else:
                force_release(db, now, SLUG, revision["id"],
                              [ep["node"] for ep in self.case["endpoints"]])

    def close(self):
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None
            self.storage = None


def entry_fixture(case, _state):
    return {ep["node"]: reference.run(case["base"], case["layers"], ep["tags"], ep["wire"])
            for ep in case["endpoints"]}


def entry_synthesis(case, _state):
    base, layers = rules.normalize(case["base"], case["layers"])
    outcomes = {}
    for ep in case["endpoints"]:
        try:
            value, matched = rules.resolve(base, layers, ep["tags"])
        except Rejected as exc:
            outcomes[ep["node"]] = {"error": exc.code}
        else:
            outcomes[ep["node"]] = {"matched": matched, "effective": value}
    return outcomes


def entry_encoding(case, _state):
    base, layers = rules.normalize(case["base"], case["layers"])
    outcomes = {}
    for ep in case["endpoints"]:
        try:
            _, _, payload = wire.compile_for(base, layers, ep["tags"], ep["wire"])
        except Rejected as exc:
            outcomes[ep["node"]] = {"error": exc.code}
        else:
            outcomes[ep["node"]] = {"payload_text": payload.decode("utf-8"),
                                    "sha256": wire.digest(payload)}
    return outcomes


def entry_preflight(_case, state):
    state.build()
    report = state.preflight_report
    return {"checked": report["checked"],
            "failures": {failure["node"]: failure["error"] for failure in report["failures"]},
            "seal_error": state.seal_error}


def entry_claim(case, state):
    state.build()
    outcomes = {}
    for ep in case["endpoints"]:
        try:
            with state.storage.transaction(write=True) as (db, now):
                subscriber = subscribers.get(db, SLUG, ep["node"])
                envelope = offers.pull(db, now, subscriber, TTL_MS)
        except Rejected as exc:
            outcomes[ep["node"]] = {"error": exc.code}
        else:
            raw = base64.b64decode(envelope["body_b64"], validate=True)
            outcomes[ep["node"]] = {"payload_text": raw.decode("utf-8"),
                                    "sha256": envelope["sha256"]}
    return outcomes


ENTRIES = {
    "fixture": entry_fixture,
    "synthesis": entry_synthesis,
    "encoding": entry_encoding,
    "preflight": entry_preflight,
    "claim": entry_claim,
}


def run_case(case, entries):
    """把一个样本复放到指定入口，返回 {入口: [最小失败, ...]}。"""
    state = CaseState(case)
    results = {}
    try:
        for entry in entries:
            try:
                outcome = ENTRIES[entry](case, state)
            except Exception as exc:  # 入口自身故障也落成最小失败说明
                results[entry] = [Mismatch(case["id"], entry, None, "run",
                                           "入口正常返回", f"{type(exc).__name__}: {exc}")]
                continue
            if entry == "preflight":
                results[entry] = check_preflight(case, outcome)
            else:
                results[entry] = [mismatch for ep in case["endpoints"]
                                  for mismatch in check_endpoint(case["id"], entry, ep["node"],
                                                                 ep["expect"], outcome[ep["node"]])]
    finally:
        state.close()
    return results


def load_cases(cases_dir):
    cases = []
    for path in sorted(cases_dir.glob("*.json")):
        case = json.loads(path.read_text(encoding="utf-8"))
        case.setdefault("id", path.stem)
        cases.append(case)
    if not cases:
        print(f"样本目录为空：{cases_dir}", file=sys.stderr)
        raise SystemExit(2)
    return cases


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m tests", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("case", nargs="?", help="只复放指定样本 ID")
    parser.add_argument("entry", nargs="?", choices=list(ENTRIES), help="只复放指定验证入口")
    parser.add_argument("--cases-dir", type=Path, default=CASES_DIR, help="样本目录（默认随包样本）")
    parser.add_argument("--list", action="store_true", help="列出样本后退出")
    args = parser.parse_args(argv)
    cases = load_cases(args.cases_dir)
    if args.list:
        for case in cases:
            print(f"{case['id']}: {case['title']}（{len(case['endpoints'])} 端点）")
        return 0
    if args.case:
        cases = [case for case in cases if case["id"] == args.case]
        if not cases:
            print(f"未找到样本：{args.case}", file=sys.stderr)
            return 2
    entries = [args.entry] if args.entry else list(ENTRIES)
    verbose = args.case is not None
    failures = 0
    for case in cases:
        results = run_case(case, entries)
        total = sum(len(mismatches) for mismatches in results.values())
        if verbose:
            print(f"样本 {case['id']}（{case['title']}）")
            for entry in entries:
                label = "通过" if not results[entry] else f"失败 {len(results[entry])} 处"
                print(f"  {entry:<9} {label}")
        else:
            status = "通过" if not total else f"失败 {total} 处"
            print(f"{case['id']}: {status}（{len(case['endpoints'])} 端点 × {len(entries)} 入口）")
        for entry in entries:
            for mismatch in results[entry]:
                print(mismatch.render())
        if total and not verbose:
            print(f"  复放: python3 -m tests {case['id']}")
        failures += total
    if failures:
        print(f"共 {failures} 处最小失败")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

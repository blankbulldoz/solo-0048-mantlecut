"""联合审阅台的服务端 HTML 渲染（纯展示，无表单写入）。"""

import json
from datetime import datetime, timezone
from functools import lru_cache
from html import escape
from pathlib import Path
from string import Template

from .. import VERSION
from .evidence import LABELS


def text(value):
    return escape(str(value), quote=True)


def pretty(value):
    return text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


@lru_cache(maxsize=20)
def _template(name):
    path = Path(__file__).with_name("templates") / f"{name}.html"
    return Template(path.read_text(encoding="utf-8"))


def render(template_name, **values):
    return _template(template_name).substitute(values)


def _at(value):
    if not value:
        return "—"
    return datetime.fromtimestamp(value / 1000, timezone.utc).strftime("%m-%d %H:%M:%S UTC")


def _page(title, content, *, current=False):
    return render(
        "layout", title=text(title), content=content, version=text(VERSION),
        current=' class="current"' if current else "",
    )


def error_page(message):
    return _page("无法审阅", f'<section class="panel"><p class="muted">{text(message)}</p><p><a href="/">返回总览</a></p></section>')


def _evidence_badge(evidence):
    state = evidence["state"]
    html = f'<span class="badge {text(state)}">{text(LABELS[state])}</span>'
    detail = evidence.get("detail")
    fetched = evidence.get("fetched_ms")
    notes = []
    if detail:
        notes.append(text(detail))
    if fetched:
        notes.append(f"取证时间 {text(_at(fetched))}")
    if notes:
        html += f'<p class="evidence-detail">{" · ".join(notes)}</p>'
    return html


def _table(headings, rows, empty="没有证据"):
    header = "".join(f"<th>{text(cell)}</th>" for cell in headings)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    if not body:
        body = f'<tr><td colspan="{len(headings)}" class="muted">{text(empty)}</td></tr>'
    return f'<div class="table-wrap"><table><thead><tr>{header}</tr></thead><tbody>{body}</tbody></table></div>'


def _revision_rows(revisions):
    rows = []
    for item in revisions:
        state = "已封存" if item.get("signature") else "草稿"
        snap = item.get("snapshot_fetched_ms")
        title = f"#{item['id']} {item['title']}"
        link = f'<a href="/revisions/{item["id"]}">{text(title)}</a>'
        extra = f'<small class="muted">（快照 {text(_at(snap))}）</small>' if snap else ""
        rows.append((link + extra, text(state), text(_at(item.get("sealed_ms")))))
    return _table(("版本", "阶段", "封存时间"), rows)


def _subscriber_rows(subscribers):
    rows = []
    for item in subscribers:
        tags = " · ".join(f"{key}={value}" for key, value in item["tags"].items()) or "—"
        rows.append((text(item["node"]), f"v{item['wire']}", text(tags),
                     "已暂停" if item.get("paused") else "可取件"))
    return _table(("订阅端", "协议", "标签", "状态"), rows)


def index_page(model):
    cards = []
    for entry in model["instances"]:
        instance = entry["instance"]
        evidence = entry["evidence"]
        if entry["channel"]:
            channel = entry["channel"]
            detail = (
                f'<dl class="kv"><dt>线名称</dt><dd>{text(channel["title"])}</dd>'
                f'<dt>当前稳态</dt><dd>发布 #{text(channel["stable_release"] or "—")}</dd></dl>'
            )
        else:
            detail = '<p class="muted">该实例没有任何可展示的证据。</p>'
        cards.append(render(
            "card", anchor=text(instance["name"]), name=text(instance["name"]),
            base_url=text(instance["base_url"]), slug=text(instance["slug"]),
            evidence=_evidence_badge(evidence), detail=detail,
            revisions=_revision_rows(entry["revisions"]),
            subscribers=_subscriber_rows(entry["subscribers"]),
        ))
    summary = model["summary"]
    return _page("实例总览", render(
        "index", fresh=summary["fresh"], stale=summary["stale"], unverified=summary["unverified"],
        generated=text(_at(model["generated_ms"])), cards="".join(cards),
    ), current=True)


def _revision_card(entry):
    instance = entry["instance"]
    revision = entry["revision"]
    parts = [f'<div class="section-head"><h2><code>{text(instance["name"])}</code> '
             f'<small class="muted">{text(instance["base_url"])}</small></h2>{_evidence_badge(entry["evidence"])}</div>']
    parts.append(f'<p><a class="button" href="{text(entry["origin_url"])}" target="_blank" rel="noopener">在原环境打开该版本 ↗</a></p>')
    if revision is None:
        parts.append('<p class="muted">无法展示版本内容。</p>')
        return "".join(parts)
    parts.append(
        f'<dl class="kv"><dt>标题</dt><dd>{text(revision["title"])}</dd>'
        f'<dt>封存摘要</dt><dd><code>{text(revision["signature"] or "草稿，尚无摘要")}</code></dd>'
        f'<dt>封存时间</dt><dd>{text(_at(revision.get("sealed_ms")))}</dd></dl>'
    )
    parts.append('<h3>基底 base</h3>')
    parts.append(f"<pre>{pretty(revision['base'])}</pre>")
    parts.append('<h3>标签叠层 layers（按优先序）</h3>')
    parts.append(f"<pre>{pretty(revision['layers'])}</pre>")
    return "".join(parts)


def revision_page(model):
    cards = []
    for entry in model["instances"]:
        cards.append(f'<section class="panel instance-card {text(entry["evidence"]["state"])}">'
                     f'{_revision_card(entry)}</section>')
    return _page(f"版本 #{model['revision_id']}", render(
        "revision", revision_id=model["revision_id"],
        generated=text(_at(model["generated_ms"])), cards="".join(cards),
    ))


def _trace_block(title, evidence, body):
    return (f'<div class="trace-block"><div class="meta-row"><h3>{text(title)}</h3>'
            f'{_evidence_badge(evidence)}</div>{body}</div>')


def _trace_card(entry):
    instance = entry["instance"]
    parts = [f'<div class="section-head"><h2><code>{text(instance["name"])}</code> '
             f'<small class="muted">{text(instance["base_url"])} · 线 <code>{text(instance["slug"])}</code></small></h2>'
             f'{_evidence_badge(entry["revision_evidence"])}</div>']
    parts.append(f'<p><a class="button" href="{text(entry["origin_url"])}" target="_blank" rel="noopener">在原环境打开版本页 ↗</a></p>')

    subscriber = entry.get("subscriber")
    if subscriber and subscriber.get("subscriber"):
        sub = subscriber["subscriber"]
        tags = " · ".join(f"{key}={value}" for key, value in sub["tags"].items()) or "—"
        body = (f'<dl class="kv"><dt>node</dt><dd>{text(sub["node"])}</dd>'
                f'<dt>协议代际</dt><dd>v{text(sub["wire"])}</dd>'
                f'<dt>站点标签</dt><dd>{text(tags)}</dd>'
                f'<dt>状态</dt><dd>{"已暂停" if sub.get("paused") else "可取件"}</dd></dl>')
    else:
        body = '<p class="muted">该实例查不到此样本端的登记信息。</p>'
    parts.append(_trace_block("样本端登记（原环境标签）", entry["subscriber_evidence"], body))

    preview = entry.get("preview")
    if preview:
        hits = " → ".join(preview.get("matched", [])) or "仅使用基底"
        compatible = preview.get("compatible")
        compat = "协议可表达" if compatible else f'协议无法表达：{text(preview.get("message", ""))}'
        body = (
            f'<dl class="kv"><dt>命中叠层（按应用顺序）</dt><dd>{text(hits)}</dd>'
            f'<dt>协议结论</dt><dd>{text(compat)}</dd></dl>'
            '<h3>拼出的有效配置 effective</h3>'
            f'<pre>{pretty(preview["effective"])}</pre>'
        )
        if preview.get("payload"):
            body += '<h3>原环境序列化制品 payload</h3>'
            body += f'<pre>{text(preview["payload"])}</pre>'
            body += f'<p class="muted">sha256 <code>{text(preview.get("sha256", "—"))}</code></p>'
    else:
        body = '<p class="muted">没有该样本端在此版本下的合成证据。</p>'
    parts.append(_trace_block("原环境逐端合成结果", entry["preview_evidence"], body))
    return "".join(parts)


def trace_page(model):
    cards = []
    for entry in model["instances"]:
        states = [entry["revision_evidence"]["state"], entry["subscriber_evidence"]["state"],
                  entry["preview_evidence"]["state"]]
        overall = "fresh" if "fresh" in states and "stale" not in states and "unverified" not in states else (
            "unverified" if all(s == "unverified" for s in states) else "stale")
        cards.append(f'<section class="panel instance-card {text(overall)}">{_trace_card(entry)}</section>')
    return _page(f"溯源 #{model['revision_id']} / {model['node']}", render(
        "trace", revision_id=model["revision_id"], node=text(model["node"]),
        generated=text(_at(model["generated_ms"])), cards="".join(cards),
    ))

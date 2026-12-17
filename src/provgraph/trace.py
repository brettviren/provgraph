"""!
@file trace.py
@brief Provenance traversal and rendering (text, dot, markdown, json).

trace() walks producer edges from a node back to the roots (or consumer
edges forward with down=True) and returns the subgraph.  Renderers turn a
subgraph into an indented tree, Graphviz, a markdown provenance appendix,
or JSON.  report() writes markdown for technotes and slides: each node with
its figure, caption and the chain of steps that made it.
"""

import json
import os

from .store import ProvError

## File extensions shown as figures in markdown output.
IMAGE_EXT = {".png", ".svg", ".jpg", ".jpeg", ".gif", ".pdf", ".webp"}


def trace(store, nid, down=False, depth=None, latest=False):
    """!
    @brief Collect the provenance subgraph of a node.

    @param down follow consumers (what was derived from it) instead of producers
    @param depth maximum number of edges to follow along a path (None: all)
    @param latest follow only the newest producer of each node
    @return dict with "root", "nodes" {id: node}, "edges" {id: edge record}
    """
    store.ensure_synced()
    nodes = {}
    edges = {}
    frontier = [(nid, 0)]
    while frontier:
        cur, d = frontier.pop()
        if cur in nodes:
            continue
        nodes[cur] = store.node(cur)
        if depth is not None and d >= depth:
            continue
        eids = store.consumers(cur) if down else store.producers(cur)
        if latest and not down:
            eids = eids[:1]
        for eid in eids:
            if eid not in edges:
                edges[eid] = store.edge(eid)
            nxt = edges[eid]["outputs"] if down else edges[eid]["inputs"]
            for io in nxt:
                frontier.append((io["node"], d + 1))
    return {"root": nid, "down": down, "nodes": nodes, "edges": edges}


def node_label(n):
    """!
    @brief One-line description of a node.
    """
    files = n["files"]
    if files:
        where = files[0]["path"] + (f" (+{len(files) - 1} files)" if len(files) > 1 else "")
    else:
        where = "value " + json.dumps(n["value"])[:60]
    title = f'  "{n["title"]}"' if n.get("title") else ""
    return f'{n["id"]} [{n["type"]}] {where}{title}'


def command_text(e):
    """!
    @brief The command of an edge as a string (or its note for non-commands).
    """
    c = e.get("command") or {}
    if c.get("shell"):
        return c["shell"]
    if c.get("argv"):
        return " ".join(c["argv"])
    return (e.get("note") or "").split("\n")[0]


def edge_label(e):
    """!
    @brief One-line description of an edge.
    """
    who = e.get("agent") or e.get("by") or ""
    when = (e.get("started") or "")[:16]
    c = e.get("command") or {}
    if c.get("argv"):
        cmd = " ".join([os.path.basename(c["argv"][0])] + list(c["argv"][1:]))
    else:
        cmd = command_text(e)
    cmd = " ".join(cmd.split())
    if len(cmd) > 160:
        cmd = cmd[:157] + "..."
    return f'{e["id"]} [{e["type"]}/{e["ekind"]}] {who} {when}: {cmd}'


def render_text(g):
    """!
    @brief Indented tree from the root; repeated subtrees are referenced.
    """
    lines = []
    shown = set()
    arrow = "->" if g["down"] else "<-"

    def by_node(nid, direction):
        key = "inputs" if direction == "in" else "outputs"
        return [e for e in g["edges"].values() if any(io["node"] == nid for io in e[key])]

    def walk(nid, indent, role=""):
        n = g["nodes"][nid]
        if nid in shown:
            lines.append("  " * indent + f"{role}{nid} (see above)")
            return
        shown.add(nid)
        lines.append("  " * indent + role + node_label(n))
        es = by_node(nid, "in") if g["down"] else by_node(nid, "out")
        for e in sorted(es, key=lambda e: e.get("started") or ""):
            lines.append("  " * (indent + 1) + f"{arrow} " + edge_label(e))
            nxt = e["outputs"] if g["down"] else e["inputs"]
            for io in nxt:
                if io["node"] in g["nodes"]:
                    walk(io["node"], indent + 2, f'{io["role"]}: ' if io.get("role") else "")

    walk(g["root"], 0)
    return "\n".join(lines)


def render_dot(g):
    """!
    @brief Graphviz digraph: nodes as boxes, edges as ellipses.
    """
    out = ["digraph provg {", "  rankdir=LR;", '  node [fontsize=10];']
    for nid, n in g["nodes"].items():
        lab = f'{n["type"]}\\n{nid}'
        if n["files"]:
            lab += "\\n" + os.path.basename(n["files"][0]["path"])
        if n.get("title"):
            lab += "\\n" + n["title"][:40].replace('"', "'")
        out.append(f'  "{nid}" [shape=box,label="{lab}"];')
    for eid, e in g["edges"].items():
        lab = f'{e["type"]}\\n{eid}'
        shape = "ellipse" if e["ekind"] == "command" else "diamond"
        out.append(f'  "{eid}" [shape={shape},label="{lab}"];')
        for io in e["inputs"]:
            out.append(f'  "{io["node"]}" -> "{eid}" [label="{io.get("role") or ""}"];')
        for io in e["outputs"]:
            out.append(f'  "{eid}" -> "{io["node"]}" [label="{io.get("role") or ""}"];')
    out.append("}")
    return "\n".join(out)


def topo_edges(g):
    """!
    @brief Edges of a subgraph ordered so producers come before consumers.
    """
    edges = dict(g["edges"])
    produced = {}
    for eid, e in edges.items():
        for io in e["outputs"]:
            produced.setdefault(io["node"], []).append(eid)
    order = []
    done = set()

    def visit(eid, stack=()):
        if eid in done or eid in stack:
            return
        for io in edges[eid]["inputs"]:
            for pe in produced.get(io["node"], []):
                visit(pe, stack + (eid,))
        done.add(eid)
        order.append(eid)

    for eid in sorted(edges, key=lambda x: edges[x].get("started") or ""):
        visit(eid)
    return order


def render_md(g, heading="Provenance"):
    """!
    @brief Markdown provenance appendix: steps in order with commands,
    tools (short hashes), inputs and outputs, then the source nodes.
    """
    roots = g.get("roots") or [g["root"]]
    if len(roots) == 1:
        lines = [f"## {heading} of `{roots[0]}`", ""]
    else:
        lines = [f"## {heading}", ""]
    for r in roots:
        lines.append(f"Target: {node_label(g['nodes'][r])}")
    lines.append("")
    step = 0
    for eid in topo_edges(g):
        e = g["edges"][eid]
        if e["ekind"] == "structural":
            continue
        step += 1
        lines.append(f"{step}. **{e['type']}** (`{eid}`, {e['ekind']}, "
                     f"{e.get('agent') or e.get('by')}, {(e.get('started') or '')[:10]})")
        cmd = " ".join(command_text(e).split())
        if e["ekind"] == "command":
            lines.append(f"   - command: `{cmd}`")
        elif cmd:
            lines.append(f"   - how: {cmd}")
        for t in e.get("tools") or []:
            lines.append(f"   - tool {t['name']}: `{t['path']}` sha256:{t['sha256'][:12]}")
        for k, v in (e.get("versions") or {}).items():
            lines.append(f"   - version {k}: {v}")
        if e.get("params"):
            lines.append("   - params: " + ", ".join(f"{k}={v}" for k, v in e["params"].items()))
        for d in ("inputs", "outputs"):
            for io in e[d]:
                n = g["nodes"].get(io["node"])
                if n is None:
                    continue
                role = f"{io['role']}: " if io.get("role") else ""
                lines.append(f"   - {d[:-1]} {role}{node_label(n)}")
    roots = [nid for nid in g["nodes"]
             if not any(io["node"] == nid for e in g["edges"].values() for io in e["outputs"])]
    if roots and not g["down"]:
        lines.append("")
        lines.append("Sources (no recorded producer):")
        for nid in sorted(roots):
            lines.append(f"- {node_label(g['nodes'][nid])}")
    return "\n".join(lines) + "\n"


def render_json(g):
    """!
    @brief The subgraph as JSON.
    """
    return json.dumps(g, indent=1, default=str)


def chain_summary(g):
    """!
    @brief Compact provenance: the steps (types) from sources to the target.
    """
    # depth of each edge = longest path from a source, so that fan-in of
    # many same-type steps collapses to one "type ×N" stage
    order = topo_edges(g)
    produced = {}
    for eid in order:
        for io in g["edges"][eid]["outputs"]:
            produced.setdefault(io["node"], []).append(eid)
    depth = {}
    for eid in order:
        e = g["edges"][eid]
        d = 0
        for io in e["inputs"]:
            for pe in produced.get(io["node"], []):
                if pe in depth:
                    d = max(d, depth[pe] + (0 if g["edges"][pe]["ekind"] == "structural" else 1))
        depth[eid] = d
    stages = {}
    for eid in order:
        e = g["edges"][eid]
        if e["ekind"] == "structural":
            continue
        key = (depth[eid], e["type"])
        stages.setdefault(key, []).append(eid)
    if not stages:
        return "source node (no recorded producer)"
    parts = []
    for (d, t), eids in sorted(stages.items()):
        parts.append(f"{t} ({eids[0]})" if len(eids) == 1 else f"{t} ×{len(eids)}")
    return " → ".join(parts)


def report(store, nids, relto=None, with_appendix=True):
    """!
    @brief Markdown for technotes/slides from nodes.

    For each node: a heading (title or ID), the figure (image files, paths
    relative to relto), the summary, the compact provenance chain and the
    node ID.  With with_appendix, a full provenance appendix per node.
    """
    relto = relto or os.getcwd()
    lines = []
    union = {"root": nids[0], "roots": list(nids), "down": False, "nodes": {}, "edges": {}}
    for nid in nids:
        n = store.node(nid)
        g = trace(store, nid)
        union["nodes"].update(g["nodes"])
        union["edges"].update(g["edges"])
        lines.append(f"## {n.get('title') or n['id']}")
        lines.append("")
        for f in n["files"]:
            if os.path.splitext(f["path"])[1].lower() in IMAGE_EXT:
                p = os.path.relpath(store.abspath(f["path"]), relto)
                lines.append(f"![{n.get('title') or os.path.basename(f['path'])}]({p})")
                lines.append("")
        if n.get("summary"):
            lines.append(n["summary"])
            lines.append("")
        lines.append(f"*Provenance:* `{nid}`: {chain_summary(g)}")
        lines.append("")
    if with_appendix:
        lines.append("---")
        lines.append("")
        lines.append(render_md(union))
    return "\n".join(lines)


def render(g, fmt):
    """!
    @brief Dispatch on format name: text, dot, md, json.
    """
    fn = {"text": render_text, "dot": render_dot, "md": render_md, "json": render_json}.get(fmt)
    if not fn:
        raise ProvError(f"unknown format {fmt}")
    return fn(g)

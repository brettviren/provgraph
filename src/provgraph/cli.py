"""!
@file cli.py
@brief The `provg` command line interface.
"""

import json
import os
import sqlite3
import subprocess
import sys

import click

from .store import Store, ProvError, init_store, find_root, EDGE_KINDS
from . import runner
from . import trace as tr


def kv(items):
    """!
    @brief Parse ("k=v", ...) into a dict; values that parse as JSON are
    kept typed only if --json-values, else strings.
    """
    out = {}
    for it in items:
        if "=" not in it:
            raise click.BadParameter(f"expected KEY=VALUE, got {it}")
        k, v = it.split("=", 1)
        out[k] = v
    return out


def open_store(ctx):
    """!
    @brief Open the store named by --root or found from cwd.
    """
    try:
        return Store(ctx.obj.get("root"))
    except ProvError as err:
        raise click.ClickException(str(err))


class Group(click.Group):
    """!
    @brief Group turning ProvError into a clean CLI error.
    """

    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except ProvError as err:
            raise click.ClickException(str(err))


@click.group(cls=Group, context_settings={"help_option_names": ["-h", "--help"]})
@click.option("--root", envvar="PROVG_ROOT", default=None,
              help="Store root (default: nearest ancestor with .provg/).")
@click.pass_context
def main(ctx, root):
    """Manage a provenance graph of information nodes and transformation edges.

    Nodes are typed sets of files (content addressed) or inline values;
    edges record how output nodes were made from input nodes: a command
    line with hashed tools, or an LLM/human action.  Records are JSON files
    under ROOT/.provg/records (commit them); ROOT/.provg/index.sqlite is a
    derived index.
    """
    ctx.ensure_object(dict)
    ctx.obj["root"] = root


@main.command()
@click.argument("directory", default=".")
@click.option("--strict-types", is_flag=True, help="Refuse undefined node/edge types.")
def init(directory, strict_types):
    """Create a store in DIRECTORY (default: cwd)."""
    s = init_store(directory)
    if strict_types:
        s.config["strict_types"] = True
        with open(os.path.join(s.pdir, "config.json"), "w") as fp:
            json.dump(s.config, fp, indent=1)
    click.echo(f"provg store at {s.root}")


# ------------------------------------------------------------------- types

@main.group("type", cls=Group)
def type_grp():
    """Define and list node and edge types."""


@type_grp.command("add")
@click.argument("name")
@click.option("--edge", "applies", flag_value="edge", help="An edge type.")
@click.option("--node", "applies", flag_value="node", default=True, help="A node type (default).")
@click.option("-d", "--description", default="", help="What the type means.")
@click.option("-p", "--pattern", multiple=True, help="Path glob recognizing the type (repeatable).")
@click.option("-r", "--require", multiple=True, help="Attr nodes of this type should have.")
@click.pass_context
def type_add(ctx, name, applies, description, pattern, require):
    """Define (or redefine) type NAME."""
    s = open_store(ctx)
    rec = s.define_type(name, applies, description, pattern, require)
    click.echo(f"{rec['id']} {applies} type {name}")


@type_grp.command("ls")
@click.option("--edge", "applies", flag_value="edge")
@click.option("--node", "applies", flag_value="node")
@click.pass_context
def type_ls(ctx, applies):
    """List defined types with usage counts."""
    s = open_store(ctx)
    for name, t in sorted(s.types(applies).items(), key=lambda x: (x[1]["applies"], x[0])):
        tbl = "nodes" if t["applies"] == "node" else "edges"
        n = s.db.execute(f"SELECT count(*) FROM {tbl} WHERE type=?", (name,)).fetchone()[0]
        pats = " ".join(json.loads(t["patterns"] or "[]"))
        click.echo(f"{t['applies']:4} {name:24} {n:5}  {t['description']}" + (f"  [{pats}]" if pats else ""))
    used = s.db.execute("SELECT type, count(*) FROM nodes GROUP BY type").fetchall()
    defined = set(s.types("node"))
    adhoc = [(r[0], r[1]) for r in used if r[0] not in defined]
    if adhoc and applies != "edge":
        click.echo("undefined node types in use: " + ", ".join(f"{t} ({n})" for t, n in adhoc))


@type_grp.command("guess")
@click.argument("paths", nargs=-1, required=True)
@click.pass_context
def type_guess(ctx, paths):
    """Show which node type PATHS would be recognized as."""
    s = open_store(ctx)
    click.echo(s.guess_type([s.relpath(p)[0] for p in paths]) or "adhoc")


# ------------------------------------------------------------------- nodes

def print_node(s, n, verbose=True):
    click.echo(tr.node_label(n))
    if not verbose:
        return
    for k in ("summary",):
        if n.get(k):
            click.echo(f"  {k}: {n[k]}")
    if n["attrs"]:
        click.echo("  attrs: " + ", ".join(f"{k}={v}" for k, v in sorted(n["attrs"].items())))
    if n["value"] is not None:
        click.echo("  value: " + json.dumps(n["value"]))
    click.echo(f"  created {n['created']} by {n['by']}")
    for f in n["files"]:
        click.echo(f"  {s.file_status(f):8} {f['path']}  {f['size']} B  sha256:{f['sha256'][:12]}")
    for eid in s.producers(n["id"]):
        click.echo("  made by  " + tr.edge_label(s.edge(eid)))
    for eid in s.consumers(n["id"]):
        click.echo("  used by  " + tr.edge_label(s.edge(eid)))
    for nt in s.notes(n["id"]):
        click.echo(f"  note {nt['created'][:16]} {nt['by']} {nt['event']}: "
                   f"{nt['text'] or ''} {nt['setv'] if nt['setv'] != '{}' else ''}".rstrip())


@main.command("add")
@click.argument("paths", nargs=-1)
@click.option("-t", "--type", "ntype", default=None, help="Node type (default: recognized or adhoc).")
@click.option("--title", default=None)
@click.option("-s", "--summary", default=None, help="A few sentences for the next reader.")
@click.option("-a", "--attr", multiple=True, help="KEY=VALUE attribute (repeatable).")
@click.option("--value", default=None, help="Inline JSON value (eg a parameter set).")
@click.option("--each", is_flag=True, help="One node per path instead of one for all.")
@click.option("--by", default=None, help="Who made it (default: PROVG_BY or login).")
@click.pass_context
def add(ctx, paths, ntype, title, summary, attr, value, each, by):
    """Add a node for PATHS (files or directories) and/or an inline value."""
    s = open_store(ctx)
    val = json.loads(value) if value else None
    groups = [[p] for p in paths] if each else [list(paths)]
    for g in groups:
        rec, created, warn = s.add_node(g, ntype, val, title, summary, kv(attr), by)
        for w in warn:
            click.echo(f"warning: {w}", err=True)
        click.echo(f"{rec['id']} {'new' if created else 'exists'} [{rec['type']}]")


@main.command()
@click.argument("ref")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def show(ctx, ref, as_json):
    """Show a node, edge, note or type by ID (or unique prefix)."""
    s = open_store(ctx)
    rid = s.resolve(ref)
    if as_json:
        d = s.node(rid) if rid.startswith("n-") else s.record(rid)
        click.echo(json.dumps(d, indent=1))
        return
    if rid.startswith("n-"):
        print_node(s, s.node(rid))
    elif rid.startswith("e-"):
        e = s.edge(rid)
        click.echo(tr.edge_label(e))
        click.echo(f"  recipe {e['recipe'][:16]}  host {e.get('host')}  exit {e.get('exit')}  "
                   f"{e.get('started')} .. {e.get('ended')}")
        if e.get("cwd"):
            click.echo(f"  cwd {e['cwd']}")
        if e.get("note"):
            click.echo(f"  note: {e['note']}")
        for t in e.get("tools") or []:
            click.echo(f"  tool {t['name']}: {t['path']} sha256:{t['sha256'][:12]}")
        for k, v in (e.get("versions") or {}).items():
            click.echo(f"  version {k}={v}")
        for k, v in (e.get("env") or {}).items():
            click.echo(f"  env {k}={v}")
        if e.get("params"):
            click.echo("  params " + ", ".join(f"{k}={v}" for k, v in e["params"].items()))
        for d in ("inputs", "outputs"):
            for io in e[d]:
                click.echo(f"  {d[:-1]:6} {io.get('role') or '':10} " + tr.node_label(s.node(io["node"])))
    else:
        click.echo(json.dumps(s.record(rid), indent=1))


@main.command()
@click.argument("ref")
@click.option("--title", default=None)
@click.option("-s", "--summary", default=None)
@click.option("-a", "--attr", multiple=True, help="KEY=VALUE; KEY= removes.")
@click.option("-m", "--text", default=None, help="Free-text note.")
@click.option("--by", default=None)
@click.pass_context
def note(ctx, ref, title, summary, attr, text, by):
    """Annotate a node or edge (title, summary, attrs, free text)."""
    s = open_store(ctx)
    rid = s.resolve(ref)
    sv = {}
    if title is not None:
        sv["title"] = title
    if summary is not None:
        sv["summary"] = summary
    if attr:
        sv["attrs"] = {k: (v if v != "" else None) for k, v in kv(attr).items()}
    if not sv and not text:
        raise click.UsageError("nothing to note")
    rec = s.annotate(rid, sv, text, by=by)
    click.echo(rec["id"])


@main.command("ls")
@click.option("-t", "--type", "ntype", default=None, help="Type glob.")
@click.option("-a", "--attr", multiple=True, help="KEY=VALUE filter.")
@click.option("-p", "--path", default=None, help="File path glob.")
@click.option("--by", default=None)
@click.option("--edges", is_flag=True, help="List edges instead of nodes.")
@click.option("-k", "--kind", type=click.Choice(EDGE_KINDS), default=None, help="Edge kind.")
@click.option("-n", "--limit", type=int, default=None)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def ls(ctx, ntype, attr, path, by, edges, kind, limit, as_json):
    """List nodes (or --edges), newest first."""
    s = open_store(ctx)
    if edges or kind:
        rows = s.list_edges(ntype, kind, by, limit)
        if as_json:
            click.echo(json.dumps(rows, indent=1))
            return
        for e in rows:
            click.echo(tr.edge_label(e | {"command": {"shell": e["command"]}}))
        return
    rows = s.list_nodes(ntype, kv(attr), by, path, limit)
    if as_json:
        click.echo(json.dumps(rows, indent=1))
        return
    for n in rows:
        a = " ".join(f"{k}={v}" for k, v in sorted(n["attrs"].items()))
        click.echo(tr.node_label(n) + (f"  {{{a}}}" if a else ""))


@main.command()
@click.argument("query")
@click.option("--nodes", "kind", flag_value="node")
@click.option("--edges", "kind", flag_value="edge")
@click.option("-n", "--limit", type=int, default=50)
@click.pass_context
def search(ctx, query, kind, limit):
    """Full-text search (sqlite FTS5 syntax) over node titles, summaries,
    attrs, paths and small text files, and edge commands and notes."""
    s = open_store(ctx)
    for rid, k, title, snip in s.search(query, kind, limit):
        snip = " ".join(snip.split())
        click.echo(f"{rid} {title or ''}: {snip}")


# ------------------------------------------------------------------- edges

@main.command("edge")
@click.option("-t", "--type", "etype", required=True, help="Edge type.")
@click.option("-k", "--kind", "ekind", type=click.Choice(EDGE_KINDS), default="other")
@click.option("-i", "--input", "inputs", multiple=True, help="[ROLE=]PATH[,PATH..] or node ID.")
@click.option("-o", "--output", "outputs", multiple=True, help="[ROLE=]PATH[,PATH..] or node ID.")
@click.option("--out-type", multiple=True, help="ROLE=TYPE for new output nodes.")
@click.option("--in-type", multiple=True, help="ROLE=TYPE for new input nodes.")
@click.option("-c", "--command", "cmd", default=None, help="Command line, if it was one.")
@click.option("-m", "--note", default=None, help="How it was done (for llm/human edges).")
@click.option("-P", "--param", multiple=True, help="KEY=VALUE parameter.")
@click.option("--tool", multiple=True, help="[NAME=]PATH of a program/model used (hashed).")
@click.option("--version", "versions", multiple=True, help="NAME=VERSION string.")
@click.option("--by", default=None)
@click.option("--agent", default=None, help="Eg claude, snakemake:RULE, a model name.")
@click.pass_context
def edge_cmd(ctx, etype, ekind, inputs, outputs, out_type, in_type, cmd, note, param, tool,
             versions, by, agent):
    """Record a transformation done outside `provg run` (LLM or human
    summaries, figures made by hand, past command runs)."""
    s = open_store(ctx)
    w = s.check_type(etype, "edge")
    if w:
        click.echo(f"warning: {w}", err=True)
    ins, w1 = runner.resolve_inputs(s, runner.parse_io(inputs), kv(in_type))
    outs = []
    for i, (role, val) in enumerate(runner.parse_io(outputs)):
        role = role or f"out{i}"
        if isinstance(val, str):
            outs.append((role, s.resolve(val)))
        else:
            rec, _, _ = s.add_node(val, kv(out_type).get(role), by=by)
            outs.append((role, rec["id"]))
    tools = runner.hash_tools(s, [tuple(t.split("=", 1)) if "=" in t else (os.path.basename(t), t)
                                  for t in tool])
    e = s.add_edge(etype, ekind, ins, outs, {"shell": cmd} if cmd else None,
                   tools=tools, versions=kv(versions), params=kv(param), note=note,
                   by=by, agent=agent)
    click.echo(f"{e['id']} [{etype}/{ekind}] {len(ins)} in -> {len(outs)} out")


@main.command(context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False})
@click.option("-t", "--type", "etype", default=None, help="Edge type.")
@click.option("-i", "--input", "inputs", multiple=True, help="[ROLE=]PATH[,PATH..] or node ID.")
@click.option("-o", "--output", "outputs", multiple=True, help="[ROLE=]PATH[,PATH..].")
@click.option("--in-type", multiple=True, help="ROLE=TYPE.")
@click.option("--out-type", multiple=True, help="ROLE=TYPE.")
@click.option("--tool", multiple=True, help="[NAME=]PATH hashed into the recipe (file or dir).")
@click.option("--no-auto-tools", is_flag=True, help="Do not detect the program/script.")
@click.option("--version", "versions", multiple=True, help="NAME=VERSION.")
@click.option("--env", "env_keys", multiple=True, help="Env var whose value joins the recipe.")
@click.option("-P", "--param", multiple=True, help="KEY=VALUE parameter (also set on outputs).")
@click.option("--spec", default=None, help="JSON spec (from provgraph.smk.prov).")
@click.option("--shell", "shell", default=None, help="Run this bash string instead of ARGV.")
@click.option("-m", "--note", default=None)
@click.option("--by", default=None)
@click.option("--agent", default=None)
@click.option("--record-failed", is_flag=True, help="Record the edge even if the command fails.")
@click.argument("argv", nargs=-1, type=click.UNPROCESSED)
@click.pass_context
def run(ctx, etype, inputs, outputs, in_type, out_type, tool, no_auto_tools, versions, env_keys,
        param, spec, shell, note, by, agent, record_failed, argv):
    """Run ARGV (after --) or --shell and record it as an edge.

    Inputs become nodes (existing ones are reused) before the run; outputs
    after it.  The executable, and the script of an interpreter, are hashed
    into the edge recipe, so a changed program makes a different recipe.
    """
    s = open_store(ctx)
    ins = runner.parse_io(inputs)
    outs = runner.parse_io(outputs)
    in_types, out_types = kv(in_type), kv(out_type)
    tools = [tuple(t.split("=", 1)) if "=" in t else (os.path.basename(t), t) for t in tool]
    vers, params, envk = kv(versions), kv(param), list(env_keys)
    if spec:
        sp = json.loads(spec)
        etype = etype or sp.get("type")
        ins += [(r, p) for r, p in sp.get("inputs", [])]
        outs += [(r, p) for r, p in sp.get("outputs", [])]
        in_types.update(sp.get("in_types") or {})
        out_types.update(sp.get("out_types") or {})
        tools += [tuple(t) for t in sp.get("tools") or []]
        vers.update(sp.get("versions") or {})
        envk += sp.get("env") or []
        params.update(sp.get("params") or {})
        note = note or sp.get("note")
    argv = list(argv)
    if argv and argv[0] == "--":
        argv = argv[1:]
    rc, _ = runner.run(s, argv=argv or None, shell=shell, etype=etype or "adhoc",
                       inputs=ins, outputs=outs, in_types=in_types, out_types=out_types,
                       tools=tools, auto_tools=not no_auto_tools, versions=vers,
                       env_keys=envk, params=params, out_attrs=params, note=note, by=by,
                       agent=agent, record_failed=record_failed)
    sys.exit(rc)


# ------------------------------------------------------------------- graph

@main.command("trace")
@click.argument("ref")
@click.option("--down", is_flag=True, help="Follow what was derived from REF instead.")
@click.option("-d", "--depth", type=int, default=None, help="Max edges along a path.")
@click.option("--latest", is_flag=True, help="Only the newest producer of each node.")
@click.option("-f", "--format", "fmt", type=click.Choice(["text", "dot", "md", "json"]), default="text")
@click.pass_context
def trace_cmd(ctx, ref, down, depth, latest, fmt):
    """Show the provenance of a node (or with --down, its descendants)."""
    s = open_store(ctx)
    g = tr.trace(s, s.resolve(ref), down=down, depth=depth, latest=latest)
    click.echo(tr.render(g, fmt))


@main.command()
@click.argument("refs", nargs=-1, required=True)
@click.option("--relto", default=None, help="Directory figure paths are relative to (default: cwd).")
@click.option("--no-appendix", is_flag=True)
@click.option("-o", "--output", default=None, help="Write markdown here (and record an edge).")
@click.pass_context
def report(ctx, refs, relto, no_appendix, output):
    """Markdown for technotes/slides: figure, caption and provenance of each node."""
    s = open_store(ctx)
    nids = [s.resolve(r) for r in refs]
    relto = relto or (os.path.dirname(os.path.abspath(output)) if output else None)
    md = tr.report(s, nids, relto=relto, with_appendix=not no_appendix)
    if not output:
        click.echo(md)
        return
    with open(output, "w") as fp:
        fp.write(md)
    rec, _, _ = s.add_node([output], "report")
    e = s.add_edge("report", "command", [(None, n) for n in nids], [("report", rec["id"])],
                   {"argv": ["provg", "report"] + list(refs)}, agent="provg")
    click.echo(f"{rec['id']} {output} ({e['id']})")


@main.command()
@click.argument("refs", nargs=-1)
@click.option("-t", "--type", "ntype", default=None, help="All nodes of this type (glob).")
@click.pass_context
def status(ctx, refs, ntype):
    """Check node files against their recorded content."""
    s = open_store(ctx)
    nids = [s.resolve(r) for r in refs] or [n["id"] for n in s.list_nodes(ntype)]
    bad = 0
    for nid in nids:
        n = s.node(nid)
        states = [s.file_status(f) for f in n["files"]]
        summ = ",".join(sorted(set(states))) or "value"
        if summ not in ("ok", "value"):
            bad += 1
        click.echo(f"{summ:10} {tr.node_label(n)}")
    if bad:
        sys.exit(1)


@main.command()
@click.argument("refs", nargs=-1, required=True)
@click.option("-r", "--reason", default=None)
@click.option("-n", "--dry-run", is_flag=True)
@click.pass_context
def purge(ctx, refs, reason, dry_run):
    """Free the file content of nodes, keeping their records and provenance."""
    s = open_store(ctx)
    for ref in refs:
        nid = s.resolve(ref)
        for path, act in s.purge(nid, reason, dry_run):
            click.echo(f"{nid} {act:12} {path}")


@main.command()
@click.argument("refs", nargs=-1, required=True)
@click.pass_context
def fetch(ctx, refs):
    """Get dropped (purged) annex content of nodes back."""
    s = open_store(ctx)
    for ref in refs:
        nid = s.resolve(ref)
        for path, res in s.fetch(nid):
            click.echo(f"{nid} {res:10} {path}")


@main.command()
@click.option("-t", "--type", "etype", default=None, help="Edge type glob.")
@click.pass_context
def repro(ctx, etype):
    """Compare reruns: same recipe with different outputs, or changed tools
    with the same (cosmetic) or different outputs."""
    s = open_store(ctx)
    for r in s.repro(etype):
        click.echo(f"{r['what']:11} {r['verdict']:28} {' '.join(r['edges'])}"
                   + (f"  [{r.get('type')}]" if r.get("type") else ""))


@main.command()
@click.option("--full", is_flag=True, help="Rebuild the index from scratch.")
@click.pass_context
def reindex(ctx, full):
    """Index records added by other processes or git pulls."""
    s = open_store(ctx)
    click.echo(f"indexed {s.sync(full=full)} record(s)")


@main.command()
@click.pass_context
def relink(ctx):
    """Add missing structural edges (select/alias/collect) for all nodes."""
    s = open_store(ctx)
    click.echo(f"examined {s.relink()} node(s)")


@main.command()
@click.argument("query")
@click.pass_context
def sql(ctx, query):
    """Run a read-only SQL query on the index (tables: nodes, node_files,
    edges, edge_io, edge_tools, notes, types, fts)."""
    s = open_store(ctx)
    s.ensure_synced()
    db = sqlite3.connect(f"file:{os.path.join(s.pdir, 'index.sqlite')}?mode=ro", uri=True)
    cur = db.execute(query)
    if cur.description:
        click.echo("\t".join(d[0] for d in cur.description))
    for row in cur:
        click.echo("\t".join("" if v is None else str(v) for v in row))


@main.command()
@click.option("-m", "--message", default=None)
@click.pass_context
def save(ctx, message):
    """`datalad save` the store root (records and data)."""
    s = open_store(ctx)
    n = s.db.execute("SELECT count(*) FROM edges").fetchone()[0]
    msg = message or f"provg save ({n} edges)"
    sys.exit(subprocess.call(["datalad", "save", "-d", s.root, "-m", msg]))


@main.command()
@click.pass_context
def stats(ctx):
    """Counts of nodes and edges by type."""
    s = open_store(ctx)
    s.ensure_synced()
    click.echo(f"root {s.root}")
    for tbl in ("nodes", "edges"):
        rows = s.db.execute(f"SELECT type, count(*) FROM {tbl} GROUP BY type ORDER BY 2 DESC").fetchall()
        click.echo(f"{tbl}: {sum(r[1] for r in rows)}")
        for r in rows:
            click.echo(f"  {r[1]:6} {r[0]}")


if __name__ == "__main__":
    main()

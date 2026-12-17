"""!
@file test_provg.py
@brief Tests of the provgraph store, runner, trace and CLI.
"""

import json
import os
import shutil
import subprocess
import sys

import pytest
from click.testing import CliRunner

from provgraph import Store, init_store
from provgraph import runner, trace, smk
from provgraph.cli import main


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PROVG_ROOT", raising=False)
    return init_store(tmp_path)


def write(path, text):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as fp:
        fp.write(text)
    return path


def script(path, body):
    write(path, "import sys\n" + body)
    return path


def test_node_identity(store):
    write("a.txt", "hello")
    r1, c1, _ = store.add_node(["a.txt"], "text")
    r2, c2, _ = store.add_node(["a.txt"], "text")
    assert c1 and not c2 and r1["id"] == r2["id"]
    r3, _, _ = store.add_node(["a.txt"], "other")
    assert r3["id"] != r1["id"]
    # same content under a different type is linked as an alias
    g = trace.trace(store, r3["id"])
    assert any(e["type"] == "alias" for e in g["edges"].values())
    write("a.txt", "changed")
    r4, c4, _ = store.add_node(["a.txt"], "text")
    assert c4 and r4["id"] != r1["id"]
    assert store.file_status(store.node(r1["id"])["files"][0]) == "modified"


def test_value_node_and_types(store):
    store.define_type("params", description="parameter set", require=["det"])
    rec, _, warn = store.add_node([], "params", value={"lifetime": 3.0})
    assert rec["id"].startswith("n-") and warn  # missing required attr
    store.define_type("frames", patterns=["sim/*.npz"])
    write("sim/x.npz", "zz")
    assert store.guess_type(["sim/x.npz"]) == "frames"
    r, _, _ = store.add_node(["sim/x.npz"])
    assert r["type"] == "frames"


def test_run_rerun_and_tool_change(store):
    write("in.txt", "3")
    script("double.py", "open(sys.argv[2],'w').write(str(2*int(open(sys.argv[1]).read())))\n")
    argv = [sys.executable, "double.py", "in.txt", "out.txt"]
    rc, e1 = runner.run(store, argv=argv, etype="double", inputs=[("x", ["in.txt"])],
                        outputs=[("y", ["out.txt"])], quiet=True)
    assert rc == 0 and open("out.txt").read() == "6"
    assert any(t["name"] == "script" for t in e1["tools"])
    rc, e2 = runner.run(store, argv=argv, etype="double", inputs=[("x", ["in.txt"])],
                        outputs=[("y", ["out.txt"])], quiet=True)
    assert e1["id"] != e2["id"] and e1["recipe"] == e2["recipe"]
    assert e1["outputs"] == e2["outputs"]
    # cosmetic change to the script: new recipe, same output node
    with open("double.py", "a") as fp:
        fp.write("# a comment\n")
    rc, e3 = runner.run(store, argv=argv, etype="double", inputs=[("x", ["in.txt"])],
                        outputs=[("y", ["out.txt"])], quiet=True)
    assert e3["recipe"] != e1["recipe"] and e3["outputs"] == e1["outputs"]
    rep = store.repro()
    assert any(r["what"] == "rerun" and r["verdict"] == "identical outputs" for r in rep)
    assert any(r["what"] == "tool change" and "cosmetic" in r["verdict"] for r in rep)


def test_failed_run_records_nothing(store):
    rc, e = runner.run(store, shell="exit 3", etype="fail", quiet=True)
    assert rc == 3 and e is None
    assert store.list_edges() == []


def test_trace_chain_and_report(store):
    write("p.json", '{"a": 1}')
    script("s1.py", "open(sys.argv[2],'w').write(open(sys.argv[1]).read()+'!')\n")
    script("s2.py", "open(sys.argv[2],'w').write(open(sys.argv[1]).read()+'?')\n")
    runner.run(store, argv=[sys.executable, "s1.py", "p.json", "d.txt"], etype="step1",
               inputs=[("cfg", ["p.json"])], outputs=[("data", ["d.txt"])], quiet=True)
    _, e2 = runner.run(store, argv=[sys.executable, "s2.py", "d.txt", "plot.png"], etype="step2",
                       inputs=[("data", ["d.txt"])], outputs=[("fig", ["plot.png"])], quiet=True)
    fig = e2["outputs"][0]["node"]
    g = trace.trace(store, fig)
    assert {e["type"] for e in g["edges"].values()} == {"step1", "step2"}
    txt = trace.render_text(g)
    assert "p.json" in txt and "s1.py" in txt
    md = trace.render_md(g)
    assert md.index("step1") < md.index("step2")
    assert "digraph" in trace.render_dot(g)
    down = trace.trace(store, g["root"] if False else store.find_node(["p.json"]), down=True)
    assert fig in down["nodes"]
    rep = trace.report(store, [fig])
    assert "![" in rep and "step1" in rep


def test_search_and_notes(store):
    write("notes/summary.md", "Electron lifetime looks long in this sample.")
    rec, _, _ = store.add_node(["notes/summary.md"], "summary", title="Lifetime summary")
    hits = store.search("lifetime")
    assert hits and hits[0][0] == rec["id"]
    store.annotate(rec["id"], {"attrs": {"det": "pdhd"}}, text="checked by hand")
    assert store.node(rec["id"])["attrs"]["det"] == "pdhd"
    assert store.list_nodes(attrs={"det": "pdhd"})[0]["id"] == rec["id"]
    assert store.search("hand")
    # a fresh index rebuilt from records agrees
    store.sync(full=True)
    assert store.node(rec["id"])["attrs"]["det"] == "pdhd"


def test_subset_link(store):
    write("o/a.txt", "a")
    write("o/b.txt", "b")
    big, _, _ = store.add_node(["o"], "bundle")
    small, _, _ = store.add_node(["o/a.txt"], "one")
    g = trace.trace(store, small["id"])
    assert big["id"] in g["nodes"]


def test_purge_plain(store):
    write("big.dat", "x" * 100)
    rec, _, _ = store.add_node(["big.dat"], "data")
    acts = store.purge(rec["id"], "space")
    assert acts[0][1] == "delete" and not os.path.exists("big.dat")
    n = store.node(rec["id"])
    assert store.file_status(n["files"][0]) == "missing"
    assert any(nt["event"] == "purge" for nt in store.notes(rec["id"]))


@pytest.mark.skipif(not shutil.which("git-annex"), reason="needs git-annex")
def test_purge_annex(store, tmp_path):
    subprocess.run(["git", "init", "-q"], check=True)
    subprocess.run(["git", "annex", "init", "-q", "test"], check=True)
    write("d/x.bin", "data" * 10)
    subprocess.run(["git", "annex", "add", "-q", "d/x.bin"], check=True)
    rec, _, _ = store.add_node(["d/x.bin"], "data")
    assert os.path.islink("d/x.bin")
    store.purge(rec["id"])
    assert not os.path.exists("d/x.bin") and os.path.islink("d/x.bin")
    n = store.node(rec["id"])
    assert store.file_status(n["files"][0]) == "absent"
    # identity survives: hashing the dangling link gives the same node
    assert store.find_node(["d/x.bin"]) == rec["id"]


class NL(list):
    """Minimal stand-in for a Snakemake Namedlist."""

    def __init__(self, items, names):
        super().__init__(items)
        self._names = names

    def items(self):
        for k, (s, e) in self._names.items():
            yield k, self[s] if e is None else self[s:e]


def test_smk_spec(store):
    wc = NL(["3ms"], {"lt": (0, None)})
    inp = NL(["cfg.jsonnet", "a.npz", "b.npz", "extra.txt"], {"cfg": (0, None), "depos": (1, 3)})
    out = NL(["o.npz"], {"frames": (0, None)})
    sp = json.loads(smk.spec("sim", wc, inp, out, in_types={"cfg": "config"}))
    assert sp["inputs"] == [["cfg", ["cfg.jsonnet"]], ["depos", ["a.npz", "b.npz"]],
                            [None, ["extra.txt"]]]
    assert sp["params"] == {"lt": "3ms"}


def test_cli_roundtrip(store):
    cli = CliRunner()
    write("in.txt", "1")
    r = cli.invoke(main, ["type", "add", "text", "-d", "plain text", "-p", "*.txt"])
    assert r.exit_code == 0, r.output
    r = cli.invoke(main, ["run", "-t", "copy", "-i", "src=in.txt", "-o", "dst=out.txt",
                          "-P", "k=v", "--", "cp", "in.txt", "out.txt"])
    assert r.exit_code == 0, r.output
    r = cli.invoke(main, ["ls", "-a", "k=v"])
    assert "out.txt" in r.output
    nid = r.output.split()[0]
    r = cli.invoke(main, ["trace", nid[:8]])
    assert "cp in.txt out.txt" in r.output
    r = cli.invoke(main, ["edge", "-t", "summary", "-k", "llm", "-i", nid, "-o", "s.md",
                          "--agent", "claude", "-m", "summarized"]) if write("s.md", "sum") else None
    assert r.exit_code == 0, r.output
    r = cli.invoke(main, ["search", "summarized"])
    assert "e-" in r.output
    r = cli.invoke(main, ["stats"])
    assert "copy" in r.output


def test_npz_container_only_difference(store):
    """Rewriting identical arrays (new zip timestamps) is reported as equal content."""
    import time
    import zipfile
    script("mk.py", "import zipfile,time\n"
           "z=zipfile.ZipFile(sys.argv[1],'w')\n"
           "z.writestr(zipfile.ZipInfo('a.npy', time.localtime()[:6]), b'same bytes')\n"
           "z.close()\n")
    argv = [sys.executable, "mk.py", "o.npz"]
    _, e1 = runner.run(store, argv=argv, etype="mk", outputs=[("o", ["o.npz"])], quiet=True)
    time.sleep(2.1)
    _, e2 = runner.run(store, argv=argv, etype="mk", outputs=[("o", ["o.npz"])], quiet=True)
    assert e1["outputs"] != e2["outputs"]
    rep = store.repro()
    assert any("by content" in r["verdict"] for r in rep), rep


def test_concurrent_runs(store, tmp_path):
    """Parallel provg processes (as Snakemake -j N) must not collide in the index."""
    write("in.txt", "x")
    procs = []
    for i in range(8):
        procs.append(subprocess.Popen(
            [sys.executable, "-m", "provgraph.cli", "run", "-t", "cp", "-i", "a=in.txt",
             "-o", f"b=out{i}.txt", "--", "cp", "in.txt", f"out{i}.txt"],
            stderr=subprocess.PIPE, text=True))
    errs = [p.communicate()[1] for p in procs]
    assert all(p.returncode == 0 for p in procs), errs
    store.sync()
    assert len(store.list_edges()) == 8


def test_collect_link(store):
    """A node gathering per-file outputs traces back to their producers."""
    for i in range(3):
        write(f"in{i}.txt", str(i))
        runner.run(store, argv=["cp", f"in{i}.txt", f"c{i}.txt"], etype="cp",
                   inputs=[("a", [f"in{i}.txt"])], outputs=[("b", [f"c{i}.txt"])], quiet=True)
    _, e = runner.run(store, shell="cat c0.txt c1.txt c2.txt > all.txt", etype="cat",
                      inputs=[("parts", ["c0.txt", "c1.txt", "c2.txt"])],
                      outputs=[("all", ["all.txt"])], quiet=True)
    g = trace.trace(store, e["outputs"][0]["node"])
    types = [x["type"] for x in g["edges"].values()]
    assert "collect" in types and types.count("cp") == 3

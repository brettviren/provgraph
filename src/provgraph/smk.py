"""!
@file smk.py
@brief Snakemake instrumentation.

A shell rule records itself by running its command under `provg run` with a
spec built from the rule's named inputs/outputs and wildcards:

@code
from provgraph.smk import prov

rule sim:
    input:  cfg="cfg/sim.jsonnet", depos="depos/{trk}.npz"
    output: frames="sim/{trk}-{lt}.npz"
    params: prov=prov("wct-sim", in_types={"cfg": "wct-config", "depos": "depos"},
                      out_types={"frames": "frames"}, env=["WIRECELL_PATH"])
    shell:  "provg run --spec {params.prov:q} -- wire-cell -c {input.cfg} ..."
@endcode

Wildcards become edge params (part of the recipe) and attrs of the output
nodes, so `provg ls -t frames -a lt=3ms` works.  Named inputs/outputs give
edge roles and, through in_types/out_types, node types; a wildcard
{type} is not needed.  Unnamed inputs/outputs become one node each.

For `script:` rules, call record(snakemake, ...) at the end of the script.
"""

import json
import os


def _groups(namedlist):
    """!
    @brief Split a Snakemake Namedlist into [(role, [paths])].

    Named entries keep their name; every remaining entry is its own group
    with role None (provg assigns in0/out0 ...).
    """
    names = getattr(namedlist, "_names", {}) or {}
    covered = set()
    out = []
    items = list(namedlist)
    for name, (start, end) in names.items():
        end = start + 1 if end is None else end
        covered |= set(range(start, end))
        out.append((name, [str(p) for p in items[start:end]]))
    for i, p in enumerate(items):
        if i not in covered:
            out.append((None, [str(p)]))
    return out


def spec(etype, wildcards, input, output, in_types=None, out_types=None, tools=(),
         versions=None, env=(), note=None, attrs=None):
    """!
    @brief Build the JSON spec string consumed by `provg run --spec`.
    """
    wc = {k: str(v) for k, v in dict(wildcards.items()).items()} if wildcards else {}
    params = dict(wc)
    params.update(attrs or {})
    d = {"type": etype,
         "inputs": _groups(input), "outputs": _groups(output),
         "in_types": in_types or {}, "out_types": out_types or {},
         "tools": [list(t) if not isinstance(t, str) else [os.path.basename(t), t] for t in tools],
         "versions": versions or {}, "env": list(env), "params": params, "note": note}
    return json.dumps(d, separators=(",", ":"))


def prov(etype, **kw):
    """!
    @brief A Snakemake params function producing a provg run spec.

    @param etype edge type name
    @param kw in_types, out_types (role -> node type), tools ([path] or
           [(name, path)]), versions (dict), env (variable names), note,
           attrs (extra params)
    """
    def fn(wildcards, input, output):
        return spec(etype, wildcards, input, output, **kw)
    return fn


def record(snakemake, etype, in_types=None, out_types=None, tools=(), versions=None,
           note=None, by=None):
    """!
    @brief Record a `script:` rule from inside its Python script.

    The running script itself is recorded as a tool.  Call it after all
    outputs are written.
    """
    import __main__
    from .store import Store
    from .runner import hash_tools, resolve_inputs, make_outputs
    store = Store()
    wc = {k: str(v) for k, v in dict(snakemake.wildcards.items()).items()}
    ins, _ = resolve_inputs(store, _groups(snakemake.input), in_types or {})
    outs, _ = make_outputs(store, _groups(snakemake.output), out_types or {}, wc, by=by)
    pairs = [(os.path.basename(t), t) if isinstance(t, str) else tuple(t) for t in tools]
    script = getattr(__main__, "__file__", None)
    if script and os.path.exists(script):
        pairs.append(("script", script))
    return store.add_edge(etype, "command", inputs=ins, outputs=outs,
                          command={"script": snakemake.rule}, tools=hash_tools(store, pairs),
                          versions=versions, params=wc, note=note, by=by,
                          agent=f"snakemake:{snakemake.rule}")

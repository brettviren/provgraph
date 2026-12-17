# provgraph: a provenance graph for R&D results

`provg` keeps a graph of **information nodes** (typed sets of files, or small
inline values) joined by **edges** (the transformations that made them: a
command line, an LLM or human summary, a hand-made figure).  Any node can be
traced back to its sources, listed, searched, and turned into
technote/slide content that carries its provenance.

`provg` is a store, not a workflow engine.  It records what it is told.
Completeness comes from running reproducible work through Snakemake rules
that call `provg run`.

## Concepts

- **Store root**: a directory tree, best a DataLad dataset, holding the data
  and `.provg/`.  Records are in `.provg/records/{node,edge,note,type}/`:
  small JSON files that are written once and never changed.  Commit them
  (`provg save` runs `datalad save`).  `.provg/index.sqlite` is a derived
  index (graph tables, full-text search, a file-hash cache), rebuilt by
  `provg reindex --full`.
- **Node**: `{type, files: [(path, sha256)], value}` plus annotations
  (title, summary, attrs).  Its ID (`n-…`) is a hash of type, file content
  and value.  Producing identical content again gives the *same* node.
  Paths are relative to the root; files outside it are recorded with
  absolute paths as external.  A git-annex symlink's hash comes from its
  key, so a node keeps its identity after its content is dropped.
- **Edge**: inputs → outputs with a kind (`command`, `llm`, `human`,
  `structural`, `other`), a type, the command, **tools** (hashed executables,
  scripts, directories), versions, env and params.  The **recipe** hash
  covers all of that plus the input node IDs.  Each execution is its own
  edge (`e-…`), so:
  - same recipe, same outputs: a faithful rerun;
  - same recipe, different outputs: nondeterminism, or inputs that were not
    captured;
  - changed tool, same outputs: a cosmetic change;
  - changed tool, different outputs: a change that matters.

  `provg repro` reports these cases.
- **Structural edges** are added automatically when a new node's files are a
  subset of an existing node's (`select`), or the same files under another
  type (`alias`).  A trace through a file picked out of a bigger output
  still reaches its producer.
- **Types** are named with `provg type add` (a description, path globs that
  recognize nodes, expected attrs).  Undefined types are allowed and give a
  warning, or are refused with `provg init --strict-types`.  A node with no
  type given is recognized from its paths, else typed `adhoc`.
- **Notes** annotate nodes and edges (title, summary, attrs, free text) and
  log events such as `purge`.

## Quick start

```sh
provg init /data/…/myrd            # or inside an existing datalad dataset
cd /data/…/myrd
provg type add depos -d "WCT depo file" -p 'depos/*.npz'
provg type add gen-sim --edge -d "WCT gen simulation job"

# Run and record (inputs become nodes before, outputs after; the program
# and the interpreter's script are hashed automatically):
provg run -t gen-sim -i cfg=cfg/sim.jsonnet -i depos=depos/t1.npz \
          -o frames=sim/t1.npz --out-type frames=frames -P lifetime=3ms \
          --tool wct-lib=$PREFIX/lib --env WIRECELL_PATH \
          -- wire-cell -c cfg/sim.jsonnet -A input=depos/t1.npz -A output=sim/t1.npz

# Hand-made or LLM-made information:
provg add notes/obs1.md -t summary --title "Pulse width vs drift"
provg edge -t summarize -k llm --agent claude -i n-1234 -i n-5678 \
          -o notes/obs1.md -m "read the two scan plots and wrote the summary"

provg ls -t frames -a lifetime=3ms     # list
provg search 'lifetime NEAR width'     # sqlite FTS5 query
provg show n-12ab                      # files (with state), made by / used by, notes
provg trace n-12ab                     # back to the sources (text | dot | md | json)
provg trace n-12ab --down              # what was derived from it
provg report n-fig1 n-fig2 -o tn/sec.md  # figures + captions + provenance appendix
provg purge n-big --reason "space"     # drop content, keep records
provg fetch n-big                      # get it back (if annexed elsewhere)
provg status -t frames                 # ok | modified | absent | missing
provg sql 'select type, count(*) from nodes group by 1'
```

IDs may be shortened to any unique prefix.

## Snakemake

Shell rules wrap their command in `provg run` with a spec built from the
rule's named inputs, outputs and wildcards:

```python
from provgraph.smk import prov

rule sim:
    input:  cfg="cfg/sim.jsonnet", depos="depos/{trk}.npz"
    output: frames="sim/{trk}-lt{lt}.npz"
    params: prov=prov("gen-sim", in_types={"cfg": "wct-config", "depos": "depos"},
                      out_types={"frames": "frames"}, env=["WIRECELL_PATH"])
    shell:  "provg run --spec {params.prov:q} --agent snakemake:{rule} -- "
            "wire-cell -c {input.cfg} -A input={input.depos} -A output={output.frames}"
```

Wildcards become edge params (part of the recipe) and attrs on the output
nodes.  Named inputs/outputs become roles, and unnamed ones become one node
each.  A `script:` rule calls `provgraph.smk.record(snakemake, "type", ...)`
at the end of its script.

## Purging and identity

`provg purge` drops annexed content (`git annex drop --force`), deletes
untracked plain files, and leaves alone files committed to git or outside
the root.  The node, its edges and its hashes remain, so traces still
work, and a re-run that reproduces the content links back to the same node.

## Records and the index

Several processes (parallel Snakemake jobs, agents) can write at once:
records are separate files written atomically, and the index uses sqlite
WAL with a long busy timeout.  Records arriving by `git pull` are indexed
on the next read command or by `provg reindex`.

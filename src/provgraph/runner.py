"""!
@file runner.py
@brief Run a command and record it as an edge (`provg run`).

Inputs are resolved to nodes before the command runs, tools are hashed, the
command runs with inherited stdio, and on success the outputs become nodes
and the execution an edge.  A failed command records nothing (unless asked)
and its exit code is passed on.
"""

import os
import re
import shlex
import shutil
import subprocess
import sys

from .store import ProvError, now

## Executables whose first file argument is the real program.
INTERPRETERS = re.compile(r"^(python[\d.]*|bash|sh|zsh|perl|Rscript|julia|node|ruby|"
                          r"jsonnet|gojsonnet|snakemake)$")

## Shell control tokens separating commands in a --shell string.
SHELL_SEP = {"|", "||", "&&", ";", "&"}


def which_real(prog):
    """!
    @brief Resolve a program name to the real path of its file, or None.
    """
    p = prog if os.sep in prog else shutil.which(prog)
    if p and os.path.isfile(p):
        return os.path.realpath(p)
    return None


def detect_tools(argv, exclude=()):
    """!
    @brief Guess the programs a command runs.

    The first word (resolved on PATH) and, for an interpreter, its first
    non-option argument that is a file.  Paths in exclude (inputs and
    outputs) are skipped.
    @return list of (name, path)
    """
    out = []
    words = [w for w in argv if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w)]
    if not words:
        return out
    exe = which_real(words[0])
    if exe:
        out.append((os.path.basename(words[0]), exe))
    if INTERPRETERS.match(os.path.basename(words[0])):
        for w in words[1:]:
            if w.startswith("-"):
                if w in ("-m", "-c", "-e"):
                    break
                continue
            ap = os.path.realpath(w)
            if os.path.isfile(w) and ap not in exclude:
                out.append(("script", ap))
            break
    return out


def detect_shell_tools(script, exclude=()):
    """!
    @brief detect_tools() over each simple command in a shell string.
    """
    try:
        lex = shlex.shlex(script, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        toks = list(lex)
    except ValueError:
        return []
    out = []
    cur = []
    for t in toks + [";"]:
        if t in SHELL_SEP or set(t) <= set("|&;()<>"):
            if cur:
                out += detect_tools(cur, exclude)
            cur = []
        else:
            cur.append(t)
    seen = set()
    uniq = []
    for name, path in out:
        if path not in seen:
            seen.add(path)
            uniq.append((name, path))
    return uniq


def parse_io(items):
    """!
    @brief Parse --input/--output values.

    Each item is "ROLE=PATH[,PATH...]", a node ID or a path.  Unnamed
    items get roles in0, in1 ... (set by the caller).
    @return list of (role or None, [paths] or node ID str)
    """
    out = []
    for it in items:
        role = None
        m = re.match(r"^([A-Za-z_][\w.-]*)=(.*)$", it)
        if m and not os.path.exists(it):
            role, it = m.group(1), m.group(2)
        if re.match(r"^n-[0-9a-f]{4,16}$", it):
            out.append((role, it))
        else:
            out.append((role, [p for p in it.split(",") if p]))
    return out


def resolve_inputs(store, items, types, attrs=None, prefix="in"):
    """!
    @brief Resolve parsed IO items to (role, node id) for inputs.
    @param types dict role -> node type
    """
    res = []
    warn = []
    for i, (role, val) in enumerate(items):
        role = role or f"{prefix}{i}"
        if isinstance(val, str):
            res.append((role, store.resolve(val)))
            continue
        nid, w = store.node_for(val, types.get(role))
        warn += w
        res.append((role, nid))
    return res, warn


def make_outputs(store, items, types, attrs=None, by=None):
    """!
    @brief Create (or find) output nodes.  Missing outputs are an error.
    """
    res = []
    warn = []
    for i, (role, val) in enumerate(items):
        role = role or f"out{i}"
        if isinstance(val, str):
            raise ProvError("outputs must be paths, not node IDs")
        for p in val:
            if not os.path.lexists(p):
                raise ProvError(f"declared output missing: {p}")
        rec, _, w = store.add_node(val, types.get(role), attrs=attrs or None, by=by)
        warn += w
        res.append((role, rec["id"]))
    return res, warn


def hash_tools(store, pairs):
    """!
    @brief [(name, path)] -> tool entries with sha256 (files or directories).
    """
    out = []
    for name, path in pairs:
        if not os.path.exists(path):
            raise ProvError(f"tool not found: {path}")
        digest, _ = store.hasher.tree(path)
        out.append({"name": name, "path": os.path.realpath(path), "sha256": digest})
    return out


def run(store, argv=None, shell=None, etype="adhoc", inputs=(), outputs=(), in_types=None,
        out_types=None, tools=(), auto_tools=True, versions=None, env_keys=(), params=None,
        out_attrs=None, note=None, by=None, agent=None, record_failed=False, quiet=False):
    """!
    @brief Run a command and record it.

    @param argv command words, or None with shell
    @param shell a bash command string
    @param inputs, outputs parsed IO items (see parse_io)
    @param tools explicit [(name, path)]
    @param env_keys environment variable names whose values join the recipe
    @param params dict of parameters (eg Snakemake wildcards) for the recipe
    @param out_attrs attrs set on output nodes
    @return (exit code, edge record or None)
    """
    if not argv and not shell:
        raise ProvError("nothing to run")
    warn = [store.check_type(etype, "edge")]
    ins, w = resolve_inputs(store, inputs, in_types or {})
    warn += w
    io_paths = set()
    for _, val in list(inputs) + list(outputs):
        if not isinstance(val, str):
            io_paths |= {os.path.realpath(p) for p in val}
    pairs = list(tools)
    if auto_tools:
        pairs += (detect_shell_tools(shell, io_paths) if shell
                  else detect_tools(argv, io_paths))
    seen = set()
    pairs = [p for p in pairs if not (p[1] in seen or seen.add(p[1]))]
    tool_entries = hash_tools(store, pairs)
    env = {k: os.environ.get(k) for k in env_keys}
    cwd, _ = store.relpath(os.getcwd())
    started = now(True)
    if shell:
        rc = subprocess.call(["bash", "-c", shell])
        command = {"shell": shell}
    else:
        rc = subprocess.call(argv)
        command = {"argv": list(argv)}
    ended = now(True)
    if rc != 0 and not record_failed:
        return rc, None
    outs = []
    if rc == 0:
        outs, w = make_outputs(store, outputs, out_types or {}, out_attrs, by=by)
        warn += w
    edge = store.add_edge(etype, "command", inputs=ins, outputs=outs, command=command,
                          cwd=cwd or ".", tools=tool_entries, versions=versions, env=env,
                          params=params, note=note, by=by, agent=agent, started=started,
                          ended=ended, exit=rc)
    if not quiet:
        for w in warn:
            if w:
                print(f"provg: warning: {w}", file=sys.stderr)
        print(f"provg: {edge['id']} [{etype}] {len(ins)} in -> {len(outs)} out", file=sys.stderr)
    return rc, edge

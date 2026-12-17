"""!
@file hashing.py
@brief Content hashing of files, directory trees and canonical JSON.

Files are identified by the SHA-256 of their content.  A git-annex symlink
carries its key (SHA256 or SHA256E backend), so its hash is read from the
link target without reading the content.  That also works after the content
has been dropped, which is what lets a purged node keep its identity.
"""

import hashlib
import json
import os
import re

## Regex matching a git-annex SHA256(E) key in a symlink target.
ANNEX_KEY = re.compile(r"SHA256E?-s(\d+)--([0-9a-f]{64})")

## Directory names never descended into when a directory is expanded.
SKIP_DIRS = {".git", ".provg", ".snakemake", "__pycache__", ".datalad"}


def canonical(obj):
    """!
    @brief Serialize obj as canonical JSON (sorted keys, no whitespace).
    @param obj Any JSON-serializable value.
    @return str
    """
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_bytes(data):
    """!
    @brief Hex SHA-256 of bytes or str.
    """
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def sha256_json(obj):
    """!
    @brief Hex SHA-256 of the canonical JSON form of obj.
    """
    return sha256_bytes(canonical(obj))


def annex_key(path):
    """!
    @brief Return (sha256, size) from a git-annex symlink, else None.
    @param path A file path, possibly a symlink into .git/annex/objects.
    """
    if not os.path.islink(path):
        return None
    target = os.readlink(path)
    if ".git/annex/objects" not in target and "annex/objects" not in target:
        return None
    m = ANNEX_KEY.search(os.path.basename(target))
    if not m:
        return None
    return m.group(2), int(m.group(1))


def sha256_file(path, bufsize=1 << 20):
    """!
    @brief Hex SHA-256 of a file's content, read in chunks.
    """
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        while True:
            chunk = fp.read(bufsize)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def content_digest(path):
    """!
    @brief Container-independent digest of a file's content, or None.

    For .npz/.zip archives: SHA-256 over the sorted (member name, member
    bytes), ignoring zip timestamps and compression, so that rewriting the
    same arrays gives the same digest.  Other files: None (their sha256 is
    already content-only).
    """
    import zipfile
    if os.path.splitext(path)[1].lower() not in (".npz", ".zip") or not os.path.exists(path):
        return None
    try:
        h = hashlib.sha256()
        with zipfile.ZipFile(path) as zf:
            for name in sorted(zf.namelist()):
                h.update(name.encode() + b"\0")
                with zf.open(name) as fp:
                    while True:
                        chunk = fp.read(1 << 20)
                        if not chunk:
                            break
                        h.update(chunk)
        return h.hexdigest()
    except (zipfile.BadZipFile, OSError):
        return None


def expand(path):
    """!
    @brief Expand a path into a sorted list of file paths.

    A file gives itself; a directory gives every file below it, skipping
    SKIP_DIRS.  Dangling git-annex symlinks count as files.
    """
    if os.path.isdir(path) and not os.path.islink(path):
        out = []
        for dirpath, dirnames, filenames in os.walk(path):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for fn in filenames:
                out.append(os.path.join(dirpath, fn))
        return sorted(out)
    return [path]


class Hasher:
    """!
    @brief File hasher with an optional persistent cache.

    The cache maps (real path, size, mtime_ns, inode) to a digest so that
    repeatedly hashing tools and large inputs is cheap.  It is any object
    with get(key) and put(key, digest), normally the store's sqlite index.
    """

    def __init__(self, cache=None):
        """!
        @param cache Object with get(tuple)->str|None and put(tuple, str).
        """
        self.cache = cache

    def file(self, path):
        """!
        @brief Return (sha256, size) of a file, or raise FileNotFoundError.
        """
        ak = annex_key(path)
        if ak:
            return ak
        st = os.stat(path)          # follows symlinks; raises if dangling
        key = (os.path.realpath(path), st.st_size, st.st_mtime_ns, st.st_ino)
        if self.cache is not None:
            got = self.cache.get(key)
            if got:
                return got, st.st_size
        digest = sha256_file(path)
        if self.cache is not None:
            self.cache.put(key, digest)
        return digest, st.st_size

    def tree(self, path):
        """!
        @brief Hash a file or a directory tree.

        A directory's hash is that of the canonical list of (relative path,
        sha256) of its files.
        @return (sha256, total size)
        """
        if not (os.path.isdir(path) and not os.path.islink(path)):
            return self.file(path)
        entries = []
        total = 0
        for fn in expand(path):
            digest, size = self.file(fn)
            entries.append([os.path.relpath(fn, path), digest])
            total += size
        return sha256_json(entries), total

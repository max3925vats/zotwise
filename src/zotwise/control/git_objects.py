"""A commit's top-level folders, read from the repository's object files: whether two commits differ in the code a
process loads (`src/`, `scripts/`), without running git, so the status stays a read of files.

Git stores each object either loose (`objects/ab/cdef...`, zlib-compressed) or in a pack (`objects/pack/*.pack`,
found through its `.idx`), where it may be stored as a delta against another object. Only what a commit and its
root tree need is read: a commit's first line names its tree, and a tree lists each entry's mode, name and id. A
folder's id changes exactly when something under it changed, so comparing two ids compares the whole folder.

Anything that cannot be read (another object format, an alternates file, a damaged pack) gives None: the caller
then cannot tell, and says so its own way.
"""

import mmap
import struct
import zlib
from pathlib import Path
from typing import Dict, List, Optional, Tuple

__all__ = ["folder_ids"]

_COMMIT, _TREE, _BLOB, _TAG, _OFS_DELTA, _REF_DELTA = 1, 2, 3, 4, 6, 7
_NAMES = {b"commit": _COMMIT, b"tree": _TREE, b"blob": _BLOB, b"tag": _TAG}
_IDX_MAGIC = b"\xfftOc"
_CHUNK = 1 << 16
# Git deltifies chains up to 50 deep by default; a longer one is a damaged pack, not a deeper chain.
_MAX_DEPTH = 1000


class _Unreadable(Exception):
    pass


def _inflate(buf: "mmap.mmap | bytes", pos: int) -> bytes:
    """The zlib stream starting at pos, inflated; a pack entry gives no compressed length, so read until it ends."""
    d = zlib.decompressobj()
    out = []
    while not d.eof:
        chunk = buf[pos:pos + _CHUNK]
        if not chunk:
            raise _Unreadable("truncated object")
        out.append(d.decompress(chunk))
        pos += len(chunk)
    return b"".join(out)


def _varint(data: bytes, pos: int) -> Tuple[int, int]:
    value = shift = 0
    while True:
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return value, pos


def _apply_delta(base: bytes, delta: bytes) -> bytes:
    """A delta's instructions: copy a span of the base, or insert the bytes that follow."""
    _, pos = _varint(delta, 0)          # the base's size
    size, pos = _varint(delta, pos)
    out = bytearray()
    while pos < len(delta):
        op = delta[pos]
        pos += 1
        if op & 0x80:
            offset = length = 0
            for i in range(4):
                if op & (1 << i):
                    offset |= delta[pos] << (8 * i)
                    pos += 1
            for i in range(3):
                if op & (0x10 << i):
                    length |= delta[pos] << (8 * i)
                    pos += 1
            out += base[offset:offset + (length or 0x10000)]
        elif op:
            out += delta[pos:pos + op]
            pos += op
        else:
            raise _Unreadable("bad delta")
    if len(out) != size:
        raise _Unreadable("delta size")
    return bytes(out)


class _Pack:
    def __init__(self, idx: Path, pack: Path) -> None:
        self.idx = idx.read_bytes()
        if self.idx[:4] != _IDX_MAGIC or struct.unpack(">I", self.idx[4:8])[0] != 2:
            raise _Unreadable("pack index version")
        self.fanout = struct.unpack(">256I", self.idx[8:8 + 1024])
        self.count = self.fanout[255]
        with open(pack, "rb") as f:
            self.data = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)

    def offset(self, sha: bytes) -> Optional[int]:
        lo = self.fanout[sha[0] - 1] if sha[0] else 0
        hi = self.fanout[sha[0]]
        base = 8 + 1024
        while lo < hi:
            mid = (lo + hi) // 2
            found = self.idx[base + 20 * mid:base + 20 * mid + 20]
            if found == sha:
                at = base + 24 * self.count + 4 * mid
                small = struct.unpack(">I", self.idx[at:at + 4])[0]
                if not small & 0x80000000:
                    return int(small)
                big = base + 28 * self.count + 8 * (small & 0x7FFFFFFF)
                return int(struct.unpack(">Q", self.idx[big:big + 8])[0])
            if found < sha:
                lo = mid + 1
            else:
                hi = mid
        return None


class _Objects:
    def __init__(self, objects: Path) -> None:
        self.objects = objects
        self.packs: List[_Pack] = []
        for idx in sorted((objects / "pack").glob("*.idx")):
            pack = idx.with_suffix(".pack")
            if pack.is_file():
                self.packs.append(_Pack(idx, pack))

    def read(self, sha: bytes, depth: int = 0) -> Tuple[int, bytes]:
        if depth > _MAX_DEPTH:
            raise _Unreadable("delta chain")
        hexsha = sha.hex()
        loose = self.objects / hexsha[:2] / hexsha[2:]
        if loose.is_file():
            raw = zlib.decompress(loose.read_bytes())
            head, _, body = raw.partition(b"\0")
            kind = _NAMES.get(head.split(b" ", 1)[0])
            if kind is None:
                raise _Unreadable("object type")
            return kind, body
        for pack in self.packs:
            at = pack.offset(sha)
            if at is not None:
                return self._entry(pack, at, depth)
        raise _Unreadable(f"no object {hexsha}")

    def _entry(self, pack: _Pack, at: int, depth: int) -> Tuple[int, bytes]:
        data = pack.data
        byte = data[at]
        kind, pos = (byte >> 4) & 7, at + 1
        while byte & 0x80:
            byte = data[pos]
            pos += 1
        if kind == _OFS_DELTA:
            byte = data[pos]
            pos += 1
            back = byte & 0x7F
            while byte & 0x80:
                byte = data[pos]
                pos += 1
                back = ((back + 1) << 7) | (byte & 0x7F)
            base_kind, base = self._entry(pack, at - back, depth + 1)
            return base_kind, _apply_delta(base, _inflate(data, pos))
        if kind == _REF_DELTA:
            base_kind, base = self.read(bytes(data[pos:pos + 20]), depth + 1)
            return base_kind, _apply_delta(base, _inflate(data, pos + 20))
        if kind not in (_COMMIT, _TREE, _BLOB, _TAG):
            raise _Unreadable("pack entry type")
        return kind, _inflate(data, pos)

    def close(self) -> None:
        for pack in self.packs:
            pack.data.close()


def _tree_entries(body: bytes) -> Dict[str, str]:
    """A tree's entries: name to object id (hex)."""
    out: Dict[str, str] = {}
    pos = 0
    while pos < len(body):
        space = body.index(b" ", pos)
        nul = body.index(b"\0", space)
        out[body[space + 1:nul].decode("utf-8", "replace")] = body[nul + 1:nul + 21].hex()
        pos = nul + 21
    return out


def folder_ids(objects: Path, commit: str, names: Tuple[str, ...]) -> Optional[Dict[str, Optional[str]]]:
    """The object id of each named top-level folder in this commit's tree (None for one the commit lacks), or None
    when the commit or its tree cannot be read."""
    try:
        store = _Objects(objects)
    except (OSError, ValueError, struct.error, _Unreadable):
        return None
    try:
        kind, body = store.read(bytes.fromhex(commit))
        if kind != _COMMIT or not body.startswith(b"tree "):
            return None
        tree = body[5:45].decode("ascii")
        kind, body = store.read(bytes.fromhex(tree))
        if kind != _TREE:
            return None
        entries = _tree_entries(body)
        return {name: entries.get(name) for name in names}
    except (OSError, ValueError, IndexError, struct.error, zlib.error, _Unreadable):
        return None
    finally:
        store.close()

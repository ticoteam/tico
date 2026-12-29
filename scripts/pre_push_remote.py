"""Check the outgoing commit on a disposable Actions runner before the branch exists there."""

import base64
import difflib
import hashlib
import os
import re
import struct
import subprocess
import sys
import zlib

import remote

DISPATCH_LIMIT = 64000
MAX_COPY_CHUNK = 0x10000
MAX_DELTA_BASE = 0x100000000


def _varint(value):
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _obj_header(obj_type, size):
    out = bytearray([(obj_type << 4) | (size & 0x0F)])
    size >>= 4
    while size:
        out[-1] |= 0x80
        out.append(size & 0x7F)
        size >>= 7
    return bytes(out)


def _git_delta(old_bytes, new_bytes):
    """Build a Git REF_DELTA instruction stream transforming old_bytes into new_bytes."""
    old_lines = old_bytes.splitlines(keepends=True)
    new_lines = new_bytes.splitlines(keepends=True)
    old_off = [0]
    for line in old_lines:
        old_off.append(old_off[-1] + len(line))
    new_off = [0]
    for line in new_lines:
        new_off.append(new_off[-1] + len(line))

    delta = bytearray()
    delta.extend(_varint(len(old_bytes)))
    delta.extend(_varint(len(new_bytes)))

    def emit_insert(chunk):
        mv = memoryview(chunk)
        for idx in range(0, len(mv), 127):
            part = mv[idx : idx + 127]
            delta.append(len(part))
            delta.extend(part)

    def emit_copy(off, size):
        while size > 0:
            chunk = min(size, MAX_COPY_CHUNK)
            op = 0x80
            args = bytearray()
            for shift, bit in ((0, 1), (8, 2), (16, 4), (24, 8)):
                byte = (off >> shift) & 0xFF
                if byte:
                    op |= bit
                    args.append(byte)
            # In Git's delta format, a copy length of 0x10000 is encoded as 0 (no size bytes).
            enc_size = 0 if chunk == MAX_COPY_CHUNK else chunk
            for shift, bit in ((0, 0x10), (8, 0x20), (16, 0x40)):
                byte = (enc_size >> shift) & 0xFF
                if byte:
                    op |= bit
                    args.append(byte)
            delta.append(op)
            delta.extend(args)
            off += chunk
            size -= chunk

    cur_new = 0
    for i, j, count in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_matching_blocks():
        ins_end = new_off[j]
        if ins_end > cur_new:
            emit_insert(new_bytes[cur_new:ins_end])
        if count > 0:
            copy_start = old_off[i]
            copy_len = old_off[i + count] - copy_start
            if copy_len > 0:
                emit_copy(copy_start, copy_len)
            cur_new = new_off[j + count]
    return bytes(delta)


def _base_blobs(base, head):
    """Map every modified blob OID in base..head to its path's blob OID at base."""
    base_tree = subprocess.run(["git", "ls-tree", "-r", "-z", base], capture_output=True, check=True).stdout
    at_base = {}
    for entry in base_tree.split(b"\0"):
        if not entry:
            continue
        meta, _, path = entry.partition(b"\t")
        parts = meta.split(b" ")
        if len(parts) == 3 and parts[1] == b"blob":
            at_base[path] = parts[2].decode("ascii")
    revs = subprocess.run(["git", "rev-list", "--objects", f"{base}..{head}"], capture_output=True, check=True).stdout
    base_for = {}
    for line in revs.splitlines():
        oid, _, path = line.partition(b" ")
        if not path:
            continue
        old_oid = at_base.get(path)
        new_oid = oid.decode("ascii")
        if old_oid and old_oid != new_oid:
            base_for[new_oid] = old_oid
    return base_for


def _shrink_thin_pack(base, head, pack):
    """Rewrite undelta'd modified blobs in a v2 thin pack as REF_DELTAs against base.

    git pack-objects --revs --thin can omit a preferred base on large files, emitting the whole blob instead of a
    delta. Only blobs whose path already exists at base are rewritten, and only when the REF_DELTA entry is smaller.
    """
    if len(pack) < 32 or pack[:4] != b"PACK":
        return pack
    _, version, count = struct.unpack(">4sII", pack[:12])
    if version != 2:
        return pack
    base_for = _base_blobs(base, head)
    if not base_for:
        return pack

    off = 12
    entries = []
    changed = False
    for _ in range(count):
        start = off
        byte = pack[off]
        off += 1
        obj_type = (byte >> 4) & 7
        while byte & 0x80:
            byte = pack[off]
            off += 1
        if obj_type == 6:
            # OFS_DELTA offsets depend on preceding entry byte lengths; leave the pack untouched.
            return pack
        if obj_type == 7:
            off += 20
        decompressor = zlib.decompressobj()
        raw = decompressor.decompress(pack[off:])
        off += len(pack[off:]) - len(decompressor.unused_data)
        entry = pack[start:off]
        if obj_type == 3 and raw:
            oid = hashlib.sha1(b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw).hexdigest()
            old_oid = base_for.get(oid)
            if old_oid:
                old_bytes = subprocess.run(["git", "cat-file", "blob", old_oid], capture_output=True, check=True).stdout
                if old_bytes and len(old_bytes) < MAX_DELTA_BASE:
                    delta = _git_delta(old_bytes, raw)
                    candidate = _obj_header(7, len(delta)) + bytes.fromhex(old_oid) + zlib.compress(delta)
                    if len(candidate) < len(entry):
                        entry = candidate
                        changed = True
        entries.append(entry)
    if not changed or off != len(pack) - 20:
        return pack
    body = pack[:12] + b"".join(entries)
    return body + hashlib.sha1(body).digest()


def command(base, head):
    # The workflow checks out base with full history. Supply only the missing Git objects,
    # including commits, so diff-based checks see the exact HEAD even for a non-current branch.
    pack = subprocess.run(
        ["git", "pack-objects", "--threads=1", "--revs", "--thin", "--stdout"],
        input=f"{head}\n^{base}\n".encode(),
        capture_output=True,
        check=True,
    ).stdout
    payload = base64.b64encode(pack).decode("ascii")
    if len(payload) > DISPATCH_LIMIT:
        pack = _shrink_thin_pack(base, head, pack)
        payload = base64.b64encode(pack).decode("ascii")
    if len(payload) > DISPATCH_LIMIT:
        raise SystemExit("pre-push: change exceeds the Actions dispatch limit. Split the push into smaller changes.")
    return [
        "bash",
        "-euo",
        "pipefail",
        "-c",
        f"""git update-ref refs/remotes/origin/main {remote.git("rev-parse", "origin/main")}
echo {payload} | base64 -d | git index-pack --stdin --fix-thin
git checkout --detach {head}
test "$(git rev-parse HEAD)" = {head}
bash scripts/check.sh""",
    ]


def main(repo, destination, *heads):
    # Actions inputs and artifacts can be public. Never send a fork's commits to the upstream repository.
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or destination.removesuffix(".git") not in (
        f"https://github.com/{repo}",
        f"git@github.com:{repo}",
        f"ssh://git@github.com/{repo}",
    ):
        raise SystemExit("pre-push: push URL does not match tico.prePushRepo. Refusing to upload commits.")
    os.environ["GH_REPO"] = f"github.com/{repo}"
    # Match scripts/remote.py: an explicit 8 selects the CI pool even when hosted runners are enabled.
    cpus = os.environ.get("TICO_REMOTE_CPUS", "4")
    if cpus not in ("4", "8"):
        raise SystemExit("TICO_REMOTE_CPUS must be 4 or 8")
    for ref in dict.fromkeys(heads):
        head = remote.git("rev-parse", "--verify", f"{ref}^{{commit}}")
        base = remote.git("merge-base", "origin/main", head)
        code, _ = remote.run(command(base, head), ref=base, setup="rust", cpus=cpus, minutes=15, pre_push_head=head)
        if code != 0:
            raise SystemExit(code if code is not None else remote.EX_NO_RESULT)


if __name__ == "__main__":
    main(*sys.argv[1:])

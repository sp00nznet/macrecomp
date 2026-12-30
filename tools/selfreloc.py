#!/usr/bin/env python3
"""Read an application whose segments relocate themselves at start-up.

Some 68k linkers do not leave the jump table in CODE 0. CODE 0 holds the A5
world header and a single entry for CODE 1, and the start-up code in CODE 1

  * unpacks DATA 0 into the A5 world: globals below A5 and the jump table above
    it, whose entries hold offsets into their segments;
  * adds a base to longwords listed in relocation tables: one set after the
    packed data for the A5 world, one for CODE 1, and one at the end of every
    other segment. Each set is three lists, for longwords relative to A5, to
    CODE 1 and to the segment itself;
  * turns each segment's jump-table entries into `jmp <address>`.

So `jsr $4ba.l` in such a segment is not a call to address 0x4ba, and the
longword cannot be known before the program is loaded. This tool finds every such
longword and the jump table, without running anything, and writes what
lift68k.py needs:

  <out>/jumptable.json   same shape as extract_resources.py writes
  <out>/relocs.json      {"relocs": {"<segment>": {"<offset>": "a5" | "code1" | "self"}},
                          "calls": {"<segment>": [offsets jsr'd or jmp'd to]},
                          "end": {"<segment>": offset of its relocation tables}}

Offsets count from the fifth byte of the CODE resource, as lift68k.py's do.

A segment's header is: jump-table offset (word, unused here), entry count (word),
offset of its first entry from A5 (long), offset of its relocation tables (long).

usage: selfreloc.py <resource fork> -o <out dir>
       selfreloc.py --selftest
"""
import argparse
import json
import os
import struct
import sys

HDR = 4                       # lift68k.py drops the first four bytes of a segment
BASES = ("a5", "code1", "self")


def be16(b, o): return struct.unpack_from(">H", b, o)[0]
def be32(b, o): return struct.unpack_from(">I", b, o)[0]


class World(dict):
    """The A5 world while it is unpacked: offset from A5 -> byte, default 0."""
    def put(self, a, data):
        for i, v in enumerate(data):
            self[a + i] = v

    def long(self, a):
        return int.from_bytes(bytes(self.get(a + i, 0) for i in range(4)), "big")


def unpack_data(src):
    """DATA 0 (after its first long) -> (World, offset of the relocation tables).

    Three blocks, each a signed offset from A5 and a run of packed bytes."""
    w, p = World(), 0
    for _ in range(3):
        a = struct.unpack_from(">i", src, p)[0]
        p += 4
        while True:
            b = src[p]
            p += 1
            if b & 0x80:                              # literal bytes
                n = (b & 0x7F) + 1
                w.put(a, src[p:p + n])
                a += n
                p += n
            elif b & 0x40:                            # zeros
                a += (b & 0x3F) + 1
            elif b & 0x20:                            # one byte repeated
                n = (b & 0x1F) + 2
                w.put(a, src[p:p + 1] * n)
                a += n
                p += 1
            elif b & 0x10:                            # 0xff repeated
                n = (b & 0x0F) + 1
                w.put(a, b"\xff" * n)
                a += n
            elif b == 0:
                break
            elif b == 1:                              # 0000 0000 ffff xxxx
                w.put(a + 4, b"\xff\xff" + src[p:p + 2])
                a += 8
                p += 2
            elif b == 2:                              # 0000 0000 ffxx xxxx
                w.put(a + 4, b"\xff" + src[p:p + 3])
                a += 8
                p += 3
            elif b == 3:                              # a9f0 0000 xxxx 00xx
                w.put(a, b"\xa9\xf0\0\0" + src[p:p + 2] + b"\0" + src[p + 2:p + 3])
                a += 8
                p += 3
            elif b == 4:                              # a9f0 00xx xxxx 00xx
                w.put(a, b"\xa9\xf0\0" + src[p:p + 3] + b"\0" + src[p + 3:p + 4])
                a += 8
                p += 4
            else:
                raise ValueError(f"unknown packed-data code {b:#x} at {p - 1:#x}")
    return w, p


def read_list(src, p):
    """One relocation list -> (offsets, end). Offsets are delta-coded in units of
    two bytes: 1 byte (7-bit delta), 2 bytes (14-bit delta) or 4 bytes (30-bit
    absolute)."""
    count = be32(src, p)
    p += 4
    at, out = 0, []
    for _ in range(count):
        b = src[p]
        if b & 0x80:
            v = b & 0x7F
            at += 2 * (v - 0x80 if v & 0x40 else v)
            p += 1
        elif b & 0x40:
            v = be16(src, p) & 0x3FFF
            at += 2 * (v - 0x4000 if v & 0x2000 else v)
            p += 2
        else:
            v = be32(src, p) & 0x3FFFFFFF
            at = 2 * (v - 0x40000000 if v & 0x20000000 else v)
            p += 4
        out.append(at)
    return out, p


def read_tables(src, p):
    found = {}
    for base in BASES:
        offs, p = read_list(src, p)
        for o in offs:
            if o in found:
                raise ValueError(f"longword {o:#x} is relocated twice")
            found[o] = base
    return found, p


def analyse(code, data0):
    """code: {id: CODE resource}, data0: DATA 0 -> (jump table, relocations)."""
    if be32(code[0], 8) != 8 or len(code) < 3:
        raise ValueError("CODE 0 has the whole jump table: use extract_resources.py")
    world, p = unpack_data(data0[4:])
    world_relocs, p = read_tables(data0[4:], p)
    code1, p = read_tables(data0[4:], p)
    relocs = {1: code1}
    entries = [{"idx": 0, "offset": 0, "segment": 1, "thunk": True, "a5": be32(code[0], 12)}]
    for s in sorted(code):
        if s < 2:
            continue
        count, first, table = be16(code[s], 2), be32(code[s], 4), be32(code[s], 8)
        relocs[s], _ = read_tables(code[s], table)
        for k in range(count):
            at = first + 8 * k
            entries.append({"idx": len(entries), "offset": world.long(at + 2) - HDR, "segment": s,
                            "thunk": True, "a5": at})
    # Entries for CODE 1 come out of DATA 0 with a complete address in them.
    known = {e["a5"] for e in entries}
    for at, base in sorted(world_relocs.items()):
        e = at - 2
        if base == "code1" and e > 0 and e not in known:
            entries.append({"idx": len(entries), "offset": world.long(at) - HDR, "segment": 1,
                            "thunk": True, "a5": e})
    for e in entries:
        if not 0 <= e["offset"] < len(code[e["segment"]]):
            raise ValueError(f"jump-table entry {e} points outside its segment")
    for s, r in relocs.items():
        for o in r:
            if not HDR <= o <= len(code[s]) - 4:
                raise ValueError(f"CODE {s}: relocated longword at {o:#x} is outside the segment")
    return entries, {s: {o - HDR: b for o, b in sorted(r.items())} for s, r in relocs.items()}


def calls(code, relocs):
    """Targets of every relocated `jsr`/`jmp` <address>, by the segment they are in."""
    out = {}
    for s, r in relocs.items():
        for o, base in r.items():
            if base != "a5" and o >= 2 and be16(code[s], HDR + o - 2) in (0x4EB9, 0x4EF9):
                to = s if base == "self" else 1
                out.setdefault(to, set()).add(be32(code[s], HDR + o) - HDR)
    return {s: sorted(t) for s, t in sorted(out.items())}


def selftest():
    w, p = unpack_data(struct.pack(">i", -8) + b"\x81ab\x40\x21z\x11\0"
                       + struct.pack(">i", 32) + b"\x03\x12\x34\x02\x04\x01\x23\x45\x07\0"
                       + struct.pack(">i", 0) + b"\0")
    assert bytes(w.get(i, 0) for i in range(-8, 0)) == b"ab\0zzz\xff\xff", w
    assert w.long(32) == 0xA9F00000 and w.long(36) == 0x12340002
    assert w.long(40) == 0xA9F00001 and w.long(44) == 0x23450007
    lst = struct.pack(">I", 4) + b"\x85" + b"\xff" + struct.pack(">H", 0x4100) + struct.pack(">I", 0x30)
    assert read_list(lst, 0) == ([10, 8, 520, 96], len(lst)), read_list(lst, 0)
    print("selfreloc: ok")


def main():
    if "--selftest" in sys.argv:
        return selftest()
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("rsrc", help="raw resource fork")
    ap.add_argument("-o", "--out", required=True)
    a = ap.parse_args()
    import macresources
    res = {(bytes(r.type), r.id): bytes(r.data)
           for r in macresources.parse_file(open(a.rsrc, "rb").read())}
    code = {i: d for (t, i), d in res.items() if t == b"CODE"}
    try:
        entries, relocs = analyse(code, res[(b"DATA", 0)])
    except (ValueError, KeyError) as e:
        sys.exit(f"{a.rsrc}: {e}")
    os.makedirs(a.out, exist_ok=True)
    per = {}
    for e in entries:
        per[str(e["segment"])] = per.get(str(e["segment"]), 0) + 1
    with open(os.path.join(a.out, "jumptable.json"), "w") as f:
        json.dump({"n_entries": len(entries), "n_functions": len(entries),
                   "jt_offset": be32(code[0], 12), "per_segment": per, "entries": entries}, f, indent=2)
    with open(os.path.join(a.out, "relocs.json"), "w") as f:
        json.dump({"relocs": {str(s): {hex(o): b for o, b in r.items()} for s, r in relocs.items()},
                   "calls": {str(s): t for s, t in calls(code, relocs).items()},
                   "end": {str(s): be32(d, 8) - HDR for s, d in sorted(code.items()) if s > 1}}, f, indent=1)
    print(f"jump table: {len(entries)} functions over {len(per)} segments")
    for s, r in relocs.items():
        n = {b: sum(1 for v in r.values() if v == b) for b in BASES}
        print(f"CODE {s}: {len(r)} relocated longwords ({', '.join(f'{v} {k}' for k, v in n.items())})")


if __name__ == "__main__":
    main()

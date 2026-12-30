#!/usr/bin/env python3
"""Compare lifted instructions with an emulated 68k, one instruction at a time.

    fuzz_insns.py <dir of CODE_*.bin> --jt jumptable.json [--relocs relocs.json] [-n TRIALS]

Lifts the program, takes every distinct instruction encoding that it contains, and
runs each from random registers, flags and memory both as lifted C and in Unicorn
(a 68040), comparing registers, condition codes and all of memory. Control transfers,
traps and PC-relative operands are left out: they need a whole program. So is
movep, which a 68040 does not have.

Reports each encoding that differs, grouped by mnemonic. Needs a C compiler and
`pip install unicorn`.
"""
import argparse
import collections
import ctypes as C
import glob
import json
import os
import random
import re
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import lift68k as L

SIZE, CODE = 0x100000, 0x1000
SKIP = re.compile(r"^(b(ra|sr|hi|ls|cc|hs|cs|lo|ne|eq|vc|vs|pl|mi|ge|lt|gt|le)|db\w+|jsr|jmp|rt[sder]|trap\w*|stop|reset|chk|movep)$")
# Condition codes the manual leaves undefined: not compared.
UNDEFINED = {"divu": "nzv", "divs": "nzv"}


def encodings(a):
    found = {}
    for path in sorted(glob.glob(os.path.join(a.code_dir, "CODE_*.bin"))):
        seg = int(re.search(r"_(\d+)", os.path.basename(path)).group(1))
        if not seg:
            continue
        code = open(path, "rb").read()[4:]
        rl = json.load(open(a.relocs)) if a.relocs else {"relocs": {}, "end": {}}
        fixed = {int(o, 16) for o in rl["relocs"].get(str(seg), {})}
        gen = open(os.path.join(a.gen, f"code_{seg}.c")).read()
        for m in re.finditer(r"^  /\* ([0-9a-f]{4,}) (?!data|case|switch)(\S+) (.*) \*/$", gen, re.M):
            at = int(m.group(1), 16)
            ins = L.disasm_one(code, at)
            if ins is None or not ins.id or SKIP.match(ins.mnemonic.split(".")[0]) or "(pc" in ins.op_str:
                continue
            if any(o in fixed for o in range(at, at + ins.size)) or re.search(r"\bsr\b", ins.op_str):
                continue
            found.setdefault(bytes(ins.bytes), f"CODE {seg}+{at:x}")
    return found


def build(tmp, encs):
    out = ['#include "macrecomp/m68k.h"', "M68K M; uint32_t g_watch_addr=MR_WATCH_OFF; int mr_tickdown=1000;",
           "static const uint32_t g_seg_base=0;",
           "void mr_watch_hit(uint32_t a,uint32_t v){(void)a;(void)v;}",
           "static int un; void m68k_unimplemented(const char*w,uint32_t a){(void)w;(void)a;un=1;}",
           "void *state(void){ return &M; }"]
    for i, b in enumerate(encs):
        ins = L.disasm_one(b, 0)
        body, _ = L.emit(ins, set())
        out.append(f"static void i{i}(void){{ /* {ins.mnemonic} {ins.op_str} */\n  " + "\n  ".join(body) + "\n}")
    out.append("static void (*const T[])(void)={" + ",".join(f"i{i}" for i in range(len(encs))) + "};")
    out.append("int run(int i){ un=0; T[i](); return un; }")
    src, lib = os.path.join(tmp, "f.c"), os.path.join(tmp, "f.so")
    open(src, "w").write("\n".join(out))
    subprocess.run([os.environ.get("CC", "cc"), "-std=gnu11", "-w", "-O1", "-shared", "-fPIC",
                    "-I" + os.path.join(os.path.dirname(HERE), "include"), src, "-o", lib], check=True)
    return C.CDLL(lib)


class State(C.Structure):
    _fields_ = [("d", C.c_uint32 * 8), ("a", C.c_uint32 * 8), ("pc", C.c_uint32), ("x", C.c_int), ("n", C.c_int),
                ("z", C.c_int), ("v", C.c_int), ("c", C.c_int), ("mem", C.c_void_p), ("memsize", C.c_uint32)]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("code_dir")
    ap.add_argument("gen", help="directory of the lifted code_N.c")
    ap.add_argument("--relocs")
    ap.add_argument("-n", type=int, default=24, help="trials per instruction (default 24)")
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    try:
        import unicorn as U
        from unicorn import m68k_const as R
    except ImportError:
        print("fuzz_insns SKIP: unicorn is not installed")
        return 0
    rnd = random.Random(a.seed)
    found = encodings(a)
    encs = list(found)
    with tempfile.TemporaryDirectory() as tmp:
        lib = build(tmp, encs)
        lib.state.restype = C.POINTER(State)
        st = lib.state().contents
        mine, ref = C.create_string_buffer(SIZE), C.create_string_buffer(SIZE)
        noise = bytes(rnd.randrange(256) for _ in range(4096)) * (SIZE // 4096)
        C.memmove(mine, noise, SIZE)
        C.memmove(ref, noise, SIZE)
        st.mem, st.memsize = C.addressof(mine), SIZE
        uc = U.Uc(U.UC_ARCH_M68K, U.UC_MODE_BIG_ENDIAN)
        uc.ctl_set_cpu_model(R.UC_CPU_M68K_M68040)
        uc.mem_map_ptr(0, SIZE, U.UC_PROT_ALL, C.addressof(ref))
        libc = C.CDLL(None)
        dregs = [R.UC_M68K_REG_D0 + i for i in range(8)]
        aregs = [R.UC_M68K_REG_A0 + i for i in range(8)]
        bad = collections.OrderedDict()
        ran = 0
        for i, b in enumerate(encs):
            ins = L.disasm_one(b, 0)
            base = ins.mnemonic.split(".")[0]
            long_index = {(m.group(1), int(m.group(2))) for m in re.finditer(r"([da])(\d)\.l\b", ins.op_str)}
            for t in range(a.n):
                d = [rnd.choice((rnd.getrandbits(32), rnd.getrandbits(32), rnd.randrange(-3, 4) & 0xFFFFFFFF,
                                 rnd.choice((0x7FFF, 0x8000, 0xFFFF, 0x80, 0x7F, 0x80000000, 0x7FFFFFFF))))
                     for _ in range(8)]
                ad = [rnd.randrange(0x40000, 0xC0000, 2) for _ in range(8)]
                for k, n in long_index:
                    (d if k == "d" else ad)[n] = rnd.randrange(-0x4000, 0x4000, 2) & 0xFFFFFFFF
                if base in ("adda", "suba", "cmpa", "movea", "exg") and not long_index and "(" not in ins.op_str:
                    ad = [rnd.getrandbits(32) & ~1 for _ in range(7)] + [ad[7]]
                fl = rnd.getrandbits(5)
                for q in range(8):
                    st.d[q], st.a[q] = d[q], ad[q]
                    uc.reg_write(dregs[q], d[q])
                    uc.reg_write(aregs[q], ad[q])
                st.x, st.n, st.z, st.v, st.c = [(fl >> k) & 1 for k in (4, 3, 2, 1, 0)]
                uc.reg_write(R.UC_M68K_REG_SR, 0x2000 | fl)
                for q in range(8):      # SR selects the stack pointer: write A7 after it
                    uc.reg_write(aregs[q], ad[q])
                code = b + b"\x42\xc0\x4e\x71"      # then move.w ccr,d0
                at = CODE + (i * 64) % 0x8000   # a fresh place: translated blocks are cached
                C.memmove(C.addressof(ref) + at, code, len(code))
                C.memmove(C.addressof(mine) + at, code, len(code))
                uc.ctl_remove_cache(at, at + 32)
                try:
                    uc.emu_start(at, at + len(b), count=1)
                except U.UcError as e:
                    if base not in ("divu", "divs"):
                        bad.setdefault(b, []).append(f"emulator: {e}")
                    C.memmove(mine, ref, SIZE)
                    continue
                want = [uc.reg_read(r) & 0xFFFFFFFF for r in dregs + aregs]
                # Unicorn keeps the flags in pieces until an instruction asks for them.
                uc.emu_start(at + len(b), at + len(b) + 2, count=1)
                sr = uc.reg_read(dregs[0]) & 31
                un = lib.run(i)
                ran += 1
                diff = []
                if un:
                    diff.append("untranslated")
                for q in range(8):
                    for nm, got, w in (("d", st.d[q], want[q]), ("a", st.a[q], want[8 + q])):
                        if got != w:
                            diff.append(f"{nm}{q} {got:08x}, not {w:08x}")
                for k, nm in enumerate("cvznx"):
                    if getattr(st, nm) != (sr >> k) & 1 and nm not in UNDEFINED.get(base, ""):
                        diff.append(f"{nm.upper()} {getattr(st, nm)}")
                if libc.memcmp(mine, ref, C.c_size_t(SIZE)):
                    diff.append("memory")
                    C.memmove(mine, ref, SIZE)
                if diff:
                    bad.setdefault(b, []).append(", ".join(diff[:4]) + f"  [d0-7 {' '.join(f'{v:x}' for v in d)}]")
        groups = collections.defaultdict(list)
        for b, why in bad.items():
            ins = L.disasm_one(b, 0)
            groups[ins.mnemonic].append((b, ins, why))
        for mn, items in sorted(groups.items(), key=lambda g: -len(g[1])):
            b, ins, why = items[0]
            print(f"{len(items):4d} x {mn}: e.g. {b.hex()} {ins.mnemonic} {ins.op_str} ({found[b]}), "
                  f"{len(why)}/{a.n} trials: {why[0][:150]}")
        print(f"{len(encs)} distinct instructions, {ran} runs, {len(bad)} instructions differ")
        return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

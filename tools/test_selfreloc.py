#!/usr/bin/env python3
"""Self-check for selfreloc.py and lift68k.py --relocs.  python tools/test_selfreloc.py"""
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))


def lift(tmp, code, *args):
    """code (without the 4-byte header) as CODE 1, lifted -> (exit status, output, C)."""
    seg, jt = os.path.join(tmp, "CODE_1.bin"), os.path.join(tmp, "jt.json")
    with open(seg, "wb") as f:
        f.write(bytes(4) + code)
    with open(jt, "w") as f:
        json.dump({"entries": [{"offset": 0, "segment": 1, "thunk": True}]}, f)
    r = subprocess.run([sys.executable, os.path.join(HERE, "lift68k.py"), seg, "--seg", "1", "--jt", jt,
                        "-o", tmp, *args], capture_output=True, text=True)
    c = os.path.join(tmp, "code_1.c")
    return r.returncode, r.stdout + r.stderr, open(c).read() if os.path.exists(c) else ""


def main():
    subprocess.run([sys.executable, os.path.join(HERE, "selfreloc.py"), "--selftest"], check=True)
    # jsr <CODE 1+0x16> ; move.l #<A5+0x20>,<CODE 1+0x14>.l ; rts ; rts (offset 0x12)
    code = bytes.fromhex("4eb900000016" "23fc00000020" "00000014" "4e75" "4e75")
    with tempfile.TemporaryDirectory() as tmp:
        rel = os.path.join(tmp, "relocs.json")
        with open(rel, "w") as f:
            json.dump({"relocs": {"1": {"0x2": "code1", "0x8": "a5", "0xc": "code1"}}, "calls": {"1": [0x12]},
                       "end": {}}, f)
        rc, out, c = lift(tmp, code, "--relocs", rel)
    assert rc == 0 and "0 unimplemented" in out, out
    assert "m68k_call((m68k_code1_base+0x16u));" in c, c
    assert "_r=(m68k_a5_base+0x20u)" in c and "m68k_w32((m68k_code1_base+0x14u),_r)" in c, c
    assert "void fn_1_0012(" in c, c
    print("selfreloc self-check OK")


if __name__ == "__main__":
    main()

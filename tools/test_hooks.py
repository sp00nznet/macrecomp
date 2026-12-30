#!/usr/bin/env python3
"""Self-check for lift68k.py --hooks.  python tools/test_hooks.py"""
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
    code = bytes.fromhex("7001" "7202" "4e75")      # moveq #1,d0 ; moveq #2,d1 ; rts
    with tempfile.TemporaryDirectory() as tmp:
        hooks = os.path.join(tmp, "hooks.txt")
        with open(hooks, "w") as f:
            f.write("# comment\n1 0x2 my_hook  # before the second moveq\n2 0x0 other_segment\n")
        rc, out, c = lift(tmp, code, "--hooks", hooks)
        assert rc == 0, out
        assert c.index("void my_hook(void);") < c.index("void fn_1_0000"), c
        assert c.index("0000 moveq") < c.index("  my_hook();") < c.index("(int8_t)0x02"), c
        assert "other_segment" not in c, c
        with open(hooks, "w") as f:
            f.write("1 0x3 nowhere\n")
        rc, out, _ = lift(tmp, code, "--hooks", hooks)
        assert rc != 0 and "0x3" in out, out
    print("hooks self-check OK")


if __name__ == "__main__":
    main()

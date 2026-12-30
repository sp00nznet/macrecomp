#!/usr/bin/env python3
"""Self-check for MACRECOMP_HOST: lifted code on a host's own memory and dispatch.
python tools/test_host.py"""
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


HOST = """
typedef uint32_t (*m68k_fn)(uint32_t entry);
extern uint8_t ram[256];
uint32_t run(uint32_t pc, uint32_t ret);
extern int traps; extern uint32_t trap_pc;
static inline uint32_t m68k_r8(uint32_t a){ return ram[a]; }
static inline uint32_t m68k_r16(uint32_t a){ return m68k_r8(a)<<8|m68k_r8(a+1); }
static inline uint32_t m68k_r32(uint32_t a){ return m68k_r16(a)<<16|m68k_r16(a+2); }
static inline void m68k_w8(uint32_t a,uint32_t v){ ram[a]=v; }
static inline void m68k_w16(uint32_t a,uint32_t v){ m68k_w8(a,v>>8); m68k_w8(a+1,v); }
static inline void m68k_w32(uint32_t a,uint32_t v){ m68k_w16(a,v>>16); m68k_w16(a+2,v); }
#define MR_FUNC(name) uint32_t name(uint32_t entry)
#define MR_CALL(to,ret) do{ SP-=4; m68k_w32(SP,ret); run(to,ret); }while(0)
#define MR_JT_CALL(off,ret) MR_CALL(M.a[5]+(off),ret)
#define MR_JUMP(to) return (to)
#define MR_JT_JUMP(off) return M.a[5]+(off)
#define MR_RTS() do{ SP+=4; return m68k_r32(SP-4); }while(0)
#define MR_TRAP(w,pc) (traps++, trap_pc=(pc))
#define MR_TRAP_RTS(w,pc) MR_RTS()
#define MR_ENTRY_MISS(e) return 0
#define MR_END(pc) return (pc)
"""

MAIN = """
#include "code_1.c"
#include <stdio.h>
M68K M; uint8_t ram[256]; int traps, mr_tickdown=1; uint32_t trap_pc;
void m68k_time_slice(void){}
static struct { uint32_t s,e; m68k_fn f; } fn[8]; static int n;
void m68k_register(uint32_t s,uint32_t e,m68k_fn f){ fn[n].s=s; fn[n].e=e; fn[n++].f=f; }
uint32_t run(uint32_t pc,uint32_t ret){
    while(pc!=ret){ int i=0; while(i<n && !(pc>=fn[i].s && pc<fn[i].e)) i++;
        if(i==n) return 0; pc=fn[i].f(pc==fn[i].s?0:pc); }
    return ret; }
int main(void){ register_seg_1(0x1000); SP=0x80; m68k_w32(SP,0x9999);
    int ok = run(0x1000,0x9999)==0x9999;
    printf("%d %x %x %d %x", ok, M.d[0], SP, traps, trap_pc); return 0; }
"""


def main():
    cc = os.environ.get("CC", "cc")
    # bsr to the moveq ; rts ; moveq #7,d0 ; _TickCount ; rts
    code = bytes.fromhex("61000004" "4e75" "7007" "a975" "4e75")
    with tempfile.TemporaryDirectory() as tmp:
        rc, out, _ = lift(tmp, code)
        assert rc == 0, out
        for name, text in (("host.h", HOST), ("main.c", MAIN)):
            with open(os.path.join(tmp, name), "w") as f:
                f.write(text)
        exe = os.path.join(tmp, "t")
        try:
            subprocess.run([cc, "-std=gnu11", "-w", '-DMACRECOMP_HOST="host.h"', "-I" + tmp,
                            "-I" + os.path.join(os.path.dirname(HERE), "include"),
                            os.path.join(tmp, "main.c"), "-o", exe], check=True)
        except FileNotFoundError:
            print("host self-check SKIP: no C compiler found")
            return
        got = subprocess.run([exe], capture_output=True, text=True, check=True).stdout
    assert got == "1 7 84 1 1008", got
    print("host self-check OK")


if __name__ == "__main__":
    main()

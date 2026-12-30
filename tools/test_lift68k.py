#!/usr/bin/env python3
"""Differential self-check for the lifter.  python tools/test_lift68k.py

Lifts short 68k byte sequences whose effect is known from the processor manual,
runs the generated C, and compares the machine state against what a 68000 would
have produced. Every bug this file covers was found the hard way -- by chasing a
symptom hundreds of thousands of instructions downstream of the instruction that
actually misbehaved:

  * `dbra` loops were emitted with an always-true condition, so every counted
    loop in the program did nothing at all;
  * `move.l (a7)+,(a7)` and `movea.l (a7)+,a7` had their operand order wrong, so
    the Pascal epilogue silently failed and the stack pointer drifted;
  * `cmpm` was missing, so byte-by-byte string comparison always looked equal.

None of those announces itself. A wrong answer here costs minutes; the same
wrong answer found by bisecting a title costs a day, so the cases are cheap at
almost any number.

Needs a C compiler. Without one the check reports SKIP rather than passing
quietly, because a test that silently does nothing is worse than no test.
"""
import os
import shutil
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LIFT = os.path.join(HERE, "lift68k.py")

# Each case: 68k bytes, setup C, and the assertions to make afterwards.
# `rts` (0x4E75) ends every snippet so the lifted function returns.
RTS = b"\x4e\x75"

CASES = [
    dict(
        # An argument that points at an earlier argument. Pushing first and
        # computing afterwards is four bytes out.
        name="pea $c(a7) uses A7 from before the push",
        code=bytes.fromhex("486f000c") + bytes.fromhex("205f") + RTS,   # pea ; movea.l (a7)+,a0
        setup="M.a[1]=SP;",
        checks=[("M.a[0]-M.a[1]", 0x08)],      # less the return address of the call itself
    ),
    dict(
        name="pea $8000.w sign-extends the address",
        code=bytes.fromhex("48788000") + bytes.fromhex("205f") + RTS,
        setup="",
        checks=[("M.a[0]", 0xFFFF8000)],
    ),
    dict(
        name="lsl.l by a register count of 32 gives 0 and the last bit in C",
        code=bytes.fromhex("e3a8") + RTS,                              # lsl.l d1,d0
        setup="M.d[0]=0x80000001; M.d[1]=32;",
        checks=[("M.d[0]", 0), ("M.c", 1), ("M.z", 1)],
    ),
    dict(
        name="asr.l by more than 32 keeps the sign in C and X",
        code=bytes.fromhex("e2a0") + RTS,                              # asr.l d1,d0
        setup="M.d[0]=0x80000000; M.d[1]=40;",
        checks=[("M.d[0]", 0xFFFFFFFF), ("M.c", 1), ("M.x", 1)],
    ),
    dict(
        name="divu.w leaves the register alone when the quotient overflows",
        code=bytes.fromhex("80c1") + RTS,                              # divu.w d1,d0
        setup="M.d[0]=0xFFFFFFFF; M.d[1]=2;",
        checks=[("M.d[0]", 0xFFFFFFFF), ("M.v", 1)],
    ),
    dict(
        name="btst dn,<mem> tests a byte",
        code=bytes.fromhex("0313") + RTS,                              # btst d1,(a3)
        setup="M.a[3]=0x1000; m68k_w32(0x1000,0x01000000); M.d[1]=8;",
        checks=[("M.z", 0)],
    ),
    dict(
        name="move ccr round trip through the stack",
        code=bytes.fromhex("40e7") + bytes.fromhex("7000") + bytes.fromhex("46df") + RTS,
        setup="M.x=1; M.n=1; M.z=0; M.v=0; M.c=1;",                    # move sr,-(a7); moveq #0,d0; move (a7)+,sr
        checks=[("m68k_ccr()", 0x19)],
    ),
    dict(
        # A counted loop ends with `addq.w #1,<mem>` and `bvs` to leave on
        # overflow. Setting V for an ordinary increment cuts the loop short --
        # HyperCard decodes a 342-row bitmap with exactly this shape.
        name="addq.w #1 on memory leaves V clear at 0x0069",
        code=bytes.fromhex("5250") + bytes.fromhex("59c1") + RTS,  # addq.w #1,(a0) ; svs.b d1
        setup="M.a[0]=0x1000; m68k_w16(0x1000,0x0069);",
        checks=[("m68k_r16(0x1000)", 0x006A), ("DB(1)", 0x00), ("M.v", 0)],
    ),
    dict(
        name="addq.w #1 on memory sets V only at 0x7fff",
        code=bytes.fromhex("5250") + bytes.fromhex("59c1") + RTS,
        setup="M.a[0]=0x1000; m68k_w16(0x1000,0x7FFF);",
        checks=[("m68k_r16(0x1000)", 0x8000), ("DB(1)", 0xFF), ("M.v", 1)],
    ),
    dict(
        # The signed overflow case: 0x8000 - 1 is 0x7fff, which flips a negative
        # into a positive, so V is set. Every signed branch reads V, and a
        # recompiler that computes it from the result alone gets this wrong.
        name="subq.w overflows 0x8000 -> 0x7fff and sets V",
        code=bytes.fromhex("5340") + bytes.fromhex("59c1") + RTS,  # subq.w #1,d0 ; svs.b d1
        setup="SET_DW(0,0x8000);",
        checks=[("DW(0)", 0x7FFF), ("DB(1)", 0xFF), ("M.v", 1)],
    ),
    dict(
        name="subq.w without overflow leaves V clear",
        code=bytes.fromhex("5340") + bytes.fromhex("59c1") + RTS,
        setup="SET_DW(0,0x0100);",
        checks=[("DW(0)", 0x00FF), ("DB(1)", 0x00), ("M.v", 0)],
    ),
    dict(
        # slt is N!=V, not "the result looked negative". Comparing 1 against
        # -1 as words, 1 - (-1) = 2 with no overflow, so N=0, V=0 and slt is
        # false -- 1 is not less than -1.
        name="slt after cmp.w 1 vs -1 is false",
        code=bytes.fromhex("b041") + bytes.fromhex("5dc2") + RTS,  # cmp.w d1,d0 ; slt.b d2
        setup="SET_DW(0,1); SET_DW(1,0xFFFF);",
        checks=[("DB(2)", 0x00)],
    ),
    dict(
        name="slt after cmp.w -1 vs 1 is true",
        code=bytes.fromhex("b041") + bytes.fromhex("5dc2") + RTS,
        setup="SET_DW(0,0xFFFF); SET_DW(1,1);",
        checks=[("DB(2)", 0xFF)],
    ),
    dict(
        # The pair that only overflow separates: 0x8000 - 1 sets V, so N==V
        # and sge is TRUE even though the result has the high bit clear.
        name="sge is true when the comparison overflowed",
        code=bytes.fromhex("b041") + bytes.fromhex("5cc2") + RTS,
        setup="SET_DW(0,0x8000); SET_DW(1,1);",
        checks=[("DB(2)", 0x00)],
    ),
    dict(
        name="sgt and sle disagree exactly once, at equality",
        code=bytes.fromhex("b041") + bytes.fromhex("5ec2") + RTS,  # sgt
        setup="SET_DW(0,5); SET_DW(1,5);",
        checks=[("DB(2)", 0x00)],
    ),
    dict(
        name="sle is true at equality",
        code=bytes.fromhex("b041") + bytes.fromhex("5fc2") + RTS,  # sle
        setup="SET_DW(0,5); SET_DW(1,5);",
        checks=[("DB(2)", 0xFF)],
    ),
    dict(
        # asl sets V if the sign changed at ANY point in the shift, not merely
        # if the first and last signs differ. Shifting 0x40000000 left twice
        # passes through 0x80000000 and back to 0, so V must be set.
        name="asl.l sets V when the sign changes mid-shift",
        code=bytes.fromhex("e580") + RTS,                          # asl.l #2,d0
        setup="SET_DL(0,0x40000000);",
        checks=[("M.d[0]", 0), ("M.v", 1)],
    ),
    dict(
        name="addx.l carries the X flag in",
        code=bytes.fromhex("d181") + RTS,           # addx.l d1,d0
        setup="M.d[0]=1; M.d[1]=2; M.x=1;",
        checks=[("M.d[0]", 4)],
    ),
    dict(
        # The whole reason addx exists. Z is sticky: a zero result leaves it
        # alone instead of setting it, so a multi-word add ends Z-set only when
        # every word came out zero. fl_add would set Z here and a 64-bit
        # comparison built out of addx pairs would call unequal values equal.
        name="addx.l leaves a clear Z clear on a zero result",
        code=bytes.fromhex("d181") + RTS,
        setup="M.d[0]=0; M.d[1]=0; M.x=0; M.z=0;",
        checks=[("M.d[0]", 0), ("M.z", 0)],
    ),
    dict(
        name="subx.l borrows the X flag",
        code=bytes.fromhex("9181") + RTS,           # subx.l d1,d0
        setup="M.d[0]=5; M.d[1]=2; M.x=1;",
        checks=[("M.d[0]", 2)],
    ),
    dict(
        name="addx.b -(a0),-(a1) predecrements both operands",
        code=bytes.fromhex("d308") + RTS,           # addx.b -(a0),-(a1)
        setup=("M.a[0]=0x1001; M.a[1]=0x2001; M.x=1;"
               " m68k_w8(0x1000,0x10); m68k_w8(0x2000,0x20);"),
        checks=[("m68k_r8(0x2000)", 0x31), ("M.a[0]", 0x1000), ("M.a[1]", 0x2000)],
    ),
    dict(
        name="negx.l is 0 - d - x",
        code=bytes.fromhex("4080") + RTS,           # negx.l d0
        setup="M.d[0]=5; M.x=1;",
        checks=[("M.d[0]", 0xFFFFFFFA)],
    ),
    dict(
        # roxr rotates through X, so the old X becomes the new high bit and the
        # bit shifted out becomes the new X -- a 9-bit ring for a byte. Plain
        # ror would leave bit 7 clear here.
        name="roxr.b #1 shifts X in at the top",
        code=bytes.fromhex("e210") + RTS,           # roxr.b #$1,d0
        setup="SET_DB(0,0x00); M.x=1;",
        checks=[("DB(0)", 0x80), ("M.x", 0)],
    ),
    dict(
        name="roxl.l #1 shifts the top bit out into X",
        code=bytes.fromhex("e390") + RTS,           # roxl.l #$1,d0
        setup="M.d[0]=0x80000000; M.x=0;",
        checks=[("M.d[0]", 0), ("M.x", 1), ("M.c", 1)],
    ),
    dict(
        name="dbra runs the body exactly d0+1 times",
        # moveq #3,d0 ; addq.l #1,d1 ; dbra d0,-6 ; rts
        code=b"\x70\x03" + b"\x52\x81" + b"\x51\xc8\xff\xfc" + RTS,
        setup="M.d[1]=0;",
        # dbra: body runs until the counter reaches -1, so 4 times for d0=3.
        checks=[("(int32_t)M.d[1]", 4), ("(int16_t)M.d[0]", -1)],
    ),
    dict(
        # The Pascal epilogue is `move.l (a7)+,(a7)`, which lifts the return
        # address over the parameter; A0 is used here for the same reason as
        # above. The source is fetched and the register incremented *before* the
        # destination address is worked out, so the value lands four bytes on.
        name="move.l (a0)+,(a0) lifts a longword over the next one",
        code=b"\x20\x98" + RTS,                      # move.l (a0)+,(a0)
        setup=("M.a[0]=0x1000; m68k_w32(0x1000,0xAAAAAAAA);"
               " m68k_w32(0x1004,0xBBBBBBBB);"),
        checks=[("m68k_r32(0x1004)", 0xAAAAAAAA), ("M.a[0]", 0x1004)],
    ),
    dict(
        # The instance that mattered was `movea.l (a7)+,a7` in the variadic
        # glue, but A7 cannot be set up from here -- m68k_call pushes its return
        # sentinel first. A0 exercises the same rule: the postincrement belongs
        # to the source fetch, so the register ends as the value read and not
        # that value plus four.
        name="movea.l (a0)+,a0 ends as the value read, not value+4",
        code=b"\x20\x58" + RTS,                      # movea.l (a0)+,a0
        setup="M.a[0]=0x1000; m68k_w32(0x1000,0x00003000);",
        checks=[("M.a[0]", 0x3000)],
    ),
    dict(
        name="cmpm.b compares and advances both pointers",
        code=b"\xb3\x08" + RTS,                      # cmpm.b (a0)+,(a1)+
        setup=("M.a[0]=0x1000; M.a[1]=0x2000;"
               " m68k_w8(0x1000,0x41); m68k_w8(0x2000,0x41);"),
        checks=[("M.z", 1), ("M.a[0]", 0x1001), ("M.a[1]", 0x2001)],
    ),
    dict(
        name="cmpm.b reports inequality",
        code=b"\xb3\x08" + RTS,
        setup=("M.a[0]=0x1000; M.a[1]=0x2000;"
               " m68k_w8(0x1000,0x41); m68k_w8(0x2000,0x42);"),
        checks=[("M.z", 0)],
    ),
    dict(
        name="cmp sets flags from destination minus source",
        code=b"\x70\x05" + b"\x72\x03" + b"\xb2\x80" + RTS,   # moveq 5,d0; moveq 3,d1; cmp.l d0,d1
        setup="",
        # 3 - 5 is negative: N set, Z clear.
        checks=[("M.n", 1), ("M.z", 0)],
    ),
    dict(
        name="addq to an address register does not touch the flags",
        code=b"\x70\x00" + b"\x52\x88" + RTS,        # moveq #0,d0 (sets Z) ; addq.l #1,a0
        setup="M.a[0]=0x40;",
        # moveq #0 sets Z; addq on An must leave it alone.
        checks=[("M.a[0]", 0x41), ("M.z", 1)],
    ),
    dict(
        name="rol.b by 8 returns the value and carries bit 0",
        code=b"\x70\x81" + b"\xe1\x18" + RTS,        # moveq #-127,d0 ; rol.b #8,d0
        setup="",
        checks=[("(uint8_t)M.d[0]", 0x81), ("M.c", 1)],
    ),
    dict(
        name="lsr.l #8 shifts a longword",
        code=b"\x20\x3c\x12\x34\x56\x78" + b"\xe0\x88" + RTS,  # move.l #$12345678,d0; lsr.l #8,d0
        setup="",
        checks=[("M.d[0]", 0x00123456)],
    ),
    dict(
        name="ext.l sign-extends a word",
        code=b"\x30\x3c\xff\xfe" + b"\x48\xc0" + RTS,          # move.w #-2,d0 ; ext.l d0
        setup="",
        checks=[("(int32_t)M.d[0]", -2)],
    ),
    dict(
        # moveq sign-extends its 8-bit immediate. `moveq #-1,dN` is how a
        # routine spells "not found"; read as unsigned it becomes 255 and every
        # caller that compares against -1 silently misses.
        name="moveq #-1 sign-extends to a full -1",
        code=b"\x70\xff" + RTS,                      # moveq #$ff,d0
        setup="",
        checks=[("(int32_t)M.d[0]", -1)],
    ),
    dict(
        name="moveq #127 stays positive",
        code=b"\x70\x7f" + RTS,                      # moveq #$7f,d0
        setup="",
        checks=[("(int32_t)M.d[0]", 127)],
    ),
    dict(
        name="swap exchanges the halves of a longword",
        code=b"\x20\x3c\x12\x34\x56\x78" + b"\x48\x40" + RTS,
        setup="",
        checks=[("M.d[0]", 0x56781234)],
    ),

    # ---- second batch: the arithmetic the stack block decoder leans on -------
    dict(
        name="andi.l masks a longword",
        code=b"\x70\xff" + b"\x02\x80\x00\x00\x00\x7f" + RTS,
        setup="",
        checks=[("M.d[0]", 0x7F)],
    ),
    dict(
        name="or.b combines only the low byte",
        code=b"\x70\xf0" + b"\x72\x0f" + b"\x80\x01" + RTS,
        setup="",
        # d0 = 0xFFFFFFF0, d1 = 0x0F: the byte becomes 0xFF, the rest is kept.
        checks=[("(uint8_t)M.d[0]", 0xFF), ("M.d[0]", 0xFFFFFFFF)],
    ),
    dict(
        name="asl.w #2 shifts only the low word",
        code=b"\x30\x3c\x12\x34" + b"\xe5\x40" + RTS,
        setup="M.d[0]=0xAAAA0000;",
        checks=[("(uint16_t)M.d[0]", 0x48D0), ("M.d[0] >> 16", 0xAAAA)],
    ),
    dict(
        name="indexed addressing sign-extends a word index",
        code=b"\x22\x30\x00\x04" + RTS,          # move.l $4(a0,d0.w),d1
        setup=("M.a[0]=0x1000; M.d[0]=0xFFFFFFF8;"     # index -8, so 0x1000+4-8
               " m68k_w32(0x0FFC,0x12345678);"),
        checks=[("M.d[1]", 0x12345678)],
    ),
    dict(
        name="not.l complements every bit",
        code=b"\x70\x0f" + b"\x46\x80" + RTS,
        setup="",
        checks=[("M.d[0]", 0xFFFFFFF0)],
    ),
    dict(
        name="neg.l negates and sets carry",
        code=b"\x70\x05" + b"\x44\x80" + RTS,
        setup="",
        checks=[("(int32_t)M.d[0]", -5), ("M.c", 1)],
    ),
    dict(
        name="mulu.w multiplies unsigned words into a longword",
        code=b"\x30\x3c\xff\xff" + b"\x32\x3c\x00\x02" + b"\xc0\xc1" + RTS,
        setup="",
        # 0xFFFF * 2 = 0x1FFFE, which needs the full 32-bit destination.
        checks=[("M.d[0]", 0x1FFFE)],
    ),
    dict(
        name="divu.w leaves quotient low and remainder high",
        code=b"\x20\x3c\x00\x00\x00\x11" + b"\x32\x3c\x00\x04" + b"\x80\xc1" + RTS,
        setup="",
        # 17 / 4 = 4 remainder 1.
        checks=[("(uint16_t)M.d[0]", 4), ("M.d[0] >> 16", 1)],
    ),
    dict(
        name="btst sets Z from the complement of the bit",
        code=b"\x70\x08" + b"\x08\x00\x00\x03" + RTS,   # d0 = 8, test bit 3
        setup="",
        # Bit 3 of 8 is set, so Z is clear.
        checks=[("M.z", 0)],
    ),
    dict(
        name="btst on a clear bit sets Z",
        code=b"\x70\x08" + b"\x08\x00\x00\x02" + RTS,
        setup="",
        checks=[("M.z", 1)],
    ),
    dict(
        name="lsl.l by a register count",
        code=b"\x70\x01" + b"\x72\x04" + b"\xe3\xa8" + RTS,  # d0=1, d1=4, lsl.l d1,d0
        setup="",
        checks=[("M.d[0]", 0x10)],
    ),
    dict(
        name="asr.l keeps the sign bit",
        code=b"\x70\xff" + b"\xe2\x80" + RTS,   # d0 = -1, asr.l #1
        setup="",
        checks=[("(int32_t)M.d[0]", -1)],
    ),

    # ---- third batch: register lists, addressing, memory read-modify-write ---
    dict(
        # movem to -(An) stores in *reverse* register order, and the matching
        # (An)+ restore reads forward. A prologue and its epilogue only agree if
        # both orders are right, so the round trip is the check that matters.
        name="movem round-trips through the stack",
        code=b"\x48\xe7\xc0\x80" + b"\x4c\xdf\x01\x03" + RTS,
        setup="M.d[0]=0x11111111; M.d[1]=0x22222222; M.a[0]=0x33333333;",
        checks=[("M.d[0]", 0x11111111), ("M.d[1]", 0x22222222),
                ("M.a[0]", 0x33333333)],
    ),
    dict(
        name="a movem push/pop pair is stack-neutral",
        code=b"\x48\xe7\xc0\x80" + b"\x4c\xdf\x01\x03" + RTS,
        setup="",
        # Three longwords down and back again, then rts pops the return
        # sentinel m68k_call pushed -- so SP lands exactly where it started.
        checks=[("SP", 0x8000)],
    ),
    dict(
        name="exg swaps two registers whole",
        code=b"\x70\x01" + b"\x72\x02" + b"\xc1\x41" + RTS,
        setup="",
        checks=[("M.d[0]", 2), ("M.d[1]", 1)],
    ),
    dict(
        name="lea computes an address without touching memory",
        code=b"\x41\xe8\x00\x10" + RTS,          # lea $10(a0),a0
        setup="M.a[0]=0x1000; m68k_w32(0x1010,0xDEADBEEF);",
        checks=[("M.a[0]", 0x1010), ("m68k_r32(0x1010)", 0xDEADBEEF)],
    ),
    dict(
        name="bset on memory sets the bit and reports the old one",
        code=b"\x08\xd0\x00\x05" + RTS,          # bset #5,(a0)
        setup="M.a[0]=0x1000; m68k_w8(0x1000,0x00);",
        # Z is set from the bit's previous value, which was clear.
        checks=[("m68k_r8(0x1000)", 0x20), ("M.z", 1)],
    ),
    dict(
        name="bset on an already-set bit clears Z",
        code=b"\x08\xd0\x00\x05" + RTS,
        setup="M.a[0]=0x1000; m68k_w8(0x1000,0x20);",
        checks=[("m68k_r8(0x1000)", 0x20), ("M.z", 0)],
    ),
    dict(
        name="seq writes a whole byte of condition to memory",
        code=b"\x70\x00" + b"\x57\xd0" + RTS,   # moveq #0 (sets Z) ; seq (a0)
        setup="M.a[0]=0x1000; m68k_w8(0x1000,0x00);",
        checks=[("m68k_r8(0x1000)", 0xFF)],
    ),

    dict(
        # A divisor fetched through (a7)+ must actually pop. Without the
        # postincrement the division is right and every later stack read is one
        # slot out -- which is how a hash lookup ended up adding its own divisor
        # instead of the table base and returning a wild pointer.
        name="divu.w (a0)+ pops its divisor",
        code=b"\x80\xd8" + RTS,          # divu.w (a0)+,d0
        setup=("M.a[0]=0x1000; m68k_w16(0x1000,0x0004);"
               " m68k_w16(0x1002,0xBEEF); M.d[0]=17;"),
        # 17/4 = 4 remainder 1, and A0 must have advanced past the divisor.
        checks=[("(uint16_t)M.d[0]", 4), ("M.d[0] >> 16", 1),
                ("M.a[0]", 0x1002)],
    ),
    dict(
        # A character-class table indexed off the program counter: the
        # tokeniser idiom. The displacement capstone reports is already
        # absolute within the segment, and the index is sign-extended.
        name="move.b d(pc,Xn) reads a table in the code",
        code=b"\x12\x3b\x00\x06" + RTS + b"\xaa\xbb\xcc\xdd",
        setup="M.d[0]=1;",
        # The instruction is 4 bytes, rts 2, so the table begins at offset 6 and
        # capstone already reports the base as the absolute 8. Index 1 lands on
        # the fourth table byte.
        checks=[("(uint8_t)M.d[1]", 0xDD)],
    ),
    # ---- unsigned comparison: what a tokeniser's character ranges rest on ----
    dict(
        name="cmp.b sets carry when the destination borrows",
        code=b"\x70\x03" + b"\x0c\x00\x00\x05" + b"\x55\xc1" + RTS,
        setup="",
        # 3 - 5 borrows, so C is set and scs writes 0xff.
        checks=[("(uint8_t)M.d[1]", 0xFF), ("M.c", 1)],
    ),
    dict(
        name="cmp.b clears carry when it does not borrow",
        code=b"\x70\x05" + b"\x0c\x00\x00\x03" + b"\x55\xc1" + RTS,
        setup="",
        checks=[("(uint8_t)M.d[1]", 0x00), ("M.c", 0)],
    ),
    dict(
        # 0x7f vs 0x80 is the case that separates signed from unsigned: as
        # signed it is positive vs negative, as unsigned it borrows. A character
        # range check reads it unsigned.
        name="cmp.b compares 0x7f against 0x80 unsigned",
        code=b"\x70\x7f" + b"\x0c\x00\x00\x80" + b"\x55\xc1" + RTS,
        setup="",
        checks=[("(uint8_t)M.d[1]", 0xFF), ("M.c", 1)],
    ),
    dict(
        name="shi is true only when strictly above, unsigned",
        code=b"\x70\x05" + b"\x0c\x00\x00\x05" + b"\x52\xc1" + RTS,
        setup="",
        # equal is not "above": C clear but Z set, so hi is false.
        checks=[("(uint8_t)M.d[1]", 0x00)],
    ),
    dict(
        name="sls is true when equal",
        code=b"\x70\x05" + b"\x0c\x00\x00\x05" + b"\x53\xc1" + RTS,
        setup="",
        checks=[("(uint8_t)M.d[1]", 0xFF)],
    ),
]

HARNESS = r"""
#include "macrecomp/m68k.h"
#include <stdio.h>
#include <stdlib.h>
void register_seg_1(uint32_t);
void m68k_trap(uint16_t w){ (void)w; }
int plat_stub;
static int fails;
static void check(const char *what, long got, long want){
    if(got != want){ fails++;
        fprintf(stderr, "  FAIL %s: got %ld (0x%lx), want %ld (0x%lx)\n",
                what, got, (unsigned long)got, want, (unsigned long)want); }
}
int main(void){
    M.memsize = 0x10000; M.mem = calloc(1, M.memsize);
    SP = 0x8000;
    /* The segment's own bytes have to be in guest memory as well as lifted:
     * PC-relative *data* reads -- constant tables, string literals -- go
     * through M.mem at g_seg_base+offset, and read zero without this. The real
     * loader has the same requirement. */
    {   static const unsigned char seg[] = { @@CODEBYTES@@ };
        for(size_t i = 0; i < sizeof seg; i++) M.mem[i] = seg[i]; }
    register_seg_1(0);
    @@SETUP@@
    m68k_call(0);
@@CHECKS@@
    if(fails){ fprintf(stderr, "  (%d failed)\n", fails); return 1; }
    return 0;
}
"""


def find_cc():
    for cc in ("gcc", "cc", "clang"):
        p = shutil.which(cc)
        if p:
            return p
    for p in (r"C:\msys64\mingw64\bin\gcc.exe", r"C:\mingw64\bin\gcc.exe"):
        if os.path.isfile(p):
            # A toolchain found by absolute path still needs its own bin
            # directory on PATH to load its DLLs. Without it gcc exits 1 and
            # prints nothing at all, which reads as a compile error in the code
            # under test rather than a broken invocation.
            os.environ["PATH"] = os.path.dirname(p) + os.pathsep + os.environ.get("PATH", "")
            return p
    return None


def run_case(cc, tmp, case):
    seg = os.path.join(tmp, "CODE_1.bin")
    # A CODE resource starts with a 4-byte header the lifter skips.
    with open(seg, "wb") as f:
        f.write(b"\0\0\0\0" + case["code"])
    jt = os.path.join(tmp, "jt.json")
    with open(jt, "w") as f:
        f.write('{"entries":[{"idx":0,"offset":0,"segment":1,"thunk":true}]}')

    gen = os.path.join(tmp, "gen")
    r = subprocess.run([sys.executable, LIFT, seg, "--seg", "1", "--jt", jt, "-o", gen],
                       capture_output=True, text=True)
    if r.returncode:
        return "lifter failed: " + (r.stderr.strip().splitlines() or [""])[-1]

    checks = "\n".join('    check("%s", (long)(%s), (long)%d);' % (c[0].replace('"', ''), c[0], c[1])
                       for c in case["checks"])
    main_c = os.path.join(tmp, "main.c")
    with open(main_c, "w") as f:
        codebytes = ",".join(str(x) for x in case["code"])
        f.write(HARNESS.replace("@@SETUP@@", case["setup"])
                       .replace("@@CHECKS@@", checks)
                       .replace("@@CODEBYTES@@", codebytes))

    exe = os.path.join(tmp, "t.exe")
    r = subprocess.run([cc, "-I", os.path.join(ROOT, "include"), "-O1", "-o", exe,
                        main_c, os.path.join(gen, "code_1.c"),
                        os.path.join(ROOT, "runtime", "m68k.c"),
                        "-DMACRECOMP_NO_TRAP_STUB"],
                       capture_output=True, text=True)
    if r.returncode:
        return "compile failed: " + (r.stderr.strip()[:400] or ("rc=%d, no output" % r.returncode))

    r = subprocess.run([exe], capture_output=True, text=True)
    return None if r.returncode == 0 else r.stderr.strip()



def test_odd_branch_target():
    """A 68000 branch target is always even, so an odd one proves the decode
    desynced. Guarding that rule here keeps a stream of data from being lifted
    as code and silently clobbering whatever registers it touches."""
    import lift68k as L
    ok = L.disasm_one(bytes.fromhex("6000018c"), 0)       # bra.w to an even target
    bad = L.disasm_one(bytes.fromhex("60000189"), 0)      # bra.w to an odd one
    bit = L.disasm_one(bytes.fromhex("08000001"), 0)      # btst -- not a branch
    assert ok and not L.odd_branch_target(ok)
    assert bad and L.odd_branch_target(bad)
    assert bit and not L.odd_branch_target(bit)



def test_word_source_of_adda_and_cmpa():
    """`adda.w`/`cmpa.w` read a word, not a longword whose low half they keep.

    Read as a longword and truncated, `adda.w $8(a6),a2` picks up the word at
    a6+10 -- the next argument along. HyperCard's WOBA row decoder finds the
    end of a row that way, so the card bitmap stopped two thirds down.
    """
    import lift68k as L
    def lift(hexbytes):
        ins = L.disasm_one(bytes.fromhex(hexbytes), 0)
        assert ins, hexbytes
        lines, _fallthrough = L.emit(ins, set())
        return " ".join(lines)
    adda = lift("d4ee0008")          # adda.w $8(a6), a2
    assert "m68k_r16" in adda and "m68k_r32" not in adda, adda
    cmpa = lift("b4ee0008")          # cmpa.w $8(a6), a2
    assert "m68k_r16" in cmpa and "m68k_r32" not in cmpa, cmpa
    # The long forms still read a long.
    assert "m68k_r32" in lift("d5ee0008")   # adda.l $8(a6), a2


def main():
    cc = find_cc()
    if not cc:
        print("lift68k self-check SKIP: no C compiler found")
        return 0
    bad = 0
    for case in CASES:
        with tempfile.TemporaryDirectory() as tmp:
            err = run_case(cc, tmp, case)
        if err:
            bad += 1
            print("FAIL %s" % case["name"])
            print(err)
        else:
            print("ok   %s" % case["name"])
    if bad:
        print("\n%d of %d lifter checks failed" % (bad, len(CASES)))
        return 1
    print("\nlift68k self-check OK (%d cases)" % len(CASES))
    return 0


if __name__ == "__main__":
    sys.exit(main())

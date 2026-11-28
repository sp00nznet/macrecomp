/* platform_3ds.c - the Nintendo 3DS for the Toolbox HAL: libctru straight, no SDL.
 *
 * The Mac's 512x342 1-bit screen goes on both screens, shrunk with grey for the pixels that
 * fall between (each output pixel averages four samples): 359x240 on the top screen, and
 * 320x214 on the bottom, the touch screen, where the stylus is the mouse.
 *
 *   stylus     drag: the mouse moves, button up (a paddle, a serve stroke); a quick tap clicks
 *   circle pad the mouse, relative      A  the mouse button, held
 *   START      Command-O                SELECT + START  quit
 *
 * The title is single-threaded and calls in here for everything (present, pump, the mouse,
 * TickCount), so this is the whole port. After platform_sdl.c, whose event ring, synthetic
 * click and input script it keeps.
 */
#include "macrecomp/toolbox.h"
#include "macrecomp/m68k.h"
#include <3ds.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define TOP_W 359                     /* 512x342 scaled to 240 high */
#define BOT_H 214                     /* 512x342 scaled to 320 wide */
#define TOP_X ((400 - TOP_W) / 2)
#define BOT_Y ((240 - BOT_H) / 2)

static u64 start_ms, last_present, last_poll;
static int quit_req;
static uint32_t g_watchdog_ms;
static uint8_t pix[QD_H][QD_W];       /* the screen unpacked, 1 = black */
static int mx = QD_W / 2, my = QD_H / 2, a_held;
static float fx, fy;                  /* circle pad fractions */

#define EVQ 64
static struct { int what, msg, h, v; } evq[EVQ];
static int evhead, evtail;
static void evpush(int what, int msg, int h, int v){
    int n = (evtail + 1) % EVQ; if(n == evhead) return;
    evq[evtail].what = what; evq[evtail].msg = msg; evq[evtail].h = h; evq[evtail].v = v; evtail = n;
}

/* A synthetic click: down now, up after the title has looked at the mouse 30 times (see
 * platform_sdl.c for why it ages on every observation), the position pinned past it. */
static int syn_x, syn_y, syn_down, syn_live;
static void syn_tick(void){
    if(!syn_live) return;
    if(syn_down && !--syn_down) evpush(2/*mouseUp*/, 0, syn_x, syn_y);
    else if(!syn_down && ++syn_live > 200000) syn_live = 0;
}
void plat_inject_click(int x, int y){
    syn_x = x; syn_y = y; syn_live = 1; syn_down = 30;
    evpush(1/*mouseDown*/, 0, x, y);
}
void plat_post_event(int what, int msg){ evpush(what, msg, mx, my); }

/* ---- the input script (tests: args.txt), by milliseconds since plat_open ---------------- */
typedef struct { char kind; int x, y; uint32_t ms; } ScrStep;
static ScrStep *scr;
static int nscr, scr_cap, scr_next;
void plat_script(char kind, int x, int y, double secs){
    if(nscr == scr_cap){
        ScrStep *g = realloc(scr, (size_t)(scr_cap ? scr_cap * 2 : 1024) * sizeof *g);
        if(!g) return;
        scr = g; scr_cap = scr_cap ? scr_cap * 2 : 1024;
    }
    uint32_t ms = (uint32_t)(secs * 1000.0);
    int i = nscr++;
    while(i > 0 && scr[i-1].ms > ms){ scr[i] = scr[i-1]; i--; }
    scr[i].kind = kind; scr[i].x = x; scr[i].y = y; scr[i].ms = ms;
}
static void script_tick(void){
    uint32_t ms = (uint32_t)(osGetTime() - start_ms);
    for(; scr_next < nscr && scr[scr_next].ms <= ms; scr_next++){
        ScrStep *s = &scr[scr_next];
        if(s->kind == 'm'){ mx = s->x; my = s->y; }
        else if(s->kind == 'c'){ mx = s->x; my = s->y; plat_inject_click(s->x, s->y); }
        else if(s->kind == 'k') evpush(3/*keyDown*/, s->x | (s->y ? 0x10000 : 0), 0, 0);
    }
}

/* ---- input --------------------------------------------------------------------------- */
static int clampi(int v, int lo, int hi){ return v < lo ? lo : v > hi ? hi : v; }

/* At most every 4 ms: the paddle loop asks for the mouse thousands of times a frame. */
static void poll(void){
    static int touch_n = -1, tx0, ty0, moved;
    u64 now = osGetTime();
    if(now - last_poll < 4) return;
    last_poll = now;
    if(g_watchdog_ms && now - start_ms >= g_watchdog_ms){   /* a test's end: the last frame, shot.pgm */
        FILE *f = fopen("shot.pgm", "wb");
        if(f){
            fprintf(f, "P5\n%d %d\n255\n", QD_W, QD_H);
            for(int y = 0; y < QD_H; y++) for(int x = 0; x < QD_W; x++) fputc(pix[y][x] ? 0 : 255, f);
            fclose(f);
        }
        fprintf(stderr, "[watchdog] %u s\n", (unsigned)(g_watchdog_ms / 1000));
        exit(0);
    }
    script_tick();
    hidScanInput();
    u32 down = hidKeysDown(), up = hidKeysUp(), held = hidKeysHeld();
    if((held & KEY_SELECT) && (held & KEY_START)){ quit_req = 1; plat_shutdown(); exit(0); }
    if(down & KEY_START) evpush(3, 'o' | 0x10000, 0, 0);          /* Command-O: New Opponent */
    if(down & KEY_A){ a_held = 1; evpush(1, 0, mx, my); }
    if(up & KEY_A){ a_held = 0; evpush(2, 0, mx, my); }
    circlePosition c;
    hidCircleRead(&c);
    if(c.dx * c.dx + c.dy * c.dy > 15 * 15){
        fx += c.dx / 25.0f; fy -= c.dy / 25.0f;
        int dx = (int)fx, dy = (int)fy; fx -= dx; fy -= dy;
        mx = clampi(mx + dx, 0, QD_W - 1); my = clampi(my + dy, 0, QD_H - 1);
    }
    if(held & KEY_TOUCH){
        touchPosition tp;
        hidTouchRead(&tp);
        mx = clampi(tp.px * QD_W / 320, 0, QD_W - 1);
        my = clampi((tp.py - BOT_Y) * QD_H / BOT_H, 0, QD_H - 1);
        if(++touch_n == 0){ tx0 = tp.px; ty0 = tp.py; moved = 0; }
        else if(abs(tp.px - tx0) + abs(tp.py - ty0) > 6) moved = 1;
    } else {
        if(touch_n >= 0 && touch_n < 60 && !moved) plat_inject_click(mx, my);   /* a tap: a click */
        touch_n = -1;
    }
}

void plat_pump(void){ poll(); if(!aptMainLoop()){ quit_req = 1; plat_shutdown(); exit(0); } }
int plat_quit_requested(void){ return quit_req; }
void plat_get_mouse(int *h, int *v){
    poll(); syn_tick();
    if(syn_live){ if(h) *h = syn_x; if(v) *v = syn_y; return; }
    if(h) *h = mx; if(v) *v = my;
}
int plat_button(void){ poll(); syn_tick(); return a_held || syn_down > 0; }
uint32_t plat_ticks(void){ poll(); return (uint32_t)((osGetTime() - start_ms) * 60 / 1000); }

int plat_next_event(int *what, int *msg, int *h, int *v){
    poll();
    if(evhead == evtail){ syn_tick(); if(what) *what = 0; return 0; }
    if(what) *what = evq[evhead].what; if(msg) *msg = evq[evhead].msg;
    if(h) *h = evq[evhead].h; if(v) *v = evq[evhead].v;
    evhead = (evhead + 1) % EVQ;
    return 1;
}

/* ---- the screens ---------------------------------------------------------------------- */
void plat_config(int headless, const char *record, int watchdog_s){
    (void)headless; (void)record;
    g_watchdog_ms = watchdog_s > 0 ? (uint32_t)watchdog_s * 1000u : 0;
}

int plat_open(const char *title, int scale){
    (void)title; (void)scale;
    gfxInit(GSP_RGBA8_OES, GSP_RGBA8_OES, false);
    osSetSpeedupEnable(true);
    for(int s = 0; s < 2; s++){        /* white around the picture, both buffers */
        for(int b = 0; b < 2; b++){
            u16 w, h;
            u32 *fb = (u32 *)gfxGetFramebuffer(s ? GFX_BOTTOM : GFX_TOP, GFX_LEFT, &w, &h);
            for(int i = 0; i < w * h; i++) fb[i] = 0xFFFFFFFF;
            gfxSwapBuffers();
        }
    }
    start_ms = osGetTime();
    return 0;
}

static void unpack(void){
    uint32_t base = M.mem ? mr_screen_base() : 0;
    if(!base || base + QD_H * (QD_W / 8) > M.memsize){ memcpy(pix, qd_fb, sizeof pix); return; }
    const uint8_t *src = M.mem + base;
    for(int y = 0; y < QD_H; y++)
        for(int xb = 0; xb < QD_W / 8; xb++){
            uint8_t b = *src++, *o = &pix[y][xb * 8];
            for(int k = 0; k < 8; k++) o[k] = (b >> (7 - k)) & 1;
        }
}

/* w x h of the screen into a framebuffer at (x0, y0): each pixel the mean of four samples. */
static void draw(gfxScreen_t scr, int w, int h, int x0, int y0){
    static short xa[400], xb[400], ya[240], yb[240];
    static const u32 grey[5] = { 0xFFFFFFFF, 0xBFBFBFFF, 0x7F7F7FFF, 0x3F3F3FFF, 0x000000FF };
    u32 *fb = (u32 *)gfxGetFramebuffer(scr, GFX_LEFT, NULL, NULL);
    for(int x = 0; x < w; x++){ xa[x] = (4 * x + 1) * QD_W / (4 * w); xb[x] = (4 * x + 3) * QD_W / (4 * w); }
    for(int y = 0; y < h; y++){ ya[y] = (4 * y + 1) * QD_H / (4 * h); yb[y] = (4 * y + 3) * QD_H / (4 * h); }
    for(int y = 0; y < h; y++){
        const uint8_t *r0 = pix[ya[y]], *r1 = pix[yb[y]];
        u32 *o = fb + (x0 * 240) + 239 - (y0 + y);   /* turned a quarter: a column is 240 */
        for(int x = 0; x < w; x++, o += 240) *o = grey[r0[xa[x]] + r0[xb[x]] + r1[xa[x]] + r1[xb[x]]];
    }
}

void plat_present(void){
    u64 now = osGetTime();
    poll();
    static u64 tlog; static int asked, shown;
    asked++;
    if(now - tlog >= 5000){               /* log.txt: how fast it runs */
        if(tlog) fprintf(stderr, "[3ds] %.1f presents/s asked, %.1f shown\n", asked / 5.0, shown / 5.0);
        tlog = now; asked = shown = 0;
    }
    if(now - last_present < 16) return;   /* 60 a second at most: the title presents far more */
    last_present = now;
    shown++;
    unpack();
    draw(GFX_TOP, TOP_W, 240, TOP_X, 0);
    draw(GFX_BOTTOM, 320, BOT_H, 0, BOT_Y);
    gfxFlushBuffers();
    gfxSwapBuffers();
}

void plat_shutdown(void){ gfxExit(); }

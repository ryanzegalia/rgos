// fps_tap.c -- generic LD_PRELOAD frame counter for the lowerdeck status-strip FPS slot.
//
// The universal sibling of sdl_fps_preload.c (azahar-GL) and the rgos_fps Vulkan layer
// (azahar-vk): hooks BOTH present paths a GL emulator on this device can use --
//   * SDL_GL_SwapWindow  (SDL apps: PPSSPP; SDL resolves it via the normal linker, so a
//     preload reliably interposes -- SDL dlopens libEGL itself, bypassing an egl hook)
//   * eglSwapBuffers     (direct-EGL apps: RetroArch's wayland_egl context)
// and writes the live FPS to $FPS_TAP_OUT (default /tmp/game_fps) once per second in the
// same "FPS:n.n" format bench.py already parses. Counts per window/surface and reports the
// MAX over the 1s window, so a dual-window present never double-counts.
//
// Both hooks wrap + forward the real call: if the process never calls one, that hook is
// simply dead code -- it cannot break the emulator.
//
// Build (aarch64 cross-build host): aarch64-linux-gnu-gcc -shared -fPIC -O2 -o fps_tap.so fps_tap.c -ldl

#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

#define MAX_W 8

static const char *out_path(void) {
    static const char *p = NULL;
    if (!p) {
        p = getenv("FPS_TAP_OUT");
        if (!p || !*p) p = "/tmp/game_fps";
    }
    return p;
}

static void *g_w[MAX_W];
static unsigned long g_cnt[MAX_W];
static int g_nw = 0;
static double g_last = -1.0;

static double now_s(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

static void count_present(void *key) {
    double t = now_s();
    int i, hit = 0;
    for (i = 0; i < g_nw; i++) if (g_w[i] == key) { g_cnt[i]++; hit = 1; break; }
    if (!hit && g_nw < MAX_W) { g_w[g_nw] = key; g_cnt[g_nw] = 1; g_nw++; }

    if (g_last < 0) {
        g_last = t;
    } else if (t - g_last >= 1.0) {
        double dt = t - g_last;
        unsigned long best = 0;
        for (i = 0; i < g_nw; i++) if (g_cnt[i] > best) best = g_cnt[i];
        FILE *f = fopen(out_path(), "w");
        if (f) { fprintf(f, "FPS:%.1f\n", (double)best / dt); fclose(f); }
        for (i = 0; i < g_nw; i++) g_cnt[i] = 0;
        g_nw = 0;
        g_last = t;
    }
}

// ---- SDL path (PPSSPP; azahar-GL uses the older libsdl_fps but would work here too) ----
typedef void (*sdl_swap_fn)(void *window);
static sdl_swap_fn real_sdl_swap = NULL;

void SDL_GL_SwapWindow(void *window) {
    if (!real_sdl_swap) real_sdl_swap = (sdl_swap_fn)dlsym(RTLD_NEXT, "SDL_GL_SwapWindow");
    count_present(window);
    if (real_sdl_swap) real_sdl_swap(window);
}

// ---- direct EGL path (RetroArch wayland_egl) ----
typedef unsigned int (*egl_swap_fn)(void *dpy, void *surface);
static egl_swap_fn real_egl_swap = NULL;

unsigned int eglSwapBuffers(void *dpy, void *surface) {
    if (!real_egl_swap) real_egl_swap = (egl_swap_fn)dlsym(RTLD_NEXT, "eglSwapBuffers");
    count_present(surface);
    return real_egl_swap ? real_egl_swap(dpy, surface) : 0;
}
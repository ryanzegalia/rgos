// sdl_fps_preload.c -- LD_PRELOAD frame counter for azahar's OpenGL renderer (graphics_api=1).
// Interposes SDL_GL_SwapWindow (a libSDL2 export azahar calls via the PLT once per rendered frame
// per window) and writes the live per-window FPS to /tmp/azahar_fps each second (bench.py reads it).
//
// Why SDL_GL_SwapWindow and not eglSwapBuffers: SDL dlopen+dlsym's libEGL directly, so a preload of
// eglSwapBuffers is bypassed. SDL_GL_SwapWindow is resolved through the normal dynamic linker, so
// LD_PRELOAD reliably intercepts it. This wraps + forwards the real call -- it cannot crash azahar.
//
// Dual-screen: azahar presents two windows; we count per SDL_Window* and report the MAX over a 1s
// window = one screen's rate = the true emulation FPS (not the 2x sum).
//
// Build (aarch64 cross-build host): aarch64-linux-gnu-gcc -shared -fPIC -O2 -o libsdl_fps.so sdl_fps_preload.c -ldl

#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdio.h>
#include <time.h>

#define OUT_PATH "/tmp/azahar_fps"
#define MAX_W 8

typedef void (*swap_fn)(void *window);
static swap_fn real_swap = NULL;

static void  *g_w[MAX_W];
static unsigned long g_cnt[MAX_W];
static int g_nw = 0;
static double g_last = -1.0;

static double now_s(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

void SDL_GL_SwapWindow(void *window) {
    if (!real_swap) real_swap = (swap_fn)dlsym(RTLD_NEXT, "SDL_GL_SwapWindow");

    double t = now_s();
    int i, hit = 0;
    for (i = 0; i < g_nw; i++) if (g_w[i] == window) { g_cnt[i]++; hit = 1; break; }
    if (!hit && g_nw < MAX_W) { g_w[g_nw] = window; g_cnt[g_nw] = 1; g_nw++; }

    if (g_last < 0) {
        g_last = t;
    } else if (t - g_last >= 1.0) {
        double dt = t - g_last;
        unsigned long best = 0;
        for (i = 0; i < g_nw; i++) if (g_cnt[i] > best) best = g_cnt[i];
        double fps = (double)best / dt;
        FILE *f = fopen(OUT_PATH, "w");
        if (f) { fprintf(f, "FPS:%.1f\n", fps); fclose(f); }
        for (i = 0; i < g_nw; i++) g_cnt[i] = 0;
        g_nw = 0;
        g_last = t;
    }

    if (real_swap) real_swap(window);
}

// rgos_fps_layer.c -- minimal Vulkan layer that counts vkQueuePresentKHR and writes the live
// per-screen FPS to /tmp/azahar_fps once a second, so azahar's emulation speed is capturable for
// A/B perf benchmarking (bench.py reads the file). Built for the RG DS (ROCKNIX, aarch64).
//
// Design (deliberately minimal to avoid dispatch bugs that break the WSI): one GPU -> one device,
// so we keep the down-chain pointers in GLOBALS (no per-handle dispatch map / no reading the loader
// dispatch key off a handle, which is timing-fragile). Device functions are intercepted ONLY in
// vkGetDeviceProcAddr (NOT in vkGetInstanceProcAddr -- returning device funcs from the instance
// proc-addr can mis-wire the device dispatch table).
//
// Per-swapchain counting: azahar dual-screen presents TWO swapchains (top + bottom), each once per
// emulated frame. We count per VkSwapchainKHR and report the MAX over a 1s window = one screen's
// rate = the true emulation FPS (not the 2x sum).
//
// CRITICAL ORDERING (RG DS / ROCKNIX): the Mali blob has no native WSI; the implicit layer
// VkLayer_window_system_integration PROVIDES + TERMINATES vkQueuePresentKHR. By default the loader
// puts implicit layers ABOVE explicit ones, so this layer (explicit) sits BELOW the WSI terminator
// and its present hook NEVER fires (the WSI layer does the wl_surface.commit and does not forward
// present down). FIX: a loader settings file (vk_loader_settings.json) that lists VK_LAYER_rgos_fps
// FIRST (above VK_LAYER_window_system_integration) -> hook fires, then calls down to WSI. Do NOT use
// VK_INSTANCE_LAYERS to enable it: the env-var path reverts to default ordering and the hook dies.
// See: /storage/.local/share/vulkan/loader_settings.d/vk_loader_settings.json (HOME=/storage).

#include <vulkan/vulkan.h>
#include <vulkan/vk_layer.h>
#ifndef VK_LAYER_EXPORT
#define VK_LAYER_EXPORT __attribute__((visibility("default")))
#endif
#include <string.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include <pthread.h>

#define OUT_PATH "/tmp/azahar_fps"
#define MAX_SC 8

static pthread_mutex_t g_lock = PTHREAD_MUTEX_INITIALIZER;

// down-chain pointers (single GPU device -> globals are sufficient + robust)
static PFN_vkGetInstanceProcAddr g_next_gipa = NULL;
static PFN_vkGetDeviceProcAddr   g_gdpa = NULL;
static PFN_vkQueuePresentKHR     g_present = NULL;
static PFN_vkDestroyDevice       g_destroy_device = NULL;

// per-swapchain frame counters for the current 1s window
static VkSwapchainKHR g_sc[MAX_SC];
static unsigned long  g_cnt[MAX_SC];
static int g_nsc = 0;
static double g_last = -1.0;

static double now_s(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

static void tally(VkSwapchainKHR sc) {
    for (int i = 0; i < g_nsc; i++) if (g_sc[i] == sc) { g_cnt[i]++; return; }
    if (g_nsc < MAX_SC) { g_sc[g_nsc] = sc; g_cnt[g_nsc] = 1; g_nsc++; }
}

static void maybe_emit(double t) {
    if (g_last < 0) { g_last = t; return; }
    double dt = t - g_last;
    if (dt < 1.0) return;
    unsigned long best = 0;
    for (int i = 0; i < g_nsc; i++) if (g_cnt[i] > best) best = g_cnt[i];
    double fps = (double)best / dt;
    FILE *f = fopen(OUT_PATH, "w");
    if (f) { fprintf(f, "FPS:%.1f\n", fps); fclose(f); }
    fprintf(stderr, "[fps] emit %.1f (nsc=%d best=%lu dt=%.2f)\n", fps, g_nsc, best, dt);
    for (int i = 0; i < g_nsc; i++) g_cnt[i] = 0;
    g_nsc = 0;
    g_last = t;
}

// ---------------- the hook ----------------
static VKAPI_ATTR VkResult VKAPI_CALL
rgos_QueuePresentKHR(VkQueue queue, const VkPresentInfoKHR *pPresentInfo) {
    static int announced = 0;
    pthread_mutex_lock(&g_lock);
    PFN_vkQueuePresentKHR down = g_present;
    if (!announced) { announced = 1; fprintf(stderr, "[fps] first QueuePresentKHR down=%p\n", (void *)down); }
    if (pPresentInfo) {
        double t = now_s();
        for (uint32_t i = 0; i < pPresentInfo->swapchainCount; i++)
            tally(pPresentInfo->pSwapchains[i]);
        maybe_emit(t);
    }
    pthread_mutex_unlock(&g_lock);
    if (!down) return VK_ERROR_INITIALIZATION_FAILED;
    return down(queue, pPresentInfo);
}

static VKAPI_ATTR void VKAPI_CALL
rgos_DestroyDevice(VkDevice device, const VkAllocationCallbacks *pAllocator) {
    PFN_vkDestroyDevice down;
    pthread_mutex_lock(&g_lock);
    down = g_destroy_device;
    pthread_mutex_unlock(&g_lock);
    if (down) down(device, pAllocator);
}

// ---------------- chain setup ----------------
static VKAPI_ATTR VkResult VKAPI_CALL
rgos_CreateInstance(const VkInstanceCreateInfo *pCreateInfo,
                      const VkAllocationCallbacks *pAllocator, VkInstance *pInstance) {
    VkLayerInstanceCreateInfo *ci = (VkLayerInstanceCreateInfo *)pCreateInfo->pNext;
    while (ci && !(ci->sType == VK_STRUCTURE_TYPE_LOADER_INSTANCE_CREATE_INFO &&
                   ci->function == VK_LAYER_LINK_INFO))
        ci = (VkLayerInstanceCreateInfo *)ci->pNext;
    if (!ci) return VK_ERROR_INITIALIZATION_FAILED;
    PFN_vkGetInstanceProcAddr gipa = ci->u.pLayerInfo->pfnNextGetInstanceProcAddr;
    ci->u.pLayerInfo = ci->u.pLayerInfo->pNext; // advance for the next layer
    PFN_vkCreateInstance create = (PFN_vkCreateInstance)gipa(NULL, "vkCreateInstance");
    if (!create) return VK_ERROR_INITIALIZATION_FAILED;
    VkResult r = create(pCreateInfo, pAllocator, pInstance);
    if (r == VK_SUCCESS) { pthread_mutex_lock(&g_lock); g_next_gipa = gipa; pthread_mutex_unlock(&g_lock); }
    fprintf(stderr, "[fps] CreateInstance r=%d\n", r);
    return r;
}

static VKAPI_ATTR VkResult VKAPI_CALL
rgos_CreateDevice(VkPhysicalDevice physicalDevice, const VkDeviceCreateInfo *pCreateInfo,
                    const VkAllocationCallbacks *pAllocator, VkDevice *pDevice) {
    VkLayerDeviceCreateInfo *ci = (VkLayerDeviceCreateInfo *)pCreateInfo->pNext;
    while (ci && !(ci->sType == VK_STRUCTURE_TYPE_LOADER_DEVICE_CREATE_INFO &&
                   ci->function == VK_LAYER_LINK_INFO))
        ci = (VkLayerDeviceCreateInfo *)ci->pNext;
    if (!ci) return VK_ERROR_INITIALIZATION_FAILED;
    PFN_vkGetInstanceProcAddr gipa = ci->u.pLayerInfo->pfnNextGetInstanceProcAddr;
    PFN_vkGetDeviceProcAddr gdpa = ci->u.pLayerInfo->pfnNextGetDeviceProcAddr;
    ci->u.pLayerInfo = ci->u.pLayerInfo->pNext; // advance
    PFN_vkCreateDevice create = (PFN_vkCreateDevice)gipa(NULL, "vkCreateDevice");
    if (!create) return VK_ERROR_INITIALIZATION_FAILED;
    VkResult r = create(physicalDevice, pCreateInfo, pAllocator, pDevice);
    if (r != VK_SUCCESS) return r;
    pthread_mutex_lock(&g_lock);
    g_gdpa = gdpa;
    g_present = (PFN_vkQueuePresentKHR)gdpa(*pDevice, "vkQueuePresentKHR");
    g_destroy_device = (PFN_vkDestroyDevice)gdpa(*pDevice, "vkDestroyDevice");
    pthread_mutex_unlock(&g_lock);
    fprintf(stderr, "[fps] CreateDevice present=%p\n", (void *)g_present);
    return r;
}

// ---------------- proc-addr chains ----------------
static VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL
rgos_GetDeviceProcAddr(VkDevice device, const char *pName) {
    if (!strcmp(pName, "vkQueuePresentKHR")) return (PFN_vkVoidFunction)rgos_QueuePresentKHR;
    if (!strcmp(pName, "vkDestroyDevice"))   return (PFN_vkVoidFunction)rgos_DestroyDevice;
    PFN_vkGetDeviceProcAddr down;
    pthread_mutex_lock(&g_lock);
    down = g_gdpa;
    pthread_mutex_unlock(&g_lock);
    return down ? down(device, pName) : NULL;
}

static VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL
rgos_GetInstanceProcAddr(VkInstance instance, const char *pName) {
    // instance-level only -- do NOT return device funcs here
    if (!strcmp(pName, "vkGetInstanceProcAddr")) return (PFN_vkVoidFunction)rgos_GetInstanceProcAddr;
    if (!strcmp(pName, "vkCreateInstance"))       return (PFN_vkVoidFunction)rgos_CreateInstance;
    if (!strcmp(pName, "vkCreateDevice"))         return (PFN_vkVoidFunction)rgos_CreateDevice;
    if (!strcmp(pName, "vkGetDeviceProcAddr"))    return (PFN_vkVoidFunction)rgos_GetDeviceProcAddr;
    // some apps resolve present via the INSTANCE proc-addr -> hook it here too (robustness)
    if (!strcmp(pName, "vkQueuePresentKHR")) return (PFN_vkVoidFunction)rgos_QueuePresentKHR;
    PFN_vkGetInstanceProcAddr down;
    pthread_mutex_lock(&g_lock);
    down = g_next_gipa;
    pthread_mutex_unlock(&g_lock);
    return down ? down(instance, pName) : NULL;
}

// ---------------- loader negotiation ----------------
VK_LAYER_EXPORT VKAPI_ATTR VkResult VKAPI_CALL
vkNegotiateLoaderLayerInterfaceVersion(VkNegotiateLayerInterface *pVersionStruct) {
    if (pVersionStruct->loaderLayerInterfaceVersion > 2)
        pVersionStruct->loaderLayerInterfaceVersion = 2;
    pVersionStruct->pfnGetInstanceProcAddr = rgos_GetInstanceProcAddr;
    pVersionStruct->pfnGetDeviceProcAddr = rgos_GetDeviceProcAddr;
    pVersionStruct->pfnGetPhysicalDeviceProcAddr = NULL;
    return VK_SUCCESS;
}

#!/bin/bash
# Cross-build the RGOS FPS Vulkan layer for the RG DS (aarch64, ROCKNIX).
# Run on the cross-build host (has aarch64-linux-gnu-gcc + vulkan headers from libvulkan-dev).
# Vulkan headers are arch-independent, so -I/usr/include is fine for the cross-gcc.
set -e
cd "$(dirname "$0")"
CC=aarch64-linux-gnu-gcc
$CC -shared -fPIC -O2 -I/usr/include \
    -o libVkLayer_rgos_fps.so rgos_fps_layer.c -lpthread
echo "=== built ==="
file libVkLayer_rgos_fps.so
echo "=== exports negotiate symbol? ==="
aarch64-linux-gnu-objdump -T libVkLayer_rgos_fps.so | grep -i NegotiateLoader || echo "MISSING negotiate export"

# SPDX-License-Identifier: GPL-2.0-or-later
"""
version.py -- the one RGOS build version, so a bug report can cite a build.

Bump on release. Surfaced as the first Settings > About row; anything else that
needs to stamp a build (logs, the future update system) imports RGOS_VERSION
from here instead of inventing its own.
"""

RGOS_VERSION = "0.1.0-alpha"


def version_line():
    return RGOS_VERSION
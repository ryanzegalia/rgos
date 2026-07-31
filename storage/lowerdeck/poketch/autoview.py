# SPDX-License-Identifier: GPL-2.0-or-later
# autoview.py -- pure contextual-view decision for the poketch deck (no SDL, so
# the selftest covers the state machine). The deck follows the game's context so
# it feels like part of the game (design intent 2026-07-19: "it should always move and
# react with it"): a battle takes the deck to the right card, the overworld
# hands it back to your resting view. Edge-triggered on CONTEXT so it never yanks
# you mid-look -- it only moves when the situation actually changes, which also
# means a manual pick within one context is respected until the context changes.

# context -> the view the deck should show. Overworld maps to the caller's
# resting view (your last manual pick), everything else to a battle card.
_CTX_VIEW = {"wild": "wild", "trainer": "trainer"}


def context_of(in_battle, battle_kind):
    """The game's current context as a stable key."""
    if not in_battle:
        return "over"
    return "trainer" if battle_kind == "trainer" else "wild"


def next_view(in_battle, battle_kind, ctx, rest_view):
    """-> (new_ctx, target). `target` is the view to switch to, or None when the
    context is unchanged (so the deck does not fight a manual pick mid-context).
      wild battle    -> "wild"    (live wild-mon IVs / catch% / hidden power)
      trainer battle -> "trainer" (the enemy team card)
      overworld      -> rest_view (your last manual pick; caller defaults PARTY)
    """
    new_ctx = context_of(in_battle, battle_kind)
    if new_ctx == ctx:
        return new_ctx, None
    return new_ctx, _CTX_VIEW.get(new_ctx, rest_view)
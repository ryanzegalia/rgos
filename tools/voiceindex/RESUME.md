# Voice index - RESOLVED 2026-07-01 (was paused 2026-06-24)

## ✅ DONE 2026-07-01 -- the article fix shipped
- `spoken_form()` now strips the `", The"/", A"/", An"` No-Intro suffix (right after
  `.lower()`), so No-Intro index keys and device ScreenScraper names converge.
- Index rebuilt from the intact `index_raw.jsonl` (NO LLM re-run): 4,969 titles w/ aliases,
  8,058 alias keys, 72 KB gz. Deployed + `voice index loaded (4969 titles)` on device.
- Measured on the real 5,690-game device library:
  - Title recognition (in-universe, 5,686 games): **82.4% -> 86.9%** (+257 games).
  - Nickname enrichment (games w/ a spoken alias): 32.6% -> 34.4% (+103). The 34% ceiling is
    EXPECTED -- most obscure games simply have no nickname (LLM returned `[]`), not a bug.
  - `match("zelda three")` -> A Link to the Past **1.000** (was Mega Man Zero 3 0.644). Also
    link-to-the-past / ocarina-of-time / ff-six / castlevania / metroid all verified on-device.
- ALSO shipped same pass: `resolve_mic_target()` module-cache (no per-tap 4s pw-cli shell-out);
  `catalog._voice_allcands` cache (all-games candidate list built once, not per search).
- Backups on device: `*.bak-voicepolish-20260701`. Local mirror == device (md5 verified).
- CANCEL + dead-air shipped 2026-07-16: `vs.cancel()` aborts transcribe() within a ~100ms
  chunk (on-device timing test: cancel at 0.8s -> return at 0.82s); catalog side = second
  mic tap cancels, with a generation fence on the queue so a stale result can't land; no
  speech for 4s gives up early. Catalog also invalidates `_voice_allcands` on rescan now
  (portal-added games were voice-invisible until relaunch). catalog.py half rides the
  in-flight lane (device patched via anchored script, .bak-voicecancel-20260716).
- PROBE RIG BUILT + RUN 2026-07-16 (tools/voiceindex/probe/): TTS wavs (20 titles x 2 voices)
  fed (A) digitally into the recognizer and (B) acoustically out the device speaker into the
  real mic. Tier A: 84% title-level (16/19; terranigma absent from library). Fails are pure
  OOV manglings (actraiser->"act razor", klonoa->"color up", alundra->"a laundry") = the
  model-swap case. The probe also caught: (1) the 07-16 fuzzy guard starving "chronos
  trigger" (fixed: shared-token counting is fuzzy now, >=0.8 similar counts); (2) match()
  latency 3.3s warm on-device (fixed: per-key memo + length-bound prune -> 0.52s warm,
  0.38s no-match); (3) THE BIG ONE -- 'Master Capture Volume' was 0 (-95dB hard mute) at the
  ALSA layer, so every real mic capture was digital silence: voice search was fully broken
  on-device regardless of accuracy. Fixed live + boot-persistent (045-audio-capture.sh).
- Tier B (acoustic) rig is proven (loopback RMS 4419 on the doom probe) but a clean run needs
  a QUIET room -- the room's human speech beat the 0.45-vol speaker every time.
- STILL OPEN: one live *spoken* mic test (say a name aloud at the device) -- can't be done
  remotely; ~2 min with the probe titles now that capture actually works.
- v2 fuzzy guard DONE 2026-07-16: a fuzzy candidate must now share >=2 tokens (exact or
  phonetic) with a multi-word query, with a joined-string containment escape so initialisms
  still match ("smash tv" -> "smash t v"). "smash melee" -> Melee 0.817, garbage -> NO MATCH.
  Deployed to device (backup: voicesearch.py.bak-voiceguard-20260716); live on next catalog
  restart.

## State right now
- Mic fix: done, live, reboot-verified (separate from this; commit `95abd26`).
- Universal alias/pronunciation index: built + committed (`5110dc6`) + deployed.
  - 17,462 English console+handheld titles (No-Intro/Redump 1G1R via Retool) ->
    5,247 with nicknames/pronunciations. Shipped `voiceindex.json.gz` = 76 KB.
  - On device `/storage/lowerdeck/voiceindex.json.gz`; catalog log confirms
    `voice index loaded (5247 titles)`.
- Matcher (`storage/lowerdeck/voicesearch.py`): rewritten (exact alias lookup ->
  fuzzy fallback), deployed. No regression vs old behaviour; falls back to plain fuzzy.

## The bug (why it's not actually working yet)
Alias enrichment only fires when `spoken_form(device_game_name) == spoken_form(index_title)`.
Index titles are No-Intro names ("Legend of Zelda, The - A Link to the Past"); the
device shows ScreenScraper names ("The Legend of Zelda : A Link to the Past").
`spoken_form()` strips a leading "the/a" but leaves the No-Intro embedded "the" (from
", The -"). So:
- index key  = `legend of zelda the a link to the past`
- device key = `legend of zelda a link to the past`   (no match)

So enrichment fails for ~2/3 of titles (every "X, The"). Live proof:
`match("zelda three", device_library)` -> "Mega Man Zero 3" (0.644, matched on the
shared token "three"), not A Link to the Past. Only ~33% of device games currently
align (measured) and get their aliases.

## The fix (cheap, ~10 min)
1. In `storage/lowerdeck/voicesearch.py` `spoken_form()`, normalise the article suffix
   early (right after `s = s.lower()`), before punctuation removal:
   ```python
   s = re.sub(r",\s*(the|an?)\b", "", s)   # "zelda, the" -> "zelda"; "..., a"/"..., an"
   ```
   Drops the trailing-article comma form so both naming styles converge to
   `legend of zelda a link to the past`. It runs the same at index-build time
   (build_index.py imports spoken_form) and on-device, so both sides stay consistent.
2. Rebuild the shipped index (no need to re-run the LLM - index_raw.jsonl is intact;
   only build_index.py re-applies spoken_form):
   ```
   cd tools/voiceindex && python build_index.py
   cp out/voiceindex.json.gz ../../storage/lowerdeck/voiceindex.json.gz
   ```
3. Redeploy both files + restart catalog:
   ```
   scp storage/lowerdeck/voiceindex.json.gz root@<rgds>:/storage/lowerdeck/
   scp storage/lowerdeck/voicesearch.py     root@<rgds>:/storage/lowerdeck/
   ssh root@<rgds> "systemctl restart catalog-test"
   ```
4. Validate (both should improve):
   - Enrichment coverage (device-game spoken_form in index): was 33%, expect a jump.
   - `match("zelda three", device_library)` -> A Link to the Past (also try
     "link to the past", "ocarina of time", "minish cap").

## Residual / v2 (if coverage is still mediocre after the article fix)
- Other name drift remains (subtitles, edition tags, "Master Q" vs "Master Quest", "DX").
  spoken_form handles &->and, the `: / - . _` separators ->space, numbers, safe romans -
  but not arbitrary subtitle/abbrev drift.
- Drift-proof option: at catalog load, fuzzily map each device game to its best index
  title (token overlap) and attach those aliases instead of requiring exact-key equality.
  Cost: 5,686 x fuzzy over 17,462 on the RK3566 - do it once at load in the bg thread,
  cache to a small on-disk map keyed by rom path. Heavier but immune to naming drift.
- Fuzzy fallback is too generous on a single shared token (e.g. "three"): require a
  >=2 token overlap, or raise SCORE_CUTOFF for short queries, so a miss returns "no
  match" instead of a confident-wrong game.

## Files
- Pipeline: `tools/voiceindex/{parse_dats.py, gen_index.py, build_index.py}`
- LLM output (expensive, keep): `tools/voiceindex/out/index_raw.jsonl` (17,462 rows)
- Title universe: `tools/voiceindex/out/titles.json`
- gen_index.py must keep `chat_template_kwargs={"enable_thinking":false}` (qwen3.6 is a
  thinking model; ignores /no_think) and concurrency <=16 (conc 40 OOM-crashed vLLM mid-run).
- Don't gpu_acquire for the LLM batch - the lease drains vLLM (it frees the GPU of the
  LLM). Hit vLLM :8000 (qwen3.6:27b) directly.

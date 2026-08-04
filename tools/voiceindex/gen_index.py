#!/usr/bin/env python3
"""Generate spoken-forms + aliases for every title with a local LLM.

Talks to a local chat-completions endpoint over HTTP (I ran it against vLLM serving a 27B
model on my own machine). Nothing here is device-side: this is an offline build step, and the
only thing that ships from it is the ~73 KB voiceindex.json.gz.

Reads out/titles.json, asks the LLM for {spoken, aliases} per title, appends results
to out/index_raw.jsonl (checkpointed: re-running SKIPS titles already done, so a crash
just resumes). Async with bounded concurrency to saturate vLLM's continuous batching.

Env: VLLM_URL (default http://localhost:8000/v1/chat/completions), MODEL (qwen3.6:27b),
CONC (concurrency, default 24), LIMIT (0=all).
"""
import os, re, json, sys, time, asyncio
import httpx

HERE = os.path.dirname(__file__)
TITLES = os.path.join(HERE, "out", "titles.json")
RAW = os.path.join(HERE, "out", "index_raw.jsonl")
VLLM_URL = os.environ.get("VLLM_URL", "http://localhost:8000/v1/chat/completions")
MODEL = os.environ.get("MODEL", "qwen3.6:27b")
CONC = int(os.environ.get("CONC", "24"))
LIMIT = int(os.environ.get("LIMIT", "0"))

PROMPT = """You build a voice-search index for retro video games. For the title below, output ONLY a JSON object (no prose, no markdown).

Title: "{title}"   (system: {es})

Keys:
"spoken": how a person SAYS this title aloud - lowercase, WORDS ONLY, no punctuation; spell numbers and roman numerals as words. Examples: "Final Fantasy VII"->"final fantasy seven", "1942"->"nineteen forty two", "Mega Man X"->"mega man ex", "Castlevania"->"castlevania".
"aliases": array of 0 to 4 common spoken nicknames/abbreviations people ACTUALLY use for THIS game, lowercase words only. Examples: "The Legend of Zelda: A Link to the Past"->["zelda three","link to the past"]; "Super Smash Bros. Melee"->["smash melee","melee"]; obscure game with no nickname->[]. Do NOT invent nicknames; use [] if unsure.
/no_think"""

_JSON = re.compile(r"\{.*\}", re.S)

def parse_reply(txt):
    txt = re.sub(r"<think>.*?</think>", "", txt, flags=re.S)
    m = _JSON.search(txt)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except Exception:
        return None
    sp = d.get("spoken")
    al = d.get("aliases")
    if not isinstance(sp, str):
        return None
    if not isinstance(al, list):
        al = []
    al = [a for a in al if isinstance(a, str) and a.strip()][:4]
    return {"spoken": sp.strip().lower(), "aliases": al}

def load_done():
    done = set()
    if os.path.exists(RAW):
        for line in open(RAW, encoding="utf-8"):
            try:
                r = json.loads(line)
                done.add((r["es"], r["title"]))
            except Exception:
                pass
    return done

async def one(client, sem, item, fout, lock, ctr):
    async with sem:
        body = {"model": MODEL, "temperature": 0.2, "max_tokens": 220,
                "chat_template_kwargs": {"enable_thinking": False},   # qwen3.6 is a thinking model
                "messages": [{"role": "user",
                              "content": PROMPT.format(title=item["title"], es=item["es"])}]}
        for attempt in range(3):
            try:
                r = await client.post(VLLM_URL, json=body, timeout=60)
                r.raise_for_status()
                txt = r.json()["choices"][0]["message"]["content"]
                parsed = parse_reply(txt)
                if parsed is None:
                    raise ValueError("unparseable: %r" % txt[:120])
                rec = {"es": item["es"], "title": item["title"], **parsed}
                async with lock:
                    fout.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    fout.flush()
                    ctr[0] += 1
                    if ctr[0] % 200 == 0:
                        el = time.monotonic() - ctr[1]
                        print("  %d done  (%.1f/s)" % (ctr[0], ctr[0] / max(el, 1e-9)), flush=True)
                return
            except Exception as e:
                if attempt == 2:
                    print("  FAIL %r: %s" % (item["title"][:40], e), flush=True)
                await asyncio.sleep(1.5 * (attempt + 1))

async def main():
    items = json.load(open(TITLES, encoding="utf-8"))
    done = load_done()
    todo = [it for it in items if (it["es"], it["title"]) not in done]
    if LIMIT:
        todo = todo[:LIMIT]
    print("titles=%d  done=%d  todo=%d  conc=%d  model=%s" %
          (len(items), len(done), len(todo), CONC, MODEL), flush=True)
    if not todo:
        print("nothing to do."); return
    sem = asyncio.Semaphore(CONC)
    lock = asyncio.Lock()
    ctr = [0, time.monotonic()]
    os.makedirs(os.path.dirname(RAW), exist_ok=True)
    with open(RAW, "a", encoding="utf-8") as fout:
        async with httpx.AsyncClient() as client:
            await asyncio.gather(*(one(client, sem, it, fout, lock, ctr) for it in todo))
    el = time.monotonic() - ctr[1]
    print("DONE %d in %.1fs (%.1f/s)" % (ctr[0], el, ctr[0] / max(el, 1e-9)), flush=True)

if __name__ == "__main__":
    asyncio.run(main())

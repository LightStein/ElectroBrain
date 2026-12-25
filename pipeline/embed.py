#!/usr/bin/env python3
"""Build the dense index: one vector per chunk, in one .npy file.

Lexical retrieval answered 3 of George's first 5 questions. Both misses were
vocabulary gaps, not missing content: he asked about "მეორე კარები" where the
regulation says "დამატებითი", and about an "электрощит" where it says
"электрощитовая". The material was there both times; no amount of stemming
reaches across those, and hand-coding synonyms does not end.

Deliberately no vector database. 40k chunks at 384 dimensions is 62 MB - a
numpy array and a dot product, loaded in milliseconds, with nothing to run,
back up or keep upgrading.

The chunks MUST be the ones ask.py produces, so split_chunks is imported from
it rather than reimplemented; a copy would drift and the vectors would
silently describe different text than the engine retrieves. Each document's
content hash is stored so a stale index is detected rather than trusted.

    python pipeline/embed.py            # build or refresh
    python pipeline/embed.py --check    # report staleness, change nothing
"""

import argparse
import glob
import hashlib
import io
import json
import os
import sys
import time
import urllib.request

ROOT = os.environ.get("STANDARDS_ROOT",
                      os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "bot"))
DOCS_DIR = os.path.join(ROOT, "index", "docs")
OUT_DIR = os.path.join(ROOT, "index", "dense")
# cortex's embedding service, reachable from kraken only, over Tailscale.
EMBED_URL = os.environ.get("STANDARDS_EMBED_URL",
                           "http://100.100.101.72:8081/v1/embeddings")
EMBED_MODEL = os.environ.get("STANDARDS_EMBED_MODEL", "bge-m3")
# Measured on cortex: batch 8-16 and 4 concurrent requests both reach ~28.5
# chunks/s; past that the slots just queue.
BATCH = int(os.environ.get("STANDARDS_EMBED_BATCH", "16"))
WORKERS = int(os.environ.get("STANDARDS_EMBED_WORKERS", "4"))


def load_chunker():
    import importlib.util
    spec = importlib.util.spec_from_file_location("ask", os.path.join(ROOT, "bot", "ask.py"))
    ask = importlib.util.module_from_spec(spec)
    sys.argv = ["ask.py"]
    spec.loader.exec_module(ask)
    return ask.split_chunks


def doc_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def gather(split_chunks):
    rows, texts = [], []
    for f in sorted(glob.glob(os.path.join(DOCS_DIR, "*", "full.md"))):
        doc_id = os.path.basename(os.path.dirname(f))
        t = io.open(f, encoding="utf-8", errors="replace").read()
        h = doc_hash(t)
        for i, c in enumerate(split_chunks(t)):
            rows.append({"doc": doc_id, "i": i, "h": h})
            texts.append(c)
    return rows, texts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()

    split_chunks = load_chunker()
    rows, texts = gather(split_chunks)
    print("chunks: %d across %d documents" % (len(rows), len({r["doc"] for r in rows})))

    meta_path = os.path.join(OUT_DIR, "meta.json")
    if args.check:
        if not os.path.isfile(meta_path):
            print("no dense index built yet"); return
        old = json.load(io.open(meta_path, encoding="utf-8"))
        same = (len(old["rows"]) == len(rows) and
                all(a["doc"] == b["doc"] and a["h"] == b["h"]
                    for a, b in zip(old["rows"], rows)))
        print("dense index is", "current" if same else "STALE - rebuild")
        return

    import numpy as np
    from concurrent.futures import ThreadPoolExecutor

    # bge-m3 takes text as-is: no "query:"/"passage:" prefixes, unlike e5.
    payload = list(texts)

    # Embedding runs on cortex (Radeon 8060S, bge-m3 f16) over the Tailscale
    # link, not here. On kraken's CPU this took 4.5 hours and saturated the
    # box that also answers George's questions; cortex does it in ~25 minutes
    # and leaves production alone.
    print("embedding via %s (model %s)" % (EMBED_URL, EMBED_MODEL))

    def embed_batch(batch):
        body = json.dumps({"model": EMBED_MODEL, "input": batch}).encode()
        req = urllib.request.Request(EMBED_URL, data=body,
                                     headers={"Content-Type": "application/json"})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=300) as r:
                    data = json.loads(r.read())
                # the server may return items out of order; index says where
                out = sorted(data["data"], key=lambda d: d.get("index", 0))
                return [d["embedding"] for d in out]
            except Exception as e:
                if attempt == 3:
                    raise
                time.sleep(2 * (attempt + 1))
                print("  retry %d after %s" % (attempt + 1, str(e)[:90]))

    batches = [payload[i:i + BATCH] for i in range(0, len(payload), BATCH)]
    vecs = [None] * len(batches)
    t0 = time.time()
    done = 0
    # cortex serves 4 parallel slots; more connections just queue.
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(embed_batch, b): i for i, b in enumerate(batches)}
        for fut in futures:
            pass
        for fut, i in futures.items():
            vecs[i] = fut.result()
            done += 1
            if done % 50 == 0 or done == len(batches):
                el = time.time() - t0
                rate = (done * BATCH) / max(el, 1)
                print("  %d/%d batches | %.1f chunks/s | %.0f min left"
                      % (done, len(batches), rate,
                         (len(payload) - done * BATCH) / max(rate, 1) / 60))
    flat = [v for b in vecs for v in b]
    if len(flat) != len(texts):
        raise SystemExit("got %d vectors for %d chunks - refusing to write a "
                         "misaligned index" % (len(flat), len(texts)))
    arr = np.asarray(flat, dtype="float32")
    print("embedded %d chunks in %.0f min" % (len(arr), (time.time() - t0) / 60))

    os.makedirs(OUT_DIR, exist_ok=True)
    np.save(os.path.join(OUT_DIR, "vectors.npy"), arr)
    json.dump({"model": EMBED_MODEL, "url": EMBED_URL, "dim": int(arr.shape[1]),
               "rows": rows}, io.open(meta_path, "w", encoding="utf-8"))
    print("wrote %s (%.0f MB)" % (OUT_DIR, arr.nbytes / 1e6))


if __name__ == "__main__":
    main()

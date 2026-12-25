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

ROOT = os.environ.get("STANDARDS_ROOT",
                      os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "bot"))
DOCS_DIR = os.path.join(ROOT, "index", "docs")
OUT_DIR = os.path.join(ROOT, "index", "dense")
MODEL_NAME = os.environ.get("STANDARDS_EMBED_MODEL", "intfloat/multilingual-e5-small")
BATCH = int(os.environ.get("STANDARDS_EMBED_BATCH", "64"))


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

    from sentence_transformers import SentenceTransformer
    import numpy as np
    import torch

    # Measured on this machine: 6 threads embeds 128 chunks in 14.6s, 12 in
    # 21.2s. Past the physical cores the hyperthreads contend and it gets
    # slower, so do not "use all 12".
    torch.set_num_threads(int(os.environ.get("STANDARDS_EMBED_THREADS", "6")))

    print("loading %s ..." % MODEL_NAME)
    model = SentenceTransformer(MODEL_NAME)
    # e5 models are trained with these prefixes; without them retrieval
    # quality drops noticeably, and the asymmetry matters: a question is a
    # "query", a chunk is a "passage".
    payload = ["passage: " + t for t in texts]
    t0 = time.time()
    vecs = model.encode(payload, batch_size=BATCH, normalize_embeddings=True,
                        show_progress_bar=True, convert_to_numpy=True)
    print("embedded %d chunks in %.0f min" % (len(vecs), (time.time() - t0) / 60))

    os.makedirs(OUT_DIR, exist_ok=True)
    np.save(os.path.join(OUT_DIR, "vectors.npy"), vecs.astype("float32"))
    json.dump({"model": MODEL_NAME, "dim": int(vecs.shape[1]), "rows": rows},
              io.open(meta_path, "w", encoding="utf-8"))
    print("wrote %s (%.0f MB)" % (OUT_DIR, vecs.nbytes / 1e6))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""ask.py — answering engine CLI for George's standards assistant.

Invoked by the bridge once per turn:
    python ask.py -p "<message>" [--fresh]

Stdout = the reply (bridge BRIDGE_OUTPUT=plain). Progress lines go to
./.progress (the bridge tails it and forwards lines to Telegram).

Pipeline:
  A. lexical routing: pick candidate documents and bilingual search terms
     from meta.json keywords - no model, no latency
  B. retrieval: score heading-delimited chunks of those documents' full.md
     by term hits (tf * idf-lite), take the top chunks
  C. ONE Claude API call: the retrieved chunks plus the question, no tools

Stage C used to be a local Ollama model with the Claude Code CLI behind it as
an escalation. Both are gone, and the measurements are in the comments by
API_MODEL and answer_claude(): the local model answered under half the
questions, needed 42-112s because 7B does not fit 4GB of VRAM, and once
inverted a safety-critical wire colour; the CLI escalation re-derived
retrieval with grep at 195k-1.1M tokens per question for work stage B had
already done. One stateless call with the chunks costs ~20k tokens, which is
why the strongest model is now cheaper than the weakest setup we began with.

Every answer passes four guards before George sees it (check_answer): a
citation must be present, relevant to the question, quoting text that exists
in the retrieved chunks, and citing a clause number that exists there too.

Configuration via environment (all optional):
  STANDARDS_ROOT       root folder (default: parent of this script's directory)
  ANTHROPIC_API_KEY    required - the engine cannot answer without it
  ASK_API_MODEL        default claude-opus-5-5
  ASK_API_EFFORT       low|medium|high|xhigh|max, default high
  ASK_API_MAX_TOKENS   default 8000
  ASK_API_TIMEOUT      seconds, default 600
  ASK_HISTORY_FILE     default <root>/state/ask-history.json
  ASK_ANSWER_LOG       default <root>/state/answers.jsonl
  ASK_ANSWER_PROMPT    default <script dir>/answer-prompt.md
  ASK_MAX_CHUNK_CHARS  total retrieval budget, default 60000
  ASK_MAX_CHUNKS       default 40
  ASK_MAX_CHUNKS_PER_DOC  default 6
"""

import argparse
import base64
import datetime
import shutil
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.request

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("STANDARDS_ROOT", os.path.dirname(SCRIPT_DIR))
# The engine is the Claude API, called ONCE per question with the chunks
# retrieval already selected. It used to be a local Ollama model with the
# Claude Code CLI as an escalation, and that arrangement was measured and
# abandoned: the local model answered 3-4 of 8 questions, took 42-112s
# because a 7B model does not fit 4GB of VRAM, and once told a revisor that
# the protective-earth conductor is blue (it is yellow-green; blue is the
# neutral) citing a clause that does not exist. The CLI escalation that
# rescued those answers re-did retrieval itself with grep, costing
# 195k-1.1M tokens per question for work ask.py had already done.
#
# Sending the retrieved chunks instead costs ~20k tokens, which makes the
# most capable model cheaper than the weakest arrangement we started with.
# The engine is a CLI, not an API. Both charge a subscription instead of
# metered credits, which is the point: credits run out mid-question and a
# revisor gets an error for a reason he cannot see or fix.
#
# This is NOT a return to the arrangement that was abandoned earlier. That
# one cost 195k-1.1M tokens a question because its prompt told the model to
# find the documents itself with grep. Here retrieval has already happened
# and the chunks are in the prompt, so the CLI does exactly what the API did
# - one stateless turn, no tools - for the same handful of tokens.
#
# Tried in order; the first that answers wins.
ENGINE_ORDER = [e.strip() for e in
                os.environ.get("ASK_ENGINE_ORDER", "agy,claude").split(",") if e.strip()]
ENGINE_TIMEOUT = float(os.environ.get("ASK_ENGINE_TIMEOUT", "600"))
AGY_BIN = os.environ.get("ASK_AGY_BIN", "agy")
AGY_MODEL = os.environ.get("ASK_AGY_MODEL", "gemini-4-neon-medium")
CLAUDE_BIN = os.environ.get("ASK_CLAUDE_BIN", "claude")
CLAUDE_MODEL = os.environ.get("ASK_CLAUDE_CLI_MODEL", "claude-opus-5-5")
# Everything is in the prompt, so the engine has no reason to touch the
# machine - and a question typed into a chat must never be able to.
CLAUDE_DISALLOWED = ["Bash", "Read", "Write", "Edit", "Glob", "Grep",
                     "WebFetch", "WebSearch", "Task", "NotebookEdit"]

# A third engine: a model running on cortex, reached over Tailscale. Not a
# metered API - it is our own hardware, so it cannot run out of credit
# mid-question, which is the failure the CLI engines exist to avoid in the
# first place. Not in ENGINE_ORDER until ops/correctness.py says it earns a
# place.
CORTEX_URL = os.environ.get("ASK_CORTEX_URL",
                            "http://100.100.101.72:8082/v1/chat/completions")
CORTEX_MODEL = os.environ.get("ASK_CORTEX_MODEL", "qwen4-35b-a3b")
# Generous: the model loads cold on the first call (10-35s, up to 60s if a
# different model has to be swapped in) and serves one request at a time,
# sharing its queue with other users of that box.
CORTEX_TIMEOUT = float(os.environ.get("ASK_CORTEX_TIMEOUT", "900"))
CORTEX_MAX_TOKENS = int(os.environ.get("ASK_CORTEX_MAX_TOKENS", "16384"))

API_MODEL = os.environ.get("ASK_API_MODEL", "claude-opus-5-5")
# Thinking is always on for this model and cannot be disabled; effort is the
# only depth control and its default is "medium". George's stated priority is
# precision over speed, so this is set explicitly rather than left to default.
API_EFFORT = os.environ.get("ASK_API_EFFORT", "high")
API_MAX_TOKENS = int(os.environ.get("ASK_API_MAX_TOKENS", "8000"))
API_TIMEOUT = float(os.environ.get("ASK_API_TIMEOUT", "600"))
# Only needed for a key that is not scoped to a workspace (sk-ant-usr-...).
API_WORKSPACE_ID = os.environ.get("ANTHROPIC_WORKSPACE_ID", "").strip()
ANSWER_PROMPT_FILE = os.environ.get(
    "ASK_ANSWER_PROMPT", os.path.join(SCRIPT_DIR, "answer-prompt.md"))
# Every answer is appended here with its token usage. Nobody could previously
# see what George had been told - the one person able to check an answer had
# no way to read any, which is the gap that let a wrong answer go unnoticed.
ANSWER_LOG = os.environ.get("ASK_ANSWER_LOG",
                            os.path.join(ROOT, "state", "answers.jsonl"))
# $/MTok (input, cache-read, output), for the cost estimate in the log only.
PRICES = {
    "claude-opus-5-5":   (4.0, 0.20, 20.0),
    "claude-opus-5":     (5.0, 0.25, 25.0),
    "claude-sonnet-5-5": (2.0, 0.20, 10.0),
    "claude-haiku-4-5":  (1.0, 0.10, 5.0),
}

HISTORY_FILE = os.environ.get("ASK_HISTORY_FILE", os.path.join(ROOT, "state", "ask-history.json"))
# The old 6000-char ceiling was a measured property of a 4B model, not of the
# task: at 14000 it scored WORSE, because a small model dilutes rather than
# finds. That ceiling does not apply to the model answering now, and the
# system was losing to recall - every answer was drawn from 0.04% of a 15.2MB
# corpus. ~60k chars is ~20k tokens, roughly $0.10 a question on Opus 5.5.
MAX_CHUNK_CHARS = int(os.environ.get("ASK_MAX_CHUNK_CHARS", "60000"))
# Per-chunk size. At 2500 the budget fit only TWO chunks, so a single
# document could take both slots and crowd out the one that actually held the
# answer - observed with a switch-height question where СП 256 was correctly
# shortlisted but never made it into the context.
CHUNK_CHARS = int(os.environ.get("ASK_CHUNK_CHARS", "1200"))
MAX_CHUNKS_PER_DOC = int(os.environ.get("ASK_MAX_CHUNKS_PER_DOC", "6"))
# The question's own words matter far more than keywords expanded from
# meta.json; weighting them equally is what let reference lists outrank real
# clauses.
QUESTION_TERM_WEIGHT = 3.0
# Measured, not chosen: at 1.0 a question's 3 own words (weight 9 in total)
# were outvoted by ~21 keyword terms pulled from meta.json (weight 21), and
# the chunk holding the answer fell out of the budget entirely. The
# switch-height question returned "not found" while ПУЭ and СП 256 both
# contained the rule. Dropping this to 0.3 took recall from 4/6 to 5/6 on
# known-answer questions and keeps every RU/EN keyword available - which
# matters, because those aligned pairs are what let a Russian question reach
# an English document. Re-measure with ops/recall.py if the corpus changes.
EXPANDED_TERM_WEIGHT = 0.3
# An acronym or standard designation in the question is close to a filter:
# if the user says TN-C or IP44, chunks containing it are almost certainly
# the right ones.
DESIGNATION_WEIGHT = 8.0
EXPANDED_QUERY_WEIGHT = 2.0
MAX_CHUNKS = int(os.environ.get("ASK_MAX_CHUNKS", "40"))
# A chunk that is mostly "ГОСТ Р 55842-2013 (ИСО 30061:2007) ..." is a
# normative-references list. It matches many terms and answers nothing.
REFLIST_RE = re.compile(r"(ГОСТ|МЭК|ИСО|IEC|ISO|СП|СНиП|EN)\s*[Р\s]*[\d.\-]{3,}", re.I)

# A source line: the 📄 marker, or an explicit clause reference.
# A source line, in any of the three languages the corpus uses. An English
# document citing "clause 5.2" used to fail this guard and have its answer
# suppressed - the corpus is bilingual, the guard was not.
CITATION_RE = re.compile(
    r"📄|\bп\.\s*\d|\bпункт\s*\d|\bcl(?:ause)?\.?\s*\d"
    r"|\bsec(?:tion)?\.?\s*\d|§\s*\d|პუნქტ\S*\s*\d", re.I)
# The verbatim clause the answer claims to be quoting.
QUOTE_RE = re.compile(r"«([^»]{8,})»")

CATALOG = os.path.join(ROOT, "index", "catalog.md")
DOCS_DIR = os.path.join(ROOT, "index", "docs")
HISTORY_MAX = 6

# ---------------------------------------------------------------- utilities

def progress(text):
    """Milestone line for Telegram (bridge tails ./.progress in its WORKDIR)."""
    try:
        with open(".progress", "a", encoding="utf-8") as f:
            f.write(text + "\n")
    except OSError:
        pass


def log(text):
    print(f"[ask] {text}", file=sys.stderr)


def load_history():
    try:
        with open(HISTORY_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def save_history(history):
    try:
        os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(history[-HISTORY_MAX:], f, ensure_ascii=False)
    except OSError:
        pass


# ------------------------------------------------- stage A: lexical routing
#
# Measured on the real corpus: embedding the 56-document catalog in a routing
# prompt costs 8,575 tokens, and this GPU processes prompts at ~114 tok/s -
# 83 SECONDS per question, before the answer call even starts. Worse, if the
# catalog ever exceeds num_ctx, Ollama returns 400 and every question fails
# outright rather than degrading.
#
# So routing is done without a model. meta.json carries ALIGNED RU/EN keyword
# pairs (keywords_ru[i] and keywords_en[i] are the same concept), which is
# exactly the translation table needed: a Russian question token that matches
# a Russian keyword contributes its English twin as a search term. That was
# the only thing the LLM call was really needed for.

STOPWORDS = {
    "какой", "какая", "какое", "какие", "какого", "каком", "чему", "чего",
    "который", "должен", "должна", "должно", "нужно", "надо", "можно",
    "быть", "если", "или", "для", "при", "над", "под", "это", "как",
    "что", "где", "когда", "почему", "сколько", "ставить", "делать",
    # English - the corpus is bilingual and these otherwise become terms
    "what", "which", "where", "when", "how", "why", "must", "shall",
    "should", "the", "and", "for", "with", "from", "that", "this",
    "are", "was", "were", "has", "have", "can", "may", "its", "be",
    # Georgian function words
    "არის", "უნდა", "რომ", "როგორ", "რა", "სად", "რომელი",
    "what", "which", "the", "and", "for", "with", "from", "should", "must",
}


def norm_token(w):
    """Normalise a token for matching, in whichever language it is.

    This used to cut two characters off long Cyrillic words and leave
    everything else untouched, which meant the relevance guard compared RAW
    inflected forms in Georgian and English. In an inflected language that is
    a coin toss: a question asking about "ჰოლში" (in the hall) did not match a
    clause saying "ჰოლები" (halls), and a correct answer was suppressed as
    "not about the question".

    It now uses the same stemmer retrieval uses, so the guard agrees with the
    search that found the chunk in the first place. Being slightly more
    permissive is the right side to err on: a false rejection costs the reader
    an answer he should have had, while a citation that is genuinely about
    something else still shares no stems.
    """
    return russian_stem(w.lower().strip("«»\"'(),.;:!?-—"))


# Keeps designations whole: TN-C, TN-C-S, IP44, ГОСТ, 50571.5.52, УЗО.
# The previous pattern split on the hyphen and then dropped both halves for
# being under 4 characters, so "чем отличается TN-C от TN-S" reached
# retrieval carrying only the word "система" - which matches every document
# in an electrical corpus. The most discriminating tokens were the ones
# being thrown away.
# Latin, Cyrillic, Georgian (U+10D0-U+10FF) and digits. Georgian was absent,
# which did not degrade retrieval for a Georgian document - it made it
# invisible: every word tokenised to nothing and the document could never be
# retrieved at all.
TOKEN_RE = re.compile(
    r"[A-Za-zА-Яа-яЁё\u10d0-\u10ff0-9]+(?:[-.][A-Za-zА-Яа-яЁё\u10d0-\u10ff0-9]+)*")
# All-caps Latin/Cyrillic, or anything with a digit or hyphen: acronyms and
# standard designations. Rare, and therefore worth far more than prose words.
DESIGNATION_RE = re.compile(r"^(?:[A-ZА-ЯЁ]{2,}(?:[-.][A-ZА-ЯЁ0-9]+)*|.*[\d].*|.*-.*)$")


def is_designation(w):
    return bool(DESIGNATION_RE.match(w)) and len(w) >= 2


def question_tokens(question):
    out = set()
    for w in TOKEN_RE.findall(question):
        if is_designation(w):
            out.add(w.lower())
        elif len(w) >= 3 and w.lower() not in STOPWORDS:
            out.add(norm_token(w))
    return out


def load_meta_index():
    """doc_id -> meta dict, for every indexed document."""
    out = {}
    if not os.path.isdir(DOCS_DIR):
        return out
    for doc_id in os.listdir(DOCS_DIR):
        mp = os.path.join(DOCS_DIR, doc_id, "meta.json")
        try:
            with open(mp, encoding="utf-8") as f:
                out[doc_id] = json.load(f)
        except (OSError, ValueError):
            continue
    return out


def route_lexical(question, metas, max_docs=12, expanded=None):
    """Pick candidate documents and build WEIGHTED bilingual search terms.

    The question's own words are the real signal; expanded keywords only
    broaden reach. Weighting them equally let reference-list sections win -
    they are dense with standard names, so they collect keyword hits without
    containing any answer.
    """
    qt = question_tokens(question)
    scored = []
    terms = {}
    for w in TOKEN_RE.findall(question):
        if is_designation(w):
            terms[w] = DESIGNATION_WEIGHT
        elif len(w) >= 4 and w.lower() not in STOPWORDS:
            terms[w.lower()] = QUESTION_TERM_WEIGHT
    # Model-supplied synonyms sit between the question's own words and the
    # catalogue keywords: more trustworthy than a keyword that merely tagged
    # the document, less than what the user actually typed.
    for t in (expanded or []):
        for w in TOKEN_RE.findall(t):
            if is_designation(w):
                terms.setdefault(w, DESIGNATION_WEIGHT)
            elif len(w) >= 4 and w.lower() not in STOPWORDS:
                terms.setdefault(w.lower(), EXPANDED_QUERY_WEIGHT)
    # expansion also widens the document shortlist
    qt = qt | {norm_token(w) for t in (expanded or [])
               for w in TOKEN_RE.findall(t) if len(w) >= 4}

    for doc_id, meta in metas.items():
        ru = meta.get("keywords_ru") or []
        en = meta.get("keywords_en") or []
        topics = meta.get("topics") or []
        title = meta.get("title") or ""

        score, hits = 0.0, []
        # Corpus-derived vocabulary: what the document actually talks about,
        # as opposed to what its opening pages announce. No aligned twin, so
        # it is matched on its own.
        #
        # This block used to sit ABOVE the initialisation on the line before.
        # On the first document that was an UnboundLocalError - a hard crash
        # of the whole request, surfacing to George as "Внутренняя ошибка
        # помощника" - and on every later document it scored the PREVIOUS
        # document instead, then discarded it, while hits.append() polluted
        # that document's search terms after they had already been recorded.
        # So the feature never once contributed to routing.
        for kw in (meta.get("keywords_idf") or []):
            if any(t.startswith(kw[:5]) or kw.startswith(t[:5]) for t in qt if len(t) > 4):
                score += 2.0
                hits.append(kw)
        # Keywords are the strongest signal, and the aligned pair gives us the
        # other language for free.
        for i, kw in enumerate(ru):
            if any(t in norm_token(kw) or norm_token(kw) in t for t in qt if len(t) > 3):
                score += 3.0
                hits.append(kw)
                if i < len(en):
                    hits.append(en[i])       # the aligned English twin
        for i, kw in enumerate(en):
            if any(t in kw.lower() or kw.lower() in t for t in qt if len(t) > 3):
                score += 3.0
                hits.append(kw)
                if i < len(ru):
                    hits.append(ru[i])
        for t in topics:
            tl = t.lower()
            if any(q in tl for q in qt if len(q) > 3):
                score += 1.5
                hits.append(t)
        tl = title.lower()
        if any(q in tl for q in qt if len(q) > 3):
            score += 1.0

        if score > 0:
            scored.append((score, doc_id, hits))

    scored.sort(key=lambda x: -x[0])
    top = scored[:max_docs]
    for _, _, hits in top:
        for h in hits:
            if len(h) > 2:
                terms.setdefault(h, EXPANDED_TERM_WEIGHT)
    doc_ids = [d for _, d, _ in top]
    # No keyword hit anywhere: fall back to scanning everything rather than
    # answering "not found" from an empty shortlist.
    return terms, doc_ids

# -------------------------------------------------------- stage B: retrieval

HEADING_RE = re.compile(r"^#{1,4}\s", re.M)


# Page markers planted by the pipeline. They are HTML comments so they never
# read as prose, and they are removed from every chunk before the model sees
# it - replaced by a single "страница N" line, which is what a citation needs.
PAGE_MARK_RE = re.compile(r"<!--p(\d+)-->\n?")


def _page_label(seg, carried):
    """The page a chunk starts on: its own first marker, else the one in force."""
    m = PAGE_MARK_RE.search(seg)
    return (m.group(1) if m else carried)


def split_chunks(text, max_chars=CHUNK_CHARS):
    """Split a Markdown doc into heading-delimited chunks; oversized chunks are
    split again on blank lines. Each chunk is labelled with its page."""
    positions = [m.start() for m in HEADING_RE.finditer(text)] or [0]
    if positions[0] != 0:
        positions.insert(0, 0)
    positions.append(len(text))
    chunks = []
    carried = None          # last page seen, for chunks with no marker of their own

    def emit(seg):
        nonlocal carried
        page = _page_label(seg, carried)
        if page:
            carried = page
        body = PAGE_MARK_RE.sub("", seg).strip()
        if not body:
            return
        chunks.append(("страница %s\n%s" % (page, body)) if page else body)

    for a, b in zip(positions, positions[1:]):
        seg = text[a:b].strip()
        if not seg:
            continue
        if len(seg) <= max_chars:
            emit(seg)
        else:
            buf = ""
            for para in split_long(seg.split("\n\n"), max_chars):
                if len(buf) + len(para) > max_chars and buf:
                    emit(buf)
                    buf = ""
                buf += para + "\n\n"
            if buf.strip():
                emit(buf)
    return chunks


def split_long(paras, max_chars):
    """Break paragraphs that are themselves longer than a whole chunk.

    Oversized sections were split on blank lines, which does nothing to a
    section that has none - dense OCR output and flattened tables routinely
    do not. The largest chunk in this corpus was 116,941 characters, against
    a 474-character median: one chunk nearly twice the entire retrieval
    budget, and far past what an embedding model will accept.

    Split on sentence ends first so a clause stays whole, and only slice
    blindly when even that leaves something too big.
    """
    out = []
    for para in paras:
        if len(para) <= max_chars:
            out.append(para)
            continue
        piece = ""
        for sent in re.split(r"(?<=[.!?;])\s+", para):
            if len(piece) + len(sent) > max_chars and piece:
                out.append(piece)
                piece = ""
            if len(sent) > max_chars:      # no sentence breaks either
                for i in range(0, len(sent), max_chars):
                    out.append(sent[i:i + max_chars])
                sent = ""
            piece += sent + " "
        if piece.strip():
            out.append(piece)
    return out


def russian_stem(w):
    """Prefix stem for Russian inflection.

    Cutting only the last two characters is not enough: "розеточной" became
    "розеточн", which cannot match "розеток" - and that is exactly how a
    question about socket circuits missed a clause about sockets. A fixed
    short prefix collides the inflections that matter ("розето" matches both)
    and also catches some compounding ("труб" reaches "трубопровод").
    """
    if re.search(r"[а-яёА-ЯЁ]", w):
        if len(w) > 6:
            return w[:6]
        if len(w) >= 5:
            return w[:4]
        return w
    if re.search(r"[\u10d0-\u10ff]", w):
        # Georgian marks case and number with SUFFIXES, so a prefix cut is the
        # wrong tool: it left "ჰოლში" (in the hall, 5 chars) and "კარები"
        # (doors, 6 chars) untouched, and neither could match the "ჰოლ"/"კარებ"
        # in the documents. A real question - are second doors in a ground
        # floor hall prohibited - returned "not found" because of it.
        # Longest suffix first, so "ებში" is not left as "ებ".
        for suf in ("ებისთვის", "ებიდან", "ებთან", "ებში", "ებს", "ებით",
                    "ების", "ები", "ისთვის", "იდან", "თან", "ში", "ზე",
                    "ის", "ია", "ად", "ით", "ს",
                    # bare nominative -ი last: it is the commonest ending and
                    # must only apply once the longer ones have been tried,
                    # or "ჰოლში" would never reach "ჰოლ".
                    "ი"):
            if len(w) > len(suf) + 2 and w.endswith(suf):
                return w[: -len(suf)]
        return w[:6] if len(w) > 7 else w
    # Latin: English inflects far less, so only the common endings come off.
    # Without this "conductors" could never match "conductor" - English words
    # were returned unchanged, i.e. not stemmed at all.
    for suf in ("ings", "ing", "ies", "ed", "es", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def term_regexes(terms):
    """`terms` may be a dict {term: weight} or a plain iterable."""
    """One regex per WORD, not per term.

    Keywords from meta.json are often phrases ("Выключатели и коммутационная
    аппаратура"). Escaped whole they match nothing at all - verified: every
    multi-word term missed on text that plainly contained its words. Splitting
    into words recovers that signal; the words are what appear in the
    documents.
    """
    weights = terms if isinstance(terms, dict) else {t: 1.0 for t in terms}
    out, seen = [], set()
    for term, tw in weights.items():
        for w in re.findall(r"[\wа-яёА-ЯЁ]+", str(term)):
            if len(w) < 4:
                continue
            stem = russian_stem(w)
            key = stem.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append((w, re.compile(re.escape(stem), re.I), tw))
    return out


def retrieve(doc_ids, terms):
    """Score chunks of the selected docs; fall back to all docs on empty."""
    regs = term_regexes(terms)
    if not regs:
        return []

    def doc_paths(ids):
        for did in ids:
            p = os.path.join(DOCS_DIR, did, "full.md")
            if os.path.isfile(p):
                yield did, p

    ids = list(doc_ids)
    if not ids and os.path.isdir(DOCS_DIR):
        ids = sorted(os.listdir(DOCS_DIR))

    # idf-lite: a term hitting every doc tells us little
    per_doc_chunks = {}
    doc_freq = {t: 0 for t, _, _ in regs}
    for did, p in doc_paths(ids):
        try:
            with open(p, encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        per_doc_chunks[did] = split_chunks(text)
        for t, rx, _ in regs:
            if rx.search(text):
                doc_freq[t] += 1

    # Proper idf, and squared: the previous linear form spanned only 1.0-2.8,
    # so a generic word like "система" hitting four times beat a rare, highly
    # specific term hitting once. In this corpus almost every document
    # mentions cables and systems; only the rare terms carry information.
    n_docs = max(1, len(per_doc_chunks))
    weights = {t: (math.log((n_docs + 1) / (df + 1)) + 1.0) ** 2
               for t, df in doc_freq.items()}

    scored = []
    for did, chunks in per_doc_chunks.items():
        for ci, ch in enumerate(chunks):
            s = 0.0
            for t, rx, tw in regs:
                hits = len(rx.findall(ch))
                if hits:
                    # sqrt, not a raw count: repeating a common word should
                    # not outweigh the presence of a discriminating one.
                    s += weights[t] * tw * math.sqrt(hits)
            if s > 0:
                # Normative-reference lists are keyword-dense and answer
                # nothing; discount them rather than dropping them outright,
                # since a reference can occasionally be the answer.
                refs = len(REFLIST_RE.findall(ch))
                if refs >= 3 and refs * 60 > len(ch):
                    s *= 0.25
                scored.append((s, did, ci, ch))
    scored.sort(key=lambda x: -x[0])

    # Cap per document. Without this the highest-scoring document can take
    # every slot, which is exactly how a correctly-shortlisted document ended
    # up contributing nothing to the answer.
    out, used, per_doc = [], 0, {}
    for s, did, ci, ch in scored:
        if per_doc.get(did, 0) >= MAX_CHUNKS_PER_DOC:
            continue
        if used + len(ch) > MAX_CHUNK_CHARS and out:
            # skip this one, not the rest: a single oversized chunk used to
            # end selection early and drop smaller ones that still fitted
            continue
        out.append((did, ci, ch))
        per_doc[did] = per_doc.get(did, 0) + 1
        used += len(ch)
        if len(out) >= MAX_CHUNKS:
            break
    return out


# --------------------------------------------------------- stage C: answer

def build_context(ctx_chunks, titles_by_id):
    parts = []
    for did, ch in ctx_chunks:
        title = titles_by_id.get(did, did)
        parts.append("===== %s (id: %s) =====\n%s" % (title, did, ch))
    return "\n\n".join(parts)


def _image_blocks(question):
    """Telegram photos arrive as a '[Image attached: <path>]' marker."""
    blocks = []
    for path in re.findall(r"\[Image attached:\s*([^\]]+?)\]", question):
        path = path.strip()
        ext = os.path.splitext(path)[1].lower()
        media = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".gif": "image/gif", ".webp": "image/webp"}.get(ext)
        if not media or not os.path.isfile(path):
            log("image skipped (unsupported or missing): %s" % path)
            continue
        try:
            with open(path, "rb") as f:
                data = base64.b64encode(f.read()).decode("ascii")
        except OSError as e:
            log("image unreadable: %s" % e)
            continue
        blocks.append({"type": "image",
                       "source": {"type": "base64", "media_type": media, "data": data}})
    return blocks


def fuse(question, lexical, budget=MAX_CHUNK_CHARS, per_doc=MAX_CHUNKS_PER_DOC):
    """Blend word-matching and meaning-matching by rank, not by score.

    Their numbers are not comparable - one is a tf-idf sum, the other a
    cosine - so reciprocal-rank fusion is used: each method contributes
    1/(k+rank), and a chunk both methods like outranks one that only a single
    method loves. That matters here because lexical is the half that nails an
    exact clause number, and dense is the half that knows "электрощит" and
    "электрощитовая" are the same subject.
    """
    ranks = {}
    for r, (did, ci, _ch) in enumerate(lexical, 1):
        ranks[(did, ci)] = ranks.get((did, ci), 0.0) + 1.0 / (RRF_K + r)
    for r, (did, ci, _sim) in enumerate(dense_search(question), 1):
        ranks[(did, ci)] = ranks.get((did, ci), 0.0) + 1.0 / (RRF_K + r)
    if len(ranks) == len(lexical):          # dense contributed nothing
        return [(d, c) for d, _i, c in lexical]

    have = {(d, i): c for d, i, c in lexical}
    order = sorted(ranks, key=lambda k: -ranks[k])
    out, used, per = [], 0, {}
    for did, ci in order:
        text = have.get((did, ci))
        if text is None:                    # a dense-only hit: fetch its text
            try:
                with open(os.path.join(DOCS_DIR, did, "full.md"), encoding="utf-8") as f:
                    cs = split_chunks(f.read())
                text = cs[ci] if ci < len(cs) else None
            except OSError:
                text = None
        if not text:
            continue
        if per.get(did, 0) >= per_doc or used + len(text) > budget:
            continue
        out.append((did, text))
        per[did] = per.get(did, 0) + 1
        used += len(text)
        if len(out) >= MAX_CHUNKS:
            break
    return out


# ------------------------------------------------------------ dense search

DENSE_DIR = os.environ.get("ASK_DENSE_DIR", os.path.join(ROOT, "index", "dense"))
DENSE_ENABLED = os.environ.get("ASK_DENSE", "1") == "1"
DENSE_TOP = int(os.environ.get("ASK_DENSE_TOP", "40"))
# Reciprocal-rank fusion constant. 60 is the usual choice: it keeps a result
# ranked 1st by one method ahead of one ranked 5th by both, without letting
# either method's absolute scores - which are not comparable - decide.
RRF_K = float(os.environ.get("ASK_RRF_K", "60"))

_dense_cache = {}


def dense_load():
    """The vectors and their chunk addresses, loaded once per process."""
    if _dense_cache:
        return _dense_cache
    try:
        import numpy as np
        meta = json.load(open(os.path.join(DENSE_DIR, "meta.json"), encoding="utf-8"))
        vecs = np.load(os.path.join(DENSE_DIR, "vectors.npy"))
    except Exception as e:
        log("dense index unavailable (%s); lexical only" % str(e)[:120])
        _dense_cache["rows"] = None
        return _dense_cache
    if len(meta["rows"]) != len(vecs):
        log("dense index is inconsistent (%d rows, %d vectors); ignoring it"
            % (len(meta["rows"]), len(vecs)))
        _dense_cache["rows"] = None
        return _dense_cache
    _dense_cache.update(rows=meta["rows"], vecs=vecs, model=meta.get("model"))
    return _dense_cache


def dense_search(question, top=DENSE_TOP):
    """Chunks whose MEANING is close to the question.

    This is the half lexical search cannot do. Both of the misses in real use
    were vocabulary gaps - "электрощит" against a document saying
    "электрощитовая", "მეორე კარები" against "დამატებითი" - where the right
    passage shares the idea and almost none of the words.

    The query is embedded by the same service that built the index. Mixing
    vectors from two models, or two machines, silently produces nonsense
    rather than an error, so the model name is recorded in the index and the
    query path uses that endpoint alone.
    """
    if not DENSE_ENABLED:
        return []
    d = dense_load()
    if not d.get("rows"):
        return []
    try:
        import numpy as np
        body = json.dumps({"model": EMBED_MODEL, "input": question}).encode()
        req = urllib.request.Request(EMBED_URL, data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=EMBED_TIMEOUT) as r:
            q = np.asarray(json.loads(r.read())["data"][0]["embedding"], dtype="float32")
    except Exception as e:
        # Dense search is an improvement, never a dependency: if cortex is
        # unreachable the question is still answered lexically.
        log("dense search unavailable (%s); lexical only" % str(e)[:120])
        return []
    # vectors are L2-normalised on both sides, so a dot product IS the cosine
    sims = d["vecs"] @ q
    idx = sims.argsort()[-top:][::-1]
    return [(d["rows"][i]["doc"], d["rows"][i]["i"], float(sims[i])) for i in idx]


# ---------------------------------------------------- query expansion (CLI)

EMBED_URL = os.environ.get("ASK_EMBED_URL",
                           "http://100.100.101.72:8081/v1/embeddings")
EMBED_MODEL = os.environ.get("ASK_EMBED_MODEL", "bge-m3")
EMBED_TIMEOUT = float(os.environ.get("ASK_EMBED_TIMEOUT", "60"))

EXPAND_ENABLED = os.environ.get("ASK_EXPAND", "1") == "1"
EXPAND_MODEL = os.environ.get("ASK_EXPAND_MODEL", "gemini-4-neon-low")
EXPAND_TIMEOUT = float(os.environ.get("ASK_EXPAND_TIMEOUT", "60"))
EXPAND_MAX_TERMS = int(os.environ.get("ASK_EXPAND_MAX_TERMS", "10"))

EXPAND_PROMPT = """Ты помогаешь искать по нормативным документам (электрика, пожарная безопасность) на русском, английском и грузинском.
Вопрос пользователя: «%s»
Выпиши ТОЛЬКО список из 5-10 терминов, которыми этот предмет может называться В ТЕКСТЕ СТАНДАРТА: синонимы, официальные/книжные названия, аббревиатуры, формы слова. По одному в строке, без нумерации, без пояснений."""


def expand_query(question):
    """Ask a model what a standard would CALL the thing being asked about.

    Both of the misses in real use were vocabulary gaps, not missing content:
    "электрощит" where the document says "электрощитовая", "მეორე კარები"
    where it says "დამატებითი". Lexical matching cannot cross those and a
    hand-written synonym list never ends.

    Note this is NOT the query expansion measured and rejected in October.
    That one poured every document's meta.json keywords into the term set and
    drowned the question - 21 keyword terms against the question's 3. This
    expands the QUESTION's own subject, which is a different thing, and the
    terms come in at EXPANDED_TERM_WEIGHT so they broaden reach without
    outvoting what was actually asked.

    Measured on the question that failed: relevant chunks 0 -> 4.
    """
    if not EXPAND_ENABLED:
        return []
    try:
        out = _run([AGY_BIN, "--model", EXPAND_MODEL,
                    "--print", EXPAND_PROMPT % question[:400]], EXPAND_TIMEOUT)
    except Exception as e:
        # Expansion is an improvement, never a dependency: if it fails the
        # question is still answered from its own words.
        log("query expansion unavailable (%s); continuing without it" % str(e)[:120])
        return []
    terms = []
    for line in out.splitlines():
        t = line.strip(" -*\u2022\t").strip()
        # a model that starts explaining is producing sentences, not terms
        if t and 2 < len(t) <= 60 and len(t.split()) <= 5:
            terms.append(t)
    return terms[:EXPAND_MAX_TERMS]


# ------------------------------------------------------------ CLI engines

def _run(cmd, timeout):
    """Run an engine CLI and return its answer, or raise.

    stdin is closed deliberately: with a terminal attached these CLIs wait
    three seconds for piped input before giving up, on every single question.
    """
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout,
                       stdin=subprocess.DEVNULL)
    out = (r.stdout or "").strip()
    if r.returncode != 0 or not out:
        raise RuntimeError("%s exit %s: %s" % (os.path.basename(cmd[0]),
                                               r.returncode,
                                               (r.stderr or "")[-200:].strip()))
    return out


def engine_agy(sys_prompt, user_prompt):
    """Gemini via the agy CLI. It has no system-prompt flag, so the contract
    goes at the top of the prompt. --print takes the prompt as its VALUE, so
    it must come last or it swallows the next flag."""
    return _run([AGY_BIN, "--model", AGY_MODEL,
                 "--print", sys_prompt + "\n\n" + user_prompt], ENGINE_TIMEOUT)


def engine_claude(sys_prompt, user_prompt):
    """Claude via the Claude Code CLI, with every tool denied."""
    cmd = [CLAUDE_BIN, "--print", "--model", CLAUDE_MODEL,
           "--disallowedTools"] + CLAUDE_DISALLOWED + \
          ["--append-system-prompt", sys_prompt, "-p", user_prompt]
    return _run(cmd, ENGINE_TIMEOUT)


def engine_cortex(sys_prompt, user_prompt):
    """A local model on cortex, over an OpenAI-compatible endpoint.

    Deliberately minimal request: reasoning_effort is left unset because
    "medium" is rejected by this model, and max_tokens is generous because a
    tight cap makes it truncate mid-thought and return nothing at all.

    The response's `model` field reports a file path rather than the id we
    asked for, so nothing here compares them - asserting that equality would
    fail every call for no reason.
    """
    body = json.dumps({
        "model": CORTEX_MODEL,
        "max_tokens": CORTEX_MAX_TOKENS,
        "messages": [{"role": "system", "content": sys_prompt},
                     {"role": "user", "content": user_prompt}],
    }).encode()
    req = urllib.request.Request(
        CORTEX_URL, data=body,
        headers={"Content-Type": "application/json",
                 # the endpoint wants a non-empty key but does not check it
                 "Authorization": "Bearer local"})
    with urllib.request.urlopen(req, timeout=CORTEX_TIMEOUT) as r:
        data = json.loads(r.read())
    text = (data["choices"][0]["message"].get("content") or "").strip()
    if not text:
        raise RuntimeError("cortex returned an empty message")
    return text


ENGINES = {"agy": engine_agy, "claude": engine_claude, "cortex": engine_cortex}


def run_engine(sys_prompt, user_prompt):
    """Try each engine in turn. Returns (answer, engine_name).

    A fallback chain rather than one engine because the failure being guarded
    against is an account problem - a quota, an expiry, a sign-in - which
    takes out one provider and not the other. George should not see an error
    that only Anri can fix.
    """
    errors = []
    for name in ENGINE_ORDER:
        fn = ENGINES.get(name)
        if not fn:
            log("unknown engine %r in ASK_ENGINE_ORDER" % name)
            continue
        try:
            t0 = time.time()
            out = fn(sys_prompt, user_prompt)
            log("engine %s answered in %.1fs" % (name, time.time() - t0))
            return out, name
        except Exception as e:
            errors.append("%s: %s" % (name, str(e)[:160]))
            log("engine %s failed: %s" % (name, str(e)[:200]))
    raise RuntimeError("all engines failed -> " + " | ".join(errors))


def answer_claude(question, ctx_chunks, history, titles_by_id):
    """One stateless turn: the chunks we already found, and the question.

    Its predecessor told the model to find the documents itself with grep,
    which cost 195k-1.1M input tokens per question for retrieval stage B had
    already done and discarded. Passing the chunks is a fraction of that, and
    it is why running this through a CLI subscription is affordable at all.

    No tools are given. Without them there is no agentic loop, so no
    turn-count variance, nothing to cap, and no path by which text typed into
    a Telegram chat reaches a shell.
    """
    try:
        with open(ANSWER_PROMPT_FILE, encoding="utf-8") as f:
            sys_prompt = f.read().strip()
    except OSError:
        sys_prompt = ("Отвечай по-русски, только по приведённым фрагментам "
                      "стандартов, всегда указывай документ, пункт, страницу "
                      "и точную цитату. Если ответа нет - скажи прямо.")

    clean_q = re.sub(r"\[(?:Image|File) attached:[^\]]*\]", "", question).strip()
    parts = []
    for h in history[-3:]:
        parts.append("ПРЕДЫДУЩИЙ ВОПРОС: %s\nОТВЕТ: %s" % (h["q"][:300], h["a"][:400]))
    parts.append("ФРАГМЕНТЫ ДОКУМЕНТОВ:\n%s" % build_context(ctx_chunks, titles_by_id))
    parts.append("ВОПРОС: %s" % clean_q)
    user_prompt = "\n\n".join(parts)

    images = re.findall(r"\[Image attached:\s*([^\]]+?)\]", question)
    if images:
        # The engines run with every tool denied, so they cannot open a file.
        # Say so rather than answer a photo question from the text alone.
        log("image attached but the CLI engines cannot read files")
        return ("Фото я пока прочитать не могу — опиши словами, что на нём, "
                "и я поищу по документам."), None

    text, engine = run_engine(sys_prompt, user_prompt)
    return text, {"engine": engine}


def usage_cost(usage):
    """Estimated $ for one call. For the log - not a billing record.

    None once the engine is a CLI: a subscription turn has no per-call price,
    and inventing one would make the log lie. The engine name is recorded
    instead, which is the thing worth knowing afterwards.
    """
    if not isinstance(usage, dict) and usage is not None and "engine" not in dir(usage):
        pass
    if usage is None or isinstance(usage, dict):
        return None
    rates = PRICES.get(API_MODEL)
    if not rates:
        return None
    inp, cached, out = rates
    g = lambda n: getattr(usage, n, 0) or 0
    return round((g("input_tokens") * inp
                  + g("cache_read_input_tokens") * cached
                  + g("cache_creation_input_tokens") * inp * 1.25
                  + g("output_tokens") * out) / 1e6, 5)


def log_answer(question, reply, usage, doc_ids, verdict):
    """Append-only record so a wrong answer can be found after the fact."""
    g = lambda n: (getattr(usage, n, 0) or 0) if (usage and not isinstance(usage, dict)) else 0
    row = {
        "at": datetime.datetime.now().isoformat(timespec="seconds"),
        "model": API_MODEL, "effort": API_EFFORT,
        "question": question[:500], "answer": reply[:4000],
        "docs": list(doc_ids)[:12], "verdict": verdict,
        "engine": (usage or {}).get("engine") if isinstance(usage, dict) else "api",
        "in_tokens": g("input_tokens") + g("cache_read_input_tokens")
                     + g("cache_creation_input_tokens"),
        "out_tokens": g("output_tokens"), "est_usd": usage_cost(usage),
    }
    try:
        os.makedirs(os.path.dirname(ANSWER_LOG), exist_ok=True)
        with open(ANSWER_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError as e:
        log("answer log failed: %s" % e)



# -------------------------------------------------------- citation relevance

def cited_quotes(reply):
    """The clause texts an answer claims to be quoting."""
    quotes = QUOTE_RE.findall(reply)
    if quotes:
        return quotes
    # Some answers cite without quote marks. Fall back to whatever follows the
    # document reference on a citation line.
    out = []
    for ln in reply.splitlines():
        if CITATION_RE.search(ln) and ":" in ln:
            tail = ln.split(":", 1)[1].strip()
            if len(tail) >= 8:
                out.append(tail)
    return out


SCRIPT_RANGES = (("cyrillic", "\u0400-\u04ff"),
                 ("georgian", "\u10a0-\u10ff"),
                 ("latin",    "A-Za-z"))


def scripts_of(text):
    """Which alphabets a piece of text is written in."""
    return {name for name, rng in SCRIPT_RANGES
            if re.search("[%s]" % rng, text)}


def citation_is_relevant(question, reply):
    """Does the quoted clause actually talk about what was asked?

    Checking the shape of a citation only proves the model typed a clause
    number. In testing one answer cited ПУЭ 1.7.8 for an unrelated question -
    correct format, wrong clause - and passed. That is the failure most likely
    to mislead a revisor, because it reads as sourced and gives him a specific
    reference to act on.

    Deliberately lenient: one shared content word is enough. Standards phrase
    things in their own vocabulary (a clause about УДТ answers a question about
    УЗО), and the two errors are not symmetric - escalating a correct answer
    costs one Claude call, while showing a confidently mis-sourced one costs
    George's trust in the whole tool. When in doubt, let it through and let the
    quote speak for itself; he is told to verify against the original anyway.
    """
    quotes = cited_quotes(reply)
    if not quotes:
        return True                      # nothing quoted; the shape check stands
    want = question_tokens(question)
    if not want:
        return True                      # nothing to match against

    # A Georgian question answered from a Russian standard shares no words
    # with it by construction - different alphabets - so this test cannot
    # say anything about such a pair, and applying it anyway rejected a good
    # Georgian answer that cited СП 1.13130 correctly. Judge only the quotes
    # written in the question's own script; if none are, the three remaining
    # guards (citation present, quote grounded in what was retrieved, clause
    # number real) carry the answer on their own.
    q_scripts = scripts_of(question)
    comparable = [q for q in quotes if scripts_of(q) & q_scripts] if q_scripts else []
    if not comparable:
        return True

    got = set()
    for q in comparable:
        got |= question_tokens(q)
    return bool(want & got)


# --------------------------------------------------------- quote grounding

# Verified against the text actually retrieved, in 5-word shingles, most of
# which must be present. Exact matching is too brittle - OCR leaves stray
# spacing and models normalise punctuation - while a whole-quote similarity
# score would let a real opening clause carry a fabricated ending. Requiring
# most short runs to exist means an invented phrase fails wherever it was
# invented.
QUOTE_SHINGLE = 5
QUOTE_MATCH_MIN = 0.6


def _norm_words(text):
    return re.findall(r"[a-zа-я0-9]+", text.lower().replace("ё", "е"))


def quotes_are_grounded(reply, chunks):
    """Does every «quote» in the answer actually occur in what we retrieved?

    The failure this exists for: asked what colour a protective earth
    conductor is, the local model answered "синего цвета" - blue is the
    NEUTRAL - and attributed it to a clause number that does not exist,
    quoting a sentence that appears nowhere in the corpus. It passed the
    citation-shape check and the vocabulary-relevance check, because the
    fabricated quote naturally contained the question's own words.

    Shape and topicality cannot catch invention. Only the source can. This is
    a string search over text we already hold, so it is deterministic and
    free - no model is asked to grade another model's honesty.
    """
    quotes = QUOTE_RE.findall(reply)
    if not quotes:
        return True, ""

    # Document titles are data we hand the model, and it quotes them when
    # naming a source: «Системы противопожарной защиты. Эвакуационные пути и
    # выходы» is a document's name, not a claim about a clause. Those are not
    # grounded in any chunk and never will be, so checking them rejected a
    # sound answer. Every other quote is still checked.
    titles = [" ".join(_norm_words(t)) for t in load_catalog()[1].values()]
    titles = [t for t in titles if t]

    def is_title(q):
        # Either direction: the model may quote the whole title or the part
        # of it after the designation ("СП 1.13130. <name>" -> "<name>").
        qn = " ".join(_norm_words(q))
        return bool(qn) and any(qn in t or t in qn for t in titles)

    quotes = [q for q in quotes if not is_title(q)]
    if not quotes:
        return True, ""

    hay_words = []
    for _, ch in chunks:
        hay_words.extend(_norm_words(ch))
    hay = " ".join(hay_words)
    if not hay:
        return True, ""
    for q in quotes:
        qw = _norm_words(q)
        if not qw:
            continue
        if len(qw) < QUOTE_SHINGLE:
            if " ".join(qw) not in hay:
                return False, q[:90]
            continue
        sh = [" ".join(qw[i:i + QUOTE_SHINGLE])
              for i in range(len(qw) - QUOTE_SHINGLE + 1)]
        hits = sum(1 for s in sh if s in hay)
        if hits / float(len(sh)) < QUOTE_MATCH_MIN:
            return False, q[:90]
    return True, ""


# ------------------------------------------------------- clause verification

# Any dotted clause-like number occurring in the text we retrieved.
CLAUSE_PRESENT_RE = re.compile(r"\b\d+(?:\.\d+){1,3}\b")
# A clause the answer claims to cite. Only dotted forms are checked: a bare
# "п. 7" cannot be told apart from an ordinary number in the source text, and
# a guard that fires on ambiguity gets switched off.
CLAUSE_CITED_RE = re.compile(
    r"(?:п\.|пункт|cl\.|clause|sec\.|section|§|პუნქტ\S*)\s*"
    r"(\d+(?:\.\d+){1,3})", re.I)


def cited_clauses_exist(reply, chunks):
    """Does every clause number the answer cites appear in the source?

    Quote grounding checks the TEXT of a citation. It cannot catch a real
    quote from one clause labelled with another clause's number - shape,
    vocabulary and grounding all pass, and the result is a verbatim quote
    under a number that does not say it. For an inspector copying a reference
    into a certification document that is worse than an obviously absurd
    answer, because nothing about it looks wrong.

    The number that started this work, 12.1.030, was never a clause at all:
    it was "ГОСТ 12.1.030" broken across lines by the PDF and promoted to a
    heading by the pipeline. The pipeline no longer does that, and this
    refuses to cite such a number even if one reappears.
    """
    present = set()
    for _, ch in chunks:
        present.update(CLAUSE_PRESENT_RE.findall(ch))
    for num in CLAUSE_CITED_RE.findall(reply):
        if num not in present:
            return False, num
    return True, ""



# ------------------------------------------------------------------- main

def load_catalog():
    try:
        with open(CATALOG, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return "", {}
    titles = {}
    # catalog line format: "- <id> | <title> | <lang> | <topics>"
    for line in text.splitlines():
        m = re.match(r"^-\s*([\w][\w.-]*)\s*\|\s*([^|]+)", line)
        if m:
            titles[m.group(1).strip()] = m.group(2).strip()
    return text, titles


def check_answer(question, reply, chunks):
    """All four guards, in one place. Returns (reason, message_for_george).

    These used to run only on the local model's answers and not at all on the
    escalated ones - which, at 5-6 escalations per 9 questions, meant most of
    what George read passed through no check whatsoever. The guards protected
    the path that was distrusted and skipped the path that was relied on.
    There is one path now, and everything on it is checked.
    """
    if "NOT_FOUND" in reply:
        return ("model found nothing usable in the retrieved fragments",
                "В найденных фрагментах прямого ответа нет. Попробуй "
                "переформулировать — или, если документа в базе нет, добавь его.")
    if not CITATION_RE.search(reply):
        return ("no citation in the answer",
                "Нашёл похожий текст, но не смог указать точный пункт "
                "документа — не показываю такой ответ.")
    if not citation_is_relevant(question, reply):
        return ("cited clause shares no vocabulary with the question",
                "Нашёл ссылку на пункт, но он не про то, о чём вопрос — "
                "не показываю такой ответ.")
    grounded, bad_quote = quotes_are_grounded(reply, chunks)
    if not grounded:
        return ("quoted text is not in the retrieved documents: %r" % bad_quote,
                "Ответ ссылался на цитату, которой нет в документах — "
                "не показываю такой ответ.")
    ok, bad_num = cited_clauses_exist(reply, chunks)
    if not ok:
        return ("cited clause %s does not appear in the retrieved documents" % bad_num,
                "Ответ ссылался на пункт %s, которого нет в найденных "
                "документах — не показываю такой ответ." % bad_num)
    return None, None


def found_sources(chunks, titles):
    """What we actually retrieved, so a refusal still points somewhere."""
    seen, out = set(), []
    for did, ch in chunks:
        if did in seen:
            continue
        seen.add(did)
        m = re.search(r"^###\s*(\d+(?:\.\d+){1,3})", ch, re.M)
        where = (", п. " + m.group(1)) if m else ""
        out.append("• %s%s" % (titles.get(did, did)[:70], where))
        if len(out) >= 5:
            break
    return "\n".join(out)


DOC_EXTS = {".pdf", ".docx", ".doc", ".odt", ".xodt", ".rtf"}
ARCHIVE_EXTS = {".zip"}
ATTACH_RE = re.compile(r"\[(?:File|Image) attached:\s*([^\]]+?)(?:\s*\(([^)]*)\))?\]")
# A zip arrives from a chat, so it is untrusted input: these are the limits
# that stop one file filling the disk or writing outside the corpus.
ZIP_MAX_MEMBERS = 500
ZIP_MAX_TOTAL_BYTES = 2 * 1024 ** 3      # 2 GB uncompressed across the archive


UPLOADS_DIR = os.environ.get("UPLOADS_DIR", os.path.join(ROOT, "uploads"))
# Words that mean "take the files I just sent", in the three languages the
# chat uses.
INGEST_INTENT_RE = re.compile(
    r"добав|индекс|загруз|разбер|\badd\b|\bindex\b|\bingest\b|დაამატ|ატვირთ", re.I)


def pending_uploads():
    """Files the bot downloaded but never handed to us.

    The shared bot holds staged uploads in memory and restarts itself every
    hour to pre-empt long-poll stalls. A file sent and not followed by a text
    message within that hour is forgotten: it stays on disk, the bot no longer
    mentions it, and nothing explains the silence. That is exactly how a
    264 MB archive sat unprocessed.

    So the upload directory is the source of truth, not the bot's memory.
    Anything still here is unfinished business; ingest_documents() moves what
    it consumes into done/ so this stays idempotent.
    """
    out = []
    try:
        names = sorted(os.listdir(UPLOADS_DIR))
    except OSError:
        return out
    for n in names:
        path = os.path.join(UPLOADS_DIR, n)
        if not os.path.isfile(path):
            continue
        if os.path.splitext(n)[1].lower() in DOC_EXTS | ARCHIVE_EXTS:
            # strip the bot's "<epoch>_" prefix for the name shown in chat
            out.append((path, re.sub(r"^\d{10,}_", "", n)))
    return out


def attached_documents(question):
    """Documents sent to the chat, as (path, display name).

    The bot downloads an upload into its container and passes the HOST path in
    the prompt text, so the bridge - which runs on the host - can open it
    directly. With staging on, several files plus a caption arrive as one turn,
    which is what makes "here are 3 PDFs" a single ingestion.
    """
    out = []
    for path, name in ATTACH_RE.findall(question):
        path = path.strip()
        ext = os.path.splitext(path)[1].lower()
        if ext in DOC_EXTS | ARCHIVE_EXTS and os.path.isfile(path):
            out.append((path, (name or os.path.basename(path)).strip()))
    return out


def unique_name(dest_dir, name, zf, member):
    """A name that will not silently overwrite something already there.

    Flattening paths to their basename is what makes zip-slip impossible, but
    it also means two documents filed under different folders collide. In a
    real upload three of 160 did, and two of those pairs sat in unrelated
    topic folders - so overwriting would have thrown away a document without
    anyone noticing.

    Identical content is a true duplicate and is skipped (None). Different
    content keeps both, the second suffixed.
    """
    dest = os.path.join(dest_dir, name)
    if not os.path.exists(dest):
        return name
    import hashlib

    def digest_file(path):
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for b in iter(lambda: f.read(1 << 20), b""):
                h.update(b)
        return h.hexdigest()

    h_new = hashlib.sha256()
    with zf.open(member) as src:
        for b in iter(lambda: src.read(1 << 20), b""):
            h_new.update(b)
    if h_new.hexdigest() == digest_file(dest):
        return None
    stem, ext = os.path.splitext(name)
    for i in range(2, 100):
        cand = "%s (%d)%s" % (stem, i, ext)
        if not os.path.exists(os.path.join(dest_dir, cand)):
            return cand
    return None


def unpack_archive(path, dest_dir):
    """Documents out of a zip, into the corpus. Returns (added, skipped, error).

    A zip from a chat is untrusted, so this never uses extractall():

      * member names are reduced to their basename, so "../../.ssh/authorized_keys"
        becomes "authorized_keys" and lands in the corpus like anything else -
        the zip-slip write outside the target directory cannot happen;
      * only members whose extension is a document type are taken, so an archive
        of a project folder contributes its standards and ignores the rest;
      * the declared uncompressed size is summed BEFORE extracting, so a zip
        bomb is refused rather than discovered when the disk fills.
    """
    import zipfile

    added, skipped = [], []
    try:
        with zipfile.ZipFile(path) as z:
            members = [m for m in z.infolist() if not m.is_dir()]
            if len(members) > ZIP_MAX_MEMBERS:
                return [], [], ("В архиве слишком много файлов (%d). "
                                "Пришлите архив поменьше." % len(members))
            total = sum(m.file_size for m in members)
            if total > ZIP_MAX_TOTAL_BYTES:
                return [], [], ("Архив слишком большой в распакованном виде "
                                "(%.1f ГБ)." % (total / 1024 ** 3))
            for m in members:
                # basename only: defeats both absolute paths and ".." traversal
                base = os.path.basename(m.filename.replace("\\", "/"))
                if not base or os.path.splitext(base)[1].lower() not in DOC_EXTS:
                    if base:
                        skipped.append(base)
                    continue
                safe = unique_name(dest_dir,
                                   re.sub(r"[\\/:*?\"<>|]", "_", base), z, m)
                if safe is None:        # byte-identical copy already present
                    continue
                with z.open(m) as src, open(os.path.join(dest_dir, safe), "wb") as dst:
                    shutil.copyfileobj(src, dst)
                added.append(safe)
    except (zipfile.BadZipFile, OSError) as e:
        return [], [], "Не смог открыть архив: %s" % e
    return added, skipped, None


def ingest_documents(docs):
    """Copy into the corpus and reindex. Replaces George's Update-Standards.bat.

    Adding a document used to mean putting it in a folder on his laptop and
    double-clicking a .bat. Sending it to the chat he already asks questions in
    is one less thing to explain, and it is the same path the questions take.
    """
    raw = os.environ.get("STANDARDS_RAW", os.path.join(ROOT, "corpus"))
    os.makedirs(raw, exist_ok=True)
    added, skipped = [], []
    for path, name in docs:
        if os.path.splitext(path)[1].lower() in ARCHIVE_EXTS:
            progress("📦 Распаковываю «%s»…" % name)
            got, miss, err = unpack_archive(path, raw)
            if err:
                return err
            added.extend(got)
            skipped.extend(miss)
            continue
        safe = re.sub(r"[\\/:*?\"<>|]", "_", name) or os.path.basename(path)
        dest = os.path.join(raw, safe)
        try:
            # EACCES on a file that exists means the Bot API server's 0640
            # root:root download mode; the bot chmods 0644 on download, so this
            # should not happen - but say which file if it does.
            shutil.copyfile(path, dest)
            added.append(safe)
        except OSError as e:
            log("ingest copy failed for %s: %s" % (name, e))
            return ("Не смог прочитать файл «%s»: %s\n"
                    "Перешли его ещё раз или напиши Анри." % (name, e))
    if not added:
        if skipped:
            # An archive with nothing indexable in it: say so, and say what was
            # in it, rather than a bare "nothing to add" he cannot act on.
            return ("В архиве нет документов, которые я понимаю "
                    "(PDF, DOC, DOCX, ODT). Пропустил: %s"
                    % ", ".join(skipped[:10]))
        return "Не нашёл, что добавить."

    progress("📥 Добавляю %d док. в базу — это займёт минуту…" % len(added))
    env = dict(os.environ)
    env.update({"STANDARDS_ROOT": ROOT, "STANDARDS_RAW": raw,
                "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
    r = subprocess.run([sys.executable,
                        os.path.join(ROOT, "pipeline", "update.py")],
                       capture_output=True, text=True, encoding="utf-8",
                       cwd=ROOT, env=env, timeout=3600)
    if r.returncode != 0:
        log("pipeline failed: %s" % (r.stderr or "")[-600:])
        return ("Файл сохранил, но не смог построить индекс. "
                "Напиши Анри — он посмотрит.\n\n" + ", ".join(added))
    # Move consumed uploads aside so a later sweep does not redo them.
    done = os.path.join(UPLOADS_DIR, "done")
    for path, _name in docs:
        if os.path.abspath(path).startswith(os.path.abspath(UPLOADS_DIR) + os.sep):
            try:
                os.makedirs(done, exist_ok=True)
                shutil.move(path, os.path.join(done, os.path.basename(path)))
            except OSError as e:
                log("could not archive consumed upload %s: %s" % (path, e))

    total = len(os.listdir(DOCS_DIR)) if os.path.isdir(DOCS_DIR) else 0
    msg = ("Готово. Добавил:\n• " + "\n• ".join(added[:25]))
    if len(added) > 25:
        msg += "\n…и ещё %d" % (len(added) - 25)
    if skipped:
        msg += "\n\nПропустил (не документы): %s" % ", ".join(skipped[:8])
        if len(skipped) > 8:
            msg += " и ещё %d" % (len(skipped) - 8)
    return msg + "\n\nВсего документов в базе: %d. Можно спрашивать." % total


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-p", "--prompt", required=True)
    ap.add_argument("--fresh", action="store_true")
    args = ap.parse_args()
    question = args.prompt.strip()

    t0 = time.time()
    history = [] if args.fresh else load_history()
    if args.fresh:
        save_history([])

    # "/pro" used to switch engines. There is only one engine now, so the
    # prefix is accepted and ignored rather than failing in George's face.
    question = re.sub(r"^(\[From:[^\]]*\]\s*)?(\[Replying[^\]]*\]\s*)*PRO:\s*",
                      lambda m: m.group(0).replace("PRO:", "").rstrip(),
                      question, count=1)

    # A document sent to the chat is an index request, not a question. Handled
    # before routing because there is nothing to retrieve from yet, and the
    # bridge serialises turns, so this cannot race a question mid-reindex.
    docs = attached_documents(question)
    if not docs and INGEST_INTENT_RE.search(question):
        # "добавь" with nothing attached: the bot may have forgotten a staged
        # file across its hourly restart. Look on disk before saying no.
        docs = pending_uploads()
        if docs:
            log("sweeping %d orphaned upload(s)" % len(docs))
    if docs:
        reply = ingest_documents(docs)
        print(reply)
        log_answer(question, reply, None, [], "ingest")
        history.append({"q": "[добавление документов]", "a": reply})
        save_history(history)
        return

    catalog_text, titles = load_catalog()
    if not catalog_text:
        # Adding a document is now "send it to this chat", not a .bat on a
        # laptop, so the empty-index message has to say that.
        print("База документов пока пустая. Пришли сюда файлы стандартов "
              "(PDF, DOC, DOCX) — я их добавлю, и можно будет спрашивать.")
        return

    expanded = expand_query(question)
    if expanded:
        log("expanded: %s" % expanded)
        progress("🔎 Ищу синонимы…")
    terms, doc_ids = route_lexical(question, load_meta_index(), expanded=expanded)
    # The router works from model-written keywords and can name an id that no
    # longer exists; an empty list makes retrieve() scan everything, which is
    # the safe fallback.
    doc_ids = [d for d in doc_ids if d in titles]
    log(f"route {time.time()-t0:.1f}s: terms={terms} docs={doc_ids}")
    if doc_ids:
        names = ", ".join(titles.get(d, d) for d in doc_ids[:5])
        more = f" (+{len(doc_ids)-5})" if len(doc_ids) > 5 else ""
        progress(f"📚 Смотрю: {names}{more}")

    chunks = fuse(question, retrieve(doc_ids, terms))
    log(f"retrieve {time.time()-t0:.1f}s: {len(chunks)} chunks")
    if not chunks:
        reply = ("По этим словам ничего не нашёл в документах. Попробуй "
                 "переформулировать — например «розетка» вместо «штепсель».")
        print(reply)
        log_answer(question, reply, None, doc_ids, "no-chunks")
        history.append({"q": question, "a": reply})
        save_history(history)
        return

    progress("🧠 Читаю найденные пункты…")
    try:
        reply, usage = answer_claude(question, chunks, history, titles)
    except Exception as e:
        # Network down, key missing, service error - all look the same to
        # George, so say the one thing he can act on. There is no local model
        # behind this any more: no connection means no answer, which is the
        # honest outcome rather than a weak guess.
        name = type(e).__name__
        log(f"api call failed: {name}: {e}")
        reply = ("Не удалось связаться с сервером Claude. Проверь, что "
                 "ноутбук в сети, и попробуй ещё раз. Если повторяется — "
                 "напиши Анри.")
        print(reply)
        log_answer(question, reply, None, doc_ids, "api-error:" + name)
        return
    log(f"answer {time.time()-t0:.1f}s")

    reason, message = check_answer(question, reply, chunks)
    if reason:
        log(f"answer rejected: {reason}")
        sources = found_sources(chunks, titles)
        reply = message
        if sources:
            # A rejection that names where to look is still useful; a bare
            # "no" sends him back to the 4-5 hours this is meant to replace.
            reply += "\n\nСмотрел здесь — проверь сам:\n" + sources
    log_answer(question, reply, usage, doc_ids, reason or "ok")

    print(reply)
    history.append({"q": question, "a": reply})
    save_history(history)



if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # the bridge shows stdout; keep failures readable
        print(f"Внутренняя ошибка помощника: {e}")
        raise

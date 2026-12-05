"""Step 1 of the database check: every fact against its own source, no agents.

For each fact: is its verbatim quote in the text of its source URL, and is
its value in the quote? Each URL is fetched once into CACHE (downloads are
untrusted data: run this with ``python3 -I``).

usage: python3 -I verify.py STAGE_DIR CACHE_DIR OUT_DIR [fetch|extract|match|all]
"""
import concurrent.futures as cf
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import zipfile
from collections import Counter, defaultdict

STAGE, CACHE, OUT = sys.argv[1:4]
STEP = sys.argv[4] if len(sys.argv) > 4 else "all"
UA = "Mozilla/5.0 (compatible; esfex-datacheck/0.1)"
os.makedirs(CACHE, exist_ok=True)
os.makedirs(OUT, exist_ok=True)


def facts():
    for fn in sorted(os.listdir(STAGE)):
        if not fn.endswith(".jsonl"):
            continue
        region = fn[:-6]
        for line in open(os.path.join(STAGE, fn), encoding="utf-8"):
            if not line.strip():
                continue
            r = json.loads(line)
            for i, f in enumerate(r.get("facts", [])):
                yield region, r["key"], i, f


def uid(url):
    return hashlib.sha1(url.encode()).hexdigest()[:16]


# ── fetch ────────────────────────────────────────────────────────────

def fetch_one(url):
    base = os.path.join(CACHE, uid(url))
    if os.path.exists(base + ".meta"):
        return
    t0 = time.time()
    get = re.sub(r"(web\.archive\.org/web/\d+)(?!id_)/", r"\1id_/", url)
    try:
        p = subprocess.run(
            ["curl", "-sS", "-L", "--compressed", "--max-time", "120", "--retry", "2",
             "-A", UA, "-o", base + ".bin", "-w", "%{http_code}\t%{content_type}\t%{url_effective}",
             get], capture_output=True, text=True, timeout=400)
        code, ctype, eff = (p.stdout.split("\t") + ["", "", ""])[:3]
        meta = {"url": url, "http": code, "type": ctype, "final": eff,
                "error": p.stderr.strip()[:300], "s": round(time.time() - t0, 1)}
    except Exception as e:  # noqa: BLE001
        meta = {"url": url, "http": "", "type": "", "final": "", "error": repr(e)[:300]}
    json.dump(meta, open(base + ".meta", "w"))


def fetch_all(urls):
    by_host = defaultdict(list)
    for u in urls:
        by_host[urllib.parse.urlsplit(u).netloc].append(u)

    def host_job(us):
        for u in us:
            fetch_one(u)
            time.sleep(1.0)

    with cf.ThreadPoolExecutor(8) as ex:
        list(ex.map(host_job, by_host.values()))


# ── extract ──────────────────────────────────────────────────────────

def text_of(path, ctype):
    data = open(path, "rb").read()
    if data[:5] == b"%PDF-":
        p = subprocess.run(["pdftotext", "-enc", "UTF-8", path, "-"],
                           capture_output=True, timeout=300)
        return "pdf", p.stdout.decode("utf-8", "replace")
    if data[:2] == b"PK":
        try:
            z = zipfile.ZipFile(path)
        except zipfile.BadZipFile:
            return "zip?", ""
        names = z.namelist()
        parts = [n for n in names if re.match(r"(ppt/slides/slide\d+|word/document|xl/sharedStrings)\.xml$", n)]
        txt = " ".join(re.sub(r"<[^>]+>", " ", z.read(n).decode("utf-8", "replace")) for n in sorted(parts))
        return "office", html.unescape(txt)
    head = data[:200].lstrip()
    if head[:1] in (b"{", b"["):
        try:
            obj = json.loads(data.decode("utf-8", "replace"))
            out = []

            def walk(o):
                if isinstance(o, dict):
                    for v in o.values():
                        walk(v)
                elif isinstance(o, list):
                    for v in o:
                        walk(v)
                elif isinstance(o, str):
                    out.append(o)
            walk(obj)
            return "json", " ".join(out)
        except ValueError:
            pass
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(data, "lxml")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    return "html", soup.get_text(" ")


def extract_all(urls):
    for u in urls:
        base = os.path.join(CACHE, uid(u))
        if (os.path.exists(base + ".txt") and (os.path.exists(base + ".layout")
                or not open(base + ".bin", "rb").read(5) == b"%PDF-")) or not os.path.exists(base + ".bin"):
            continue
        meta = json.load(open(base + ".meta"))
        try:
            kind, txt = text_of(base + ".bin", meta.get("type", ""))
        except Exception as e:  # noqa: BLE001
            kind, txt = "error:" + repr(e)[:100], ""
        meta["kind"] = kind
        meta["chars"] = len(txt)
        json.dump(meta, open(base + ".meta", "w"))
        open(base + ".txt", "w", encoding="utf-8").write(txt)
        if kind == "pdf":
            p = subprocess.run(["pdftotext", "-layout", "-enc", "UTF-8", base + ".bin", "-"],
                               capture_output=True, timeout=300)
            open(base + ".layout", "w", encoding="utf-8").write(p.stdout.decode("utf-8", "replace"))


# ── match ────────────────────────────────────────────────────────────

_DASH = dict.fromkeys(map(ord, "‐‑‒–—―−﹣－"), "-")
_QUOT = dict.fromkeys(map(ord, "‘’‚‛′`´"), "'") | dict.fromkeys(map(ord, "“”„‟″"), '"')


def norm(s, dehyphen=False):
    s = unicodedata.normalize("NFKC", s or "").replace("­", "")
    s = s.translate(_DASH).translate(_QUOT).lower()
    if dehyphen:
        s = re.sub(r"-\s*\n\s*", "", s)
    return re.sub(r"\s+", "", s)


def segments(quote):
    parts = re.split(r"\[?(?:\.\.\.|…)\]?", quote)
    return [p for p in (norm(x) for x in parts) if len(p) >= 3]


def quote_in(quote, texts):
    segs = segments(quote)
    if not segs:
        return "empty_quote", 0.0
    for t in texts:
        pos, ok = 0, True
        for s in segs:
            j = t.find(s, pos)
            if j < 0:
                ok = False
                break
            pos = j + len(s)
        if ok:
            return "exact", 100.0
    from rapidfuzz import fuzz
    best = max(min(fuzz.partial_ratio(s, t) for s in segs) for t in texts if t) if any(texts) else 0.0
    return ("near" if best >= 95 else "weak" if best >= 85 else "not_found"), round(best, 1)


def _subseq(tok, win):
    it = iter(win)
    return all(ch in it for ch in tok)


def table_row_in(quote, layout_lines):
    toks = [norm(t) for t in re.split(r"[\s|]+", quote) if norm(t)]
    if len(toks) < 2:
        return False
    for i in range(len(layout_lines)):
        win = "".join(layout_lines[i:i + 4])
        if all(t in win or (len(t) >= 6 and _subseq(t, win)) for t in toks):
            return True
    return False


_NUM = re.compile(r"\d+(?:[.,  ]\d{3})*(?:[.,]\d+)?|\d+")


def numbers(q):
    q = unicodedata.normalize("NFKC", q)
    out = set()
    for m in _NUM.finditer(q):
        s = m.group(0).replace(" ", " ")
        cands = set()
        for dec in (".", ","):
            t = s.replace(" ", "")
            thou = "," if dec == "." else "."
            if re.fullmatch(r"\d{1,3}(\%s\d{3})+" % thou, t):
                cands.add(float(t.replace(thou, "")))
            t2 = t.replace(thou, "") if re.search(r"\%s\d{3}(\D|$)" % thou, t) else t
            try:
                cands.add(float(t2.replace(dec, ".")))
            except ValueError:
                pass
        out |= cands
    for t in re.findall(r"\d+(?:[.,]\d+)?", q):
        out.add(float(t.replace(",", ".")))
        out.add(float(t.replace(",", "").replace(".", "")) if re.fullmatch(r"\d{1,3}[.,]\d{3}", t) else 0.0)
    for a, b in re.findall(r"(\d+(?:\.\d+)?)\s*[x×*]\s*(\d+(?:\.\d+)?)", q):
        out.add(float(a) * float(b))
    for a in re.findall(r"(\d+(?:\.\d+)?)\s*万", q):
        out.add(float(a) * 1e4)
    return out


SCALES = (1, 1e3, 1e-3, 1e4 * 1e-3, 1e6, 1e-6, 1e8 * 1e-3)


def value_in(f):
    p, v, q = f["parameter"], f["value"], f.get("quote") or ""
    rep = f.get("value_as_reported") or ""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        ns = numbers(q)
        ok = any(abs(n * s - v) <= 0.005 * max(abs(v), 1e-9) for n in ns for s in SCALES)
        return "ok" if ok else "mismatch"
    if p == "commissioned":
        y = str(v)[:4]
        nq = unicodedata.normalize("NFKC", q)
        years = set(re.findall(r"(?<!\d)(\d{4})(?!\d)", nq))
        for era, base in (("昭和", 1925), ("平成", 1988), ("令和", 2018)):
            for n in re.findall(era + r"\s*(\d{1,2}|元)\s*年", nq):
                years.add(str(base + (1 if n == "元" else int(n))))
        for n in re.findall(r"['‘’](\d{2})(?!\d)", q):
            years.add(("19" if int(n) > 40 else "20") + n)
        return "ok" if y in years else "mismatch"
    nq = norm(q)
    if rep and norm(rep) in nq:
        return "ok"
    aliases = [str(v)] + [a for a in re.split(r"[()（）/,;]| - | – ", str(v)) if len(a.strip()) >= 3]
    if any(norm(a) in nq for a in aliases if norm(a)):
        return "ok"
    return "code" if p in ("status", "configuration", "technology") else "check"


def match_all(rows):
    texts, layouts = {}, {}
    out = []
    for region, key, i, f in rows:
        url = (f.get("source") or {}).get("url") or ""
        base = os.path.join(CACHE, uid(url))
        meta = json.load(open(base + ".meta")) if os.path.exists(base + ".meta") else {}
        if url not in texts:
            raw = open(base + ".txt", encoding="utf-8").read() if os.path.exists(base + ".txt") else ""
            texts[url] = (norm(raw), norm(raw, dehyphen=True)) if raw else ("",)
            lay = open(base + ".layout", encoding="utf-8").read() if os.path.exists(base + ".layout") else ""
            layouts[url] = [x for x in (norm(l) for l in lay.splitlines()) if x]
        http = meta.get("http", "")
        if not texts[url][0]:
            qs, score = ("blocked" if http in ("401", "403", "429") else
                         "fetch_failed" if not http.startswith("2") else "no_text"), 0.0
        else:
            qs, score = quote_in(f.get("quote") or "", texts[url])
            if qs not in ("exact", "near") and layouts.get(url) and table_row_in(f.get("quote") or "", layouts[url]):
                qs, score = "table_row", 100.0
        vs = value_in(f)
        auto = qs in ("exact", "near", "table_row") and vs in ("ok", "code")
        out.append({"id": f"{region}:{key}:{i}", "region": region, "key": key, "i": i,
                    "parameter": f["parameter"], "value": f["value"], "url": url,
                    "http": http, "kind": meta.get("kind", ""), "quote_status": qs,
                    "quote_score": score, "value_status": vs, "auto_verified": auto})
    with open(os.path.join(OUT, "facts.jsonl"), "w", encoding="utf-8") as fo:
        for r in out:
            fo.write(json.dumps(r, ensure_ascii=False) + "\n")
    return out


def report(out):
    print(f"facts {len(out)}, auto-verified {sum(r['auto_verified'] for r in out)}")
    for field in ("quote_status", "value_status"):
        print(field, dict(Counter(r[field] for r in out).most_common()))
    by = defaultdict(Counter)
    for r in out:
        by[r["region"]]["facts"] += 1
        by[r["region"]]["auto"] += r["auto_verified"]
    for reg, c in sorted(by.items()):
        print(f"  {reg:14} {c['auto']:5}/{c['facts']:5} auto-verified ({100 * c['auto'] / c['facts']:.0f} %)")
    bad = Counter(urllib.parse.urlsplit(r["url"]).netloc for r in out
                  if r["quote_status"] in ("blocked", "fetch_failed", "no_text"))
    print("hosts not read:", bad.most_common(15))


rows = list(facts())
urls = sorted({(f.get("source") or {}).get("url") or "" for *_, f in rows} - {""})
if STEP in ("fetch", "all"):
    fetch_all(urls)
if STEP in ("extract", "all"):
    extract_all(urls)
if STEP in ("match", "all"):
    report(match_all(rows))

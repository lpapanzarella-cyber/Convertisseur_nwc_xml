#!/usr/bin/env python3
"""
Recherche en ligne de partitions par titre et/ou compositeur.

Sources :
  • IMSLP (Petrucci Music Library) — domaine public, PDFs auto-téléchargeables
  • MuseScore.com — recherche publique, ouverture dans le navigateur
                    (téléchargement avec votre compte MuseScore Pro)
  • CPDL (Choral Public Domain Library) — répertoire choral, accès via wiki

Utilisation comme CLI :
    python3 web_search.py "Aftonen" "Alfvén"
    python3 web_search.py --source musescore "Aftonen"
    python3 web_search.py --diagnose             # check de connectivité

Utilisation comme module :
    from web_search import search_all_with_status, download_imslp
    outcomes = search_all_with_status(title="Aftonen", composer="Alfvén")
    for o in outcomes:
        print(o.source, len(o.results), o.error)
"""
import sys
import os
import re
import ssl
import json
import html
import urllib.parse
import urllib.request
import urllib.error
from dataclasses import dataclass, field, asdict
from typing import List, Optional, Tuple

USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/120.0.0.0 Safari/537.36")
TIMEOUT = 20


# ---------------------------------------------------------------------------
# SSL: macOS Python.org installs sometimes ship without a CA bundle, which
# causes "CERTIFICATE_VERIFY_FAILED" against any HTTPS site. We try certifi
# first (often available transitively), then the system default. As a last
# resort, if SSL setup itself fails we use an unverified context with a clear
# warning logged through SSL_WARNING (callers can surface it).
# ---------------------------------------------------------------------------
SSL_WARNING = ""


def _make_ssl_context():
    global SSL_WARNING
    try:
        import certifi  # type: ignore
        try:
            return ssl.create_default_context(cafile=certifi.where())
        except Exception as e:
            SSL_WARNING = f"Échec certifi : {e}"
    except ImportError:
        pass
    try:
        return ssl.create_default_context()
    except Exception as e:
        SSL_WARNING = (f"Aucun magasin de certificats utilisable : {e}. "
                       "Lancez 'Install Certificates.command' fourni avec "
                       "Python (Applications/Python 3.x/), ou installez "
                       "certifi : pip3 install --user certifi")
        return ssl._create_unverified_context()


_SSL_CONTEXT = _make_ssl_context()


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------
@dataclass
class SearchResult:
    title: str
    composer: str
    source: str            # 'imslp' | 'musescore' | 'cpdl'
    page_url: str
    file_type: str = ""    # 'page' | 'pdf' | 'mscz' | 'midi'
    download_url: Optional[str] = None
    can_auto_download: bool = False
    summary: str = ""
    extra: dict = field(default_factory=dict)

    def short(self) -> str:
        s = self.source.upper().ljust(11)
        return (f"[{s}] {self.title}  —  {self.composer or '?'}\n"
                f"            {self.page_url}")


@dataclass
class SourceOutcome:
    """Result of querying a single source. error=None means success."""
    source: str
    results: List[SearchResult] = field(default_factory=list)
    error: Optional[str] = None


# ---------------------------------------------------------------------------
# HTTP helpers (raise on error so callers can show the failure)
# ---------------------------------------------------------------------------
def _http_get(url: str, headers: Optional[dict] = None,
              timeout: int = TIMEOUT) -> Tuple[str, int]:
    h = {"User-Agent": USER_AGENT,
         "Accept-Language": "fr,en;q=0.8"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CONTEXT) as resp:
        status = resp.status
        raw = resp.read()
        try:
            return raw.decode("utf-8"), status
        except UnicodeDecodeError:
            return raw.decode("latin-1", errors="replace"), status


def _http_get_bytes(url: str, headers: Optional[dict] = None,
                    timeout: int = 60) -> Tuple[bytes, int]:
    h = {"User-Agent": USER_AGENT}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CONTEXT) as resp:
        return resp.read(), resp.status


def _format_error(e: Exception) -> str:
    """Turn an exception into a short, user-readable message."""
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code} ({e.reason})"
    if isinstance(e, urllib.error.URLError):
        reason = getattr(e, "reason", e)
        sreason = str(reason)
        if "CERTIFICATE_VERIFY_FAILED" in sreason or "SSL" in sreason.upper():
            return (f"Erreur SSL : {sreason}. Sur macOS, ouvrez le dossier "
                    "Applications/Python 3.x/ et double-cliquez sur "
                    "« Install Certificates.command », puis relancez l'app.")
        if ("nodename nor servname" in sreason
                or "Name or service not known" in sreason):
            return f"Hôte introuvable (DNS) : {sreason}"
        return f"Erreur réseau : {sreason}"
    if isinstance(e, (TimeoutError, OSError)):
        return f"Délai dépassé / connexion impossible : {e}"
    if isinstance(e, json.JSONDecodeError):
        return f"Réponse invalide (JSON malformé) : {e}"
    return f"{type(e).__name__}: {e}"


# ---------------------------------------------------------------------------
# IMSLP — public domain music, MediaWiki API
# ---------------------------------------------------------------------------
IMSLP_API = "https://imslp.org/api.php"
IMSLP_BASE = "https://imslp.org"
IMSLP_DISCLAIMER_COOKIE = "imslpdisclaimeraccepted=yes"


def search_imslp(title: str, composer: str = "", limit: int = 15
                 ) -> List[SearchResult]:
    """Raises on network/parse error; returns results otherwise."""
    query = f"{title} {composer}".strip() if composer else title
    if not query:
        return []
    params = {
        "action": "query",
        "list": "search",
        "srsearch": query,
        "srnamespace": "0",
        "format": "json",
        "srlimit": str(limit),
    }
    url = IMSLP_API + "?" + urllib.parse.urlencode(params)
    body, _ = _http_get(url)
    data = json.loads(body)
    results = []
    for item in data.get("query", {}).get("search", []):
        page_title = item.get("title", "")
        composer_str = ""
        m = re.search(r"\(([^()]+)\)\s*$", page_title)
        if m:
            composer_str = m.group(1).strip()
        page_url = (IMSLP_BASE + "/wiki/"
                    + urllib.parse.quote(page_title.replace(" ", "_"),
                                         safe="(),"))
        snippet = re.sub(r"<[^>]+>", "", item.get("snippet", ""))
        snippet = html.unescape(snippet).strip()
        results.append(SearchResult(
            title=page_title, composer=composer_str, source="imslp",
            page_url=page_url, file_type="page",
            can_auto_download=False, summary=snippet[:200],
            extra={"pageid": item.get("pageid")}))
    return results


def imslp_list_files(work_page_url: str, max_files: int = 25
                     ) -> List[Tuple[str, str, str]]:
    """Return [(label, file_type, download_url), …] from an IMSLP work page."""
    page_html, _ = _http_get(work_page_url,
                             headers={"Cookie": IMSLP_DISCLAIMER_COOKIE})
    files = []
    pat = re.compile(
        r'(?:Special:ReverseLookup/(\d+))'
        r'|(?:Special:IMSLPDisclaimer[^>]+ridtargettarget="?(\d+))',
        re.IGNORECASE)
    seen = set()
    for m in pat.finditer(page_html):
        rid = m.group(1) or m.group(2)
        if not rid or rid in seen:
            continue
        seen.add(rid)
        start = max(0, m.start() - 500)
        chunk = page_html[start:m.end() + 500]
        label_match = re.search(r'>\s*([^<>]{3,100}?\.pdf)\s*<', chunk,
                                re.IGNORECASE)
        label = (label_match.group(1).strip() if label_match
                 else f"Fichier #{rid}")
        files.append((label, "pdf",
                      f"{IMSLP_BASE}/wiki/Special:ReverseLookup/{rid}"))
        if len(files) >= max_files:
            break
    if not files:
        for m in re.finditer(
                r'href="(https?://[^"]+\.pdf|/files/imglnks/[^"]+\.pdf)"',
                page_html):
            url = m.group(1)
            if url.startswith("/"):
                url = IMSLP_BASE + url
            label = url.rsplit("/", 1)[-1]
            files.append((label, "pdf", url))
            if len(files) >= max_files:
                break
    return files


def download_imslp(download_url: str, target_path: str) -> bool:
    try:
        data, _ = _http_get_bytes(
            download_url,
            headers={"Cookie": IMSLP_DISCLAIMER_COOKIE,
                     "Referer": IMSLP_BASE + "/"})
    except Exception as e:
        print(f"IMSLP download failed: {_format_error(e)}", file=sys.stderr)
        return False
    if not data or len(data) < 1024:
        return False
    if data[:5] not in (b"%PDF-", b"%PDF\n", b"%PDF\r"):
        if (data[:200].lower().startswith(b"<!doctype html")
                or b"<html" in data[:200].lower()):
            print("IMSLP returned HTML (disclaimer page) instead of PDF",
                  file=sys.stderr)
            return False
    with open(target_path, "wb") as f:
        f.write(data)
    return True


# ---------------------------------------------------------------------------
# MuseScore.com — public search, browser-like headers to dodge soft blocks
# ---------------------------------------------------------------------------
MUSESCORE_SEARCH = "https://musescore.com/sheetmusic"

# Cloudflare protects MuseScore. urllib still has a recognizable TLS
# fingerprint, so even with these headers we may get a 403. The dialog
# always shows a "open in browser" fallback in that case.
MUSESCORE_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                   "Version/17.4.1 Safari/605.1.15"),
    "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/webp,image/apng,*/*;q=0.8"),
    "Accept-Language": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Cache-Control": "max-age=0",
}


def musescore_search_url(title: str, composer: str = "") -> str:
    """Return the public search URL for MuseScore.com (always openable)."""
    query = f"{composer} {title}".strip() if composer else title
    return MUSESCORE_SEARCH + "?" + urllib.parse.urlencode({"text": query})


def search_musescore(title: str, composer: str = "", limit: int = 15
                     ) -> List[SearchResult]:
    if not (title or composer):
        return []
    url = musescore_search_url(title, composer)
    page, _ = _http_get(url, headers=MUSESCORE_HEADERS)
    return _parse_musescore_results(page, url, limit)


def _parse_musescore_results(page_html: str, search_url: str,
                             limit: int) -> List[SearchResult]:
    m = re.search(
        r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.+?)</script>',
        page_html, re.DOTALL)
    scores = []
    if m:
        try:
            data = json.loads(m.group(1))
            scores = _walk_for_scores(data)
        except json.JSONDecodeError:
            pass
    if not scores:
        for m in re.finditer(
                r'href="(https?://musescore\.com/[^"]*?/scores?/\d+[^"]*)"',
                page_html):
            url = m.group(1)
            scores.append({"_fallback_url": url,
                           "title": url.rsplit("/", 1)[-1]})
    results = []
    for s in scores[:limit]:
        page_url = (s.get("_fallback_url")
                    or s.get("url")
                    or s.get("href")
                    or s.get("share_url")
                    or "")
        if not page_url and s.get("id"):
            page_url = f"https://musescore.com/score/{s.get('id')}"
        if not page_url:
            continue
        if not page_url.startswith("http"):
            page_url = "https://musescore.com" + page_url
        title = s.get("title") or s.get("name") or "(sans titre)"
        composer = (s.get("composer_name") or s.get("composer")
                    or (s.get("user") or {}).get("name", "") or "")
        uploader = (s.get("user") or {}).get("name", "")
        extra_label = (f"(uploadé par {uploader})"
                       if uploader and composer == uploader else "")
        summary = (s.get("description") or "")[:200].strip()
        results.append(SearchResult(
            title=str(title), composer=str(composer), source="musescore",
            page_url=page_url, file_type="mscz",
            can_auto_download=False,
            summary=summary + (" " + extra_label if extra_label else ""),
            extra={"id": s.get("id"), "uploader": uploader}))
    return results


def _walk_for_scores(obj, max_depth: int = 8):
    if max_depth <= 0:
        return []
    if isinstance(obj, dict):
        for key in ("scores", "results", "items", "data", "hits", "documents"):
            v = obj.get(key)
            if isinstance(v, list) and v and isinstance(v[0], dict):
                if any(("title" in x or "name" in x)
                       and ("id" in x or "url" in x or "href" in x
                            or "share_url" in x)
                       for x in v[:3]):
                    return v
        for v in obj.values():
            r = _walk_for_scores(v, max_depth - 1)
            if r:
                return r
    elif isinstance(obj, list):
        if obj and isinstance(obj[0], dict):
            if any(("title" in x or "name" in x)
                   and ("id" in x or "url" in x or "href" in x
                        or "share_url" in x)
                   for x in obj[:3]):
                return obj
        for v in obj:
            r = _walk_for_scores(v, max_depth - 1)
            if r:
                return r
    return []


# ---------------------------------------------------------------------------
# CPDL — Choral Public Domain Library, MediaWiki
# ---------------------------------------------------------------------------
CPDL_API = "https://www.cpdl.org/wiki/api.php"
CPDL_BASE = "https://www.cpdl.org/wiki"


def search_cpdl(title: str, composer: str = "", limit: int = 15
                ) -> List[SearchResult]:
    query = f"{title} {composer}".strip() if composer else title
    if not query:
        return []
    params = {
        "action": "query", "list": "search",
        "srsearch": query, "format": "json", "srlimit": str(limit),
    }
    url = CPDL_API + "?" + urllib.parse.urlencode(params)
    body, _ = _http_get(url)
    data = json.loads(body)
    results = []
    for item in data.get("query", {}).get("search", []):
        page_title = item.get("title", "")
        page_url = (CPDL_BASE + "/index.php?title="
                    + urllib.parse.quote(page_title.replace(" ", "_")))
        snippet = re.sub(r"<[^>]+>", "", item.get("snippet", ""))
        snippet = html.unescape(snippet).strip()
        results.append(SearchResult(
            title=page_title, composer="", source="cpdl",
            page_url=page_url, file_type="page",
            can_auto_download=False, summary=snippet[:200]))
    return results


# ---------------------------------------------------------------------------
# Combined search
# ---------------------------------------------------------------------------
SOURCE_FUNCTIONS = {
    "imslp": search_imslp,
    "musescore": search_musescore,
    "cpdl": search_cpdl,
}


def search_all_with_status(title: str, composer: str = "",
                           sources: Optional[List[str]] = None,
                           limit_per_source: int = 10
                           ) -> List[SourceOutcome]:
    """Run all selected sources, capturing per-source success/error."""
    if sources is None:
        sources = ["imslp", "musescore", "cpdl"]
    out = []
    for src in sources:
        fn = SOURCE_FUNCTIONS.get(src)
        if fn is None:
            out.append(SourceOutcome(src, [], "source inconnue"))
            continue
        try:
            results = fn(title, composer, limit_per_source)
            out.append(SourceOutcome(src, results, None))
        except Exception as e:
            out.append(SourceOutcome(src, [], _format_error(e)))
    return out


def search_all(title: str, composer: str = "",
               sources: Optional[List[str]] = None,
               limit_per_source: int = 10) -> List[SearchResult]:
    """Backward-compat: returns only the (flat) successful results."""
    flat = []
    for o in search_all_with_status(title, composer, sources, limit_per_source):
        flat.extend(o.results)
    return flat


# ---------------------------------------------------------------------------
# Diagnostic
# ---------------------------------------------------------------------------
def diagnose() -> str:
    """Run a quick connectivity check against each source."""
    lines = []
    if SSL_WARNING:
        lines.append("⚠ SSL : " + SSL_WARNING)
    else:
        lines.append("SSL : OK (contexte par défaut chargé)")
    targets = [
        ("IMSLP", IMSLP_API + "?action=query&format=json&meta=siteinfo", None),
        ("MuseScore", "https://musescore.com/", MUSESCORE_HEADERS),
        ("CPDL", CPDL_API + "?action=query&format=json&meta=siteinfo", None),
    ]
    for label, url, hdr in targets:
        try:
            body, status = _http_get(url, headers=hdr, timeout=10)
            lines.append(f"{label}: HTTP {status}, {len(body)} octets reçus")
        except Exception as e:
            lines.append(f"{label}: ÉCHEC — {_format_error(e)}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _cli():
    import argparse
    p = argparse.ArgumentParser(
        description="Recherche en ligne de partitions sur IMSLP, "
                    "MuseScore.com et CPDL.")
    p.add_argument("title", nargs="?", default="",
                   help="titre de la partition")
    p.add_argument("composer", nargs="?", default="",
                   help="nom du compositeur (optionnel)")
    p.add_argument("--source", "-s", action="append",
                   choices=list(SOURCE_FUNCTIONS),
                   help="restreindre aux sources données")
    p.add_argument("--limit", "-n", type=int, default=10,
                   help="nombre de résultats par source (défaut 10)")
    p.add_argument("--json", action="store_true",
                   help="sortie JSON au lieu de la liste lisible")
    p.add_argument("--diagnose", action="store_true",
                   help="vérifier la connectivité à chaque source")
    p.add_argument("--imslp-files", metavar="URL",
                   help="lister les fichiers d'une page IMSLP")
    p.add_argument("--download", metavar="URL",
                   help="télécharger un fichier IMSLP (URL ReverseLookup)")
    args = p.parse_args()

    if args.diagnose:
        print(diagnose())
        return

    if args.imslp_files:
        try:
            files = imslp_list_files(args.imslp_files)
            for label, ftype, url in files:
                print(f"  [{ftype}] {label}\n        {url}")
        except Exception as e:
            print("Erreur :", _format_error(e), file=sys.stderr)
            sys.exit(1)
        return

    if args.download:
        target = (os.path.basename(urllib.parse.urlparse(args.download).path)
                  or "download.bin")
        if not target.endswith(".pdf"):
            target += ".pdf"
        ok = download_imslp(args.download, target)
        print(("Téléchargé : " if ok else "Échec : ") + target)
        return

    if not args.title and not args.composer:
        p.error("titre et/ou compositeur requis (ou utilisez --diagnose)")

    outcomes = search_all_with_status(
        args.title, args.composer,
        sources=args.source, limit_per_source=args.limit)
    if args.json:
        out = []
        for o in outcomes:
            out.append({"source": o.source,
                        "error": o.error,
                        "results": [asdict(r) for r in o.results]})
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return
    n_total = sum(len(o.results) for o in outcomes)
    print(f"=== {n_total} résultat(s) au total ===\n")
    for o in outcomes:
        if o.error:
            print(f"⚠ {o.source.upper()} : {o.error}\n")
            continue
        print(f"--- {o.source.upper()} : {len(o.results)} résultat(s) ---")
        for i, r in enumerate(o.results, 1):
            print(f"{i:2d}. {r.short()}")
            if r.summary:
                print(f"      {r.summary}")
        print()


if __name__ == "__main__":
    _cli()

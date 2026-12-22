"""Reference checker: extracts references from a PDF, validates them against
academic databases, and audits the cited author lists.
"""
from __future__ import annotations

import json
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from hallucinator import PdfExtractor, Validator, ValidatorConfig
from rapidfuzz import fuzz, utils

DB_DIR = Path(__file__).parent / "databases"


def db_path(name: str) -> Path | None:
    p = DB_DIR / name
    return p if p.exists() else None


_PARTICLES = {"van", "von", "der", "den", "de", "del", "della", "di", "da", "dos",
              "das", "du", "la", "le", "al", "el", "ben", "bin", "ibn", "ter", "ten"}
_SUFFIXES = {"jr", "sr", "ii", "iii", "iv"}
_ORGS = {"openai", "meta", "google", "deepmind", "anthropic", "microsoft", "alibaba",
         "baidu", "tencent", "nvidia", "apple", "darpa", "ftc", "nasa", "nist", "ieee",
         "acm", "who", "oecd", "unesco"}

# Letters NFKD does not decompose to ASCII.
_TRANSLIT = str.maketrans({"ø": "o", "Ø": "O", "ł": "l", "Ł": "L", "đ": "d", "Đ": "D",
                           "ð": "d", "þ": "th", "ß": "ss", "æ": "ae", "Æ": "Ae",
                           "œ": "oe", "Œ": "Oe", "ı": "i"})


def _ascii(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.translate(_TRANSLIT))
    return "".join(c for c in s if not unicodedata.combining(c))


def _tokens(name: str) -> list[str]:
    s = re.sub(r"\(.*?\)", " ", _ascii(name))
    s = re.sub(r"['’`]", "", s)             # O'Brien -> OBrien
    s = re.sub(r"[^A-Za-z]+", " ", s)       # hyphens, dots, digits -> space
    return [t for t in s.lower().split() if t not in _SUFFIXES]


def _firsts(tokens: list[str]) -> list[str]:
    # Drop particles between first name and surname ("Jan van der Berg").
    return [t for i, t in enumerate(tokens) if i == 0 or t not in _PARTICLES]


def _parses(name: str) -> list[tuple[list[str], str]]:
    """Candidate (first_names, surname) readings of a name: "First Last",
    "F. Last", "Last, First", and Vancouver "Last FM"."""
    if "," in name:
        last, first = name.split(",", 1)
        lt = _tokens(last)
        if lt:
            return [(_firsts(_tokens(first)), lt[-1])]
    toks = _tokens(name)
    if not toks:
        return []
    out = [(_firsts(toks[:-1]), toks[-1])]
    raw = _ascii(name).replace(".", " ").split()
    if len(toks) >= 2 and len(raw) >= 2 and re.fullmatch(r"[A-Z]{1,3}", raw[-1]):
        out.append((list(raw[-1].lower()), toks[-2]))
    return out


def _firsts_compatible(a: list[str], b: list[str]) -> bool:
    if not a or not b:
        return True
    full_a = [t for t in a if len(t) > 1]
    full_b = [t for t in b if len(t) > 1]
    if full_a and full_b:  # "Ming-Wei" == "Mingwei"; "Gyudong" != "Gihyuk"
        return bool(set(full_a) & set(full_b)) or "".join(full_a) == "".join(full_b)
    return a[0][0] == b[0][0]  # initial of the first given name


def _name_match(cited: str, found: list[str]) -> bool:
    """Same surname and compatible first names/initials, or the same
    tokens in another order ("Wang Xiaogang" / "Xiaogang Wang")."""
    cited_parses = _parses(cited)
    if not cited_parses:  # e.g. non-Latin script: only an exact match counts
        return cited.strip() in {n.strip() for n in found}
    cited_set = set(_tokens(cited))
    for name in found:
        if len(cited_set) >= 2 and cited_set == set(_tokens(name)):
            return True
        for cf, cl in cited_parses:
            for ff, fl in _parses(name):
                if cl == fl and _firsts_compatible(cf, ff):
                    return True
    return False


def _is_org(name: str) -> bool:
    n = _ascii(name).strip().lower()
    return n in _ORGS or n.replace("-", "") in _ORGS or n.endswith(" team")


_ARTIFACT_PATTERNS = [re.compile(p, re.I) for p in (
    r"^accessed[\s:]+", r"^generative ai usage", r"^retrieved[\s:]+",
    r"^see also", r"^\[?https?://")]
_URL_SOURCES = {"URL Check", "Wayback Machine"}


def _author_issues(cited: list[str], found: list[str]) -> list[dict]:
    cited = [a for a in cited if a and a.strip() and not _is_org(a)]
    found = [a for a in found if a and a.strip()]
    if not cited or all(_is_org(a) for a in found):  # e.g. "OpenAI" as sole author
        return []
    missing = [a for a in cited if not _name_match(a, found)]
    if not missing:
        return []
    return [{"code": "AUTHOR_NOT_IN_DB",
             "detail": "not on the paper's author list: " + ", ".join(missing)}]


def _record_issues(r, title: str) -> list[dict]:
    issues = []
    for info, label in ((r.doi_info, "DOI"), (r.arxiv_info, "arXiv")):
        other = getattr(info, "title", None) if info else None
        if other and title and fuzz.token_set_ratio(title.lower(), other.lower()) < 70:
            issues.append({"code": f"{label.upper()}_TITLE_MISMATCH",
                           "detail": f"cited {label} points to “{other}”"})
    ri = r.retraction_info
    if ri and ri.is_retracted:
        issues.append({"code": "RETRACTED",
                       "detail": "paper has been retracted"
                                 + (f" ({ri.retraction_doi})" if ri.retraction_doi else "")})
    return issues


def _looks_like_paper(v: Verdict) -> bool:
    return any(a and not _is_org(a) for a in v.cited_authors)

def _same_title(a: str, b: str) -> bool:
    return fuzz.token_sort_ratio(a, b, processor=utils.default_process) >= 90

def _http_json(url: str, headers: dict | None = None) -> dict | None:
    req = urllib.request.Request(url, headers={"User-Agent": "refcheck", **(headers or {})})
    for attempt in range(2):  # one retry on 429 (Semantic Scholar allows ~1 req/s)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt:
                return None
            time.sleep(1.5)
        except Exception:
            return None
    return None

def _openalex_authors(title: str, key: str) -> list[str]:
    params = {"search": title, "per-page": 3, **({"api_key": key} if key else {})}
    data = _http_json("https://api.openalex.org/works?" + urllib.parse.urlencode(params))
    for w in (data or {}).get("results", []):
        if _same_title(w.get("title") or "", title):
            return [a["author"]["display_name"] for a in w.get("authorships") or []
                    if (a.get("author") or {}).get("display_name")]
    return []

def _s2_authors(title: str, key: str) -> list[str]:
    params = {"query": title, "limit": 3, "fields": "title,authors"}
    data = _http_json("https://api.semanticscholar.org/graph/v1/paper/search?"
                      + urllib.parse.urlencode(params), {"x-api-key": key})
    for p in (data or {}).get("data", []):
        if _same_title(p.get("title") or "", title):
            return [a["name"] for a in p.get("authors") or [] if a.get("name")]
    return []


def _cross_check(title: str, *, openalex_key: str, s2_key: str) -> dict[str, list[str]]:
    if len(title) < 12:
        return {}
    out = {"OpenAlex": _openalex_authors(title, openalex_key)}
    if s2_key:
        out["Semantic Scholar"] = _s2_authors(title, s2_key)
    return {k: v for k, v in out.items() if v}


def _merge_authors(found: list[str], extra: list[str]) -> list[str]:
    out = list(found)
    for name in extra:
        if not _name_match(name, out):
            out.append(name)
    return out


@dataclass
class Verdict:
    title: str
    cited_authors: list[str]
    found_authors: list[str]
    source: str
    paper_url: str
    status: str = "not_found"
    issues: list[dict] = field(default_factory=list)
    failed_dbs: list[str] = field(default_factory=list)  # lookups that errored


def _verdict(ref, r, *, openalex_key: str, s2_key: str, progress) -> Verdict:
    v = Verdict(title=(r.title or "").strip(),
                cited_authors=list(r.ref_authors or []),
                found_authors=list(r.found_authors or []),
                source=r.source or "", paper_url=r.paper_url or "",
                failed_dbs=list(r.failed_dbs or []))

    if any(p.search(v.title) for p in _ARTIFACT_PATTERNS):
        v.status = "parser_artifact"
    elif r.status in ("verified", "mismatch"):  # authors are re-audited here
        if v.source in _URL_SOURCES:
            v.status = "url_ref"
            return v
        authors = _author_issues(v.cited_authors, v.found_authors)
        cleared = False  # cross-check proved the cited authors are real
        if authors:
            extra = _cross_check(v.title, openalex_key=openalex_key, s2_key=s2_key)
            if extra:
                _emit(progress, {"kind": "cross_check", "title": v.title, "sources": list(extra)})
                for names in extra.values():
                    v.found_authors = _merge_authors(v.found_authors, names)
                authors = _author_issues(v.cited_authors, v.found_authors)
                cleared = not authors
        v.issues = authors + _record_issues(r, v.title)
        if r.status == "mismatch" and not authors and not cleared:
            kind = r.mismatch_kind or "record"
            v.issues.append({"code": f"{kind.upper()}_MISMATCH",
                             "detail": f"cited {kind} differs from the {v.source} record"})
        v.status = "has_issues" if v.issues else "verified"
    elif ref.urls and not _looks_like_paper(v):
        v.status = "url_ref"
        v.paper_url = v.paper_url or ref.urls[0]
    return v


ALL_DBS = ["CrossRef", "arXiv", "DBLP", "Semantic Scholar", "ACL Anthology",
           "Europe PMC", "PubMed", "DOI", "OpenAlex", "Open Library",
           "GovInfo", "IACR ePrint", "Standards"]

def _cfg(disabled: list[str], *, s2_key: str, openalex_key: str,
         crossref_mailto: str) -> ValidatorConfig:
    cfg = ValidatorConfig()
    cfg.num_workers = 4
    cfg.db_timeout_secs = 30
    cfg.db_timeout_short_secs = 15
    cfg.max_rate_limit_retries = 8
    cfg.url_match = True
    cfg.s2_api_key = s2_key or None
    cfg.openalex_key = openalex_key or None
    cfg.crossref_mailto = crossref_mailto or None
    if p := db_path("dblp.db"):
        cfg.dblp_offline_path = str(p)
    if p := db_path("acl.db"):
        cfg.acl_offline_path = str(p)
    cfg.disabled_dbs = disabled
    return cfg


def check_pdf(pdf_path: str | Path, *, s2_key: str = "", openalex_key: str = "",
              crossref_mailto: str = "",
              progress: Callable[[dict], None] | None = None) -> dict:
    refs = list(PdfExtractor().extract(str(pdf_path)).references)
    _emit(progress, {"kind": "extracted", "n_refs": len(refs)})
    keys = dict(s2_key=s2_key, openalex_key=openalex_key, crossref_mailto=crossref_mailto)

    # Pass 1: every database except Semantic Scholar (strict rate limits).
    results = list(Validator(_cfg(["Semantic Scholar"], **keys))
                   .check(refs, progress=_rust_cb(progress, 1)))

    # Pass 2: Semantic Scholar only, on the refs nothing else found.
    missing = [i for i, r in enumerate(results) if r.status == "not_found"]
    if s2_key and missing:
        cfg = _cfg([d for d in ALL_DBS if d != "Semantic Scholar"], **keys)
        retry = Validator(cfg).check([refs[i] for i in missing], progress=_rust_cb(progress, 2))
        for i, r in zip(missing, retry):
            if r.status != "not_found":
                results[i] = r

    by_status: dict[str, list[Verdict]] = {}
    for ref, r in zip(refs, results):
        v = _verdict(ref, r, openalex_key=openalex_key, s2_key=s2_key, progress=progress)
        by_status.setdefault(v.status, []).append(v)
    return {"total": len(refs), "by_status": by_status}


def _emit(progress, ev: dict):
    if progress:
        try:
            progress(ev)
        except Exception:
            pass


def _rust_cb(progress, pass_num: int):
    def cb(ev):
        if ev.event_type == "checking":
            _emit(progress, {"kind": "checking", "pass": pass_num, "index": ev.index,
                             "total": ev.total, "title": ev.title or ""})
        elif ev.event_type == "result":
            _emit(progress, {"kind": "result", "pass": pass_num, "index": ev.index,
                             "total": ev.total, "status": ev.result.status,
                             "source": ev.result.source or ""})
        elif ev.event_type == "rate_limit_wait":
            _emit(progress, {"kind": "rate_limit", "db_name": ev.db_name})
    return cb

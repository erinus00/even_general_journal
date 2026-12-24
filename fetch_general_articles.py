#!/usr/bin/env python3
"""Fetch recent INFECTION articles from general journals via PubMed.

Journals (Kim, 2026-12-24): Lancet, NEJM, JAMA, BMJ, JAMA Internal
Medicine, Annals of Internal Medicine, JKMS. Only infection-related
review/original articles are kept (see infection filter below).

Stdlib only. Designed for a daily alert check:
  - searches each journal for articles newly added to PubMed (edat) in the
    last N days,
  - deduplicates against a seen-state JSON (PMIDs already reported),
  - prints/writes the new articles as JSON for the caller to summarize.

Usage:
  python3 fetch_articles.py                 # last 3 days, only unseen, mark seen
  python3 fetch_articles.py --days 7 --all  # last 7 days, ignore seen-state
  python3 fetch_articles.py --no-mark       # do not update seen-state
  python3 fetch_articles.py --out out.json  # also write JSON to a file

Exit code 0 on success (even if zero new articles). Non-zero on network/API
failure so a scheduler can tell "no news" apart from "check failed".
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from pathlib import Path

# (display name, PubMed journal abbreviation used in the [ta] field)
JOURNALS = [
    ("The Lancet", "Lancet"),
    ("New England Journal of Medicine", "N Engl J Med"),
    ("JAMA", "JAMA"),
    ("BMJ", "BMJ"),
    ("JAMA Internal Medicine", "JAMA Intern Med"),
    ("Annals of Internal Medicine", "Ann Intern Med"),
    ("Journal of Korean Medical Science", "J Korean Med Sci"),
]

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
TOOL = "muse-general-journal-infection-alert"
# NCBI asks for a contact email; use the user's connected Gmail from MEMORY.md.
EMAIL = "erinus00@gmail.com"
REQUEST_DELAY = 0.4  # seconds between requests (NCBI limit: 3/sec without key)

GOAL_DIR = Path(__file__).resolve().parent
DEFAULT_STATE = GOAL_DIR / "hidden_files" / "seen_pmids_general.json"

# Kim's filter (2026-12-23): review articles and original articles only.
# Anything carrying an excluded PubMed publication type is dropped, even if
# it also carries "Journal Article" (case reports and letters usually do).
EXCLUDED_TYPES = {
    "Editorial", "Comment", "Letter", "Case Reports", "News",
    "Published Erratum", "Conference Proceedings", "Congresses",
    "Historical Article", "Biography", "Interview", "Personal Narrative",
    "Patient Education Handout", "Newspaper Article", "Retraction of Publication",
    "Retracted Publication", "Duplicate Publication", "Introductory Journal Article",
}
INCLUDED_TYPES = {
    "Journal Article", "Review", "Systematic Review", "Meta-Analysis",
    "Clinical Trial", "Randomized Controlled Trial", "Controlled Clinical Trial",
    "Observational Study", "Comparative Study", "Multicenter Study",
    "Evaluation Study", "Validation Study", "Clinical Study",
}


def is_review_or_original(pub_types: list[str]) -> bool:
    types = set(pub_types)
    if types & EXCLUDED_TYPES:
        return False
    return bool(types & INCLUDED_TYPES)


# --- Infection filter (Kim, 2026-12-24) ---------------------------------
# General journals publish mostly non-infection work, so keep only
# infection-related articles. An article passes if ANY of:
#   1. a MeSH descriptor matches an infection term below, or
#   2. the title contains an infection keyword, or
#   3. the first 500 chars of the abstract (background/objective)
#      contain keywords from >=2 different groups (avoids incidental
#      mentions, e.g. infection as an adverse event in a cancer trial,
#      while favouring recall over precision).
# Articles without an abstract are dropped: in these general journals
# they are news/commentary items, not review/original articles.
# Clearly non-infection topics (cancer, cardiovascular, diabetes alone)
# fail all three and are dropped.
MESH_TERMS = [
    "infection", "bacterial", "virus diseases", "viral", "fungal",
    "parasitic", "communicable diseases", "anti-infective",
    "anti-bacterial", "antiviral agents", "antifungal agents",
    "vaccines", "vaccination", "immunization", "sepsis", "pneumonia",
    "tuberculosis", "hiv", "covid-19", "influenza", "hepatitis",
    "malaria", "dengue", "meningitis", "measles", "pathogen",
    "antimicrobial", "drug resistance, microbial", "endocarditis",
    "cellulitis", "osteomyelitis", "abscess",
    "sexually transmitted",
]
KEYWORD_GROUPS = [
    ["infect", "sepsis", "septic"],
    ["virus", "viral", "covid", "sars-cov", "influenza", "hiv", "hepatitis"],
    ["bacteri", "mrsa", "clostridioides", "c. difficile", "tuberculosis", "pneumonia"],
    ["antibiotic", "antimicrobial", "antiviral", "antifungal", "anti-infective"],
    ["vaccine", "vaccination", "immunization", "immunisation"],
    ["fungal", "malaria", "dengue", "meningitis", "measles", "pathogens",
     "endocarditis", "cellulitis", "osteomyelitis", "abscess"],
]

def infection_match(a: dict) -> str:
    """Return match reason, or '' if not infection-related."""
    if not a["abstract"]:
        return ""
    for m in a.get("mesh", []):
        ml = m.lower()
        if any(t in ml for t in MESH_TERMS):
            return f"mesh:{m}"
    title = a["title"].lower()
    for group in KEYWORD_GROUPS:
        if any(k in title for k in group):
            return "title-keyword"
    abstract = a["abstract"][:500].lower()
    hits = sum(1 for group in KEYWORD_GROUPS if any(k in abstract for k in group))
    if hits >= 2:
        return f"abstract-keywords:{hits}"
    return ""

def http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": f"{TOOL}/0.1"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


def esearch(ta: str, start: date, end: date, retmax: int) -> list[str]:
    term = f'"{ta}"[ta] AND {start:%Y/%m/%d}:{end:%Y/%m/%d}[edat]'
    params = {
        "db": "pubmed",
        "term": term,
        "retmax": str(retmax),
        "retmode": "json",
        "sort": "pub_date",
        "tool": TOOL,
        "email": EMAIL,
    }
    data = json.loads(http_get(f"{EUTILS}/esearch.fcgi?{urllib.parse.urlencode(params)}"))
    return data.get("esearchresult", {}).get("idlist", [])


def text_of(elem) -> str:
    if elem is None:
        return ""
    return "".join(elem.itertext()).strip()


def parse_pubdate(article) -> str:
    """Best-effort publication date as YYYY-MM-DD (may be partial)."""
    # Electronic article date first (more precise for ahead-of-print).
    for ad in article.findall(".//ArticleDate"):
        y, m, d = (text_of(ad.find(t)) for t in ("Year", "Month", "Day"))
        if y:
            return f"{y}-{int(m or 1):02d}-{int(d or 1):02d}"
    pd = article.find(".//JournalIssue/PubDate")
    if pd is not None:
        y = text_of(pd.find("Year"))
        m = text_of(pd.find("Month"))
        d = text_of(pd.find("Day"))
        months = {name: i for i, name in enumerate(
            ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
             "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)}
        if y:
            mm = months.get(m[:3], None)
            if mm and d:
                return f"{y}-{mm:02d}-{int(d):02d}"
            if mm:
                return f"{y}-{mm:02d}"
            return y
        medline = text_of(pd.find("MedlineDate"))
        if medline:
            return medline
    return ""


def efetch(pmids: list[str]) -> list[dict]:
    if not pmids:
        return []
    params = {
        "db": "pubmed",
        "id": ",".join(pmids),
        "retmode": "xml",
        "tool": TOOL,
        "email": EMAIL,
    }
    root = ET.fromstring(http_get(f"{EUTILS}/efetch.fcgi?{urllib.parse.urlencode(params)}"))
    articles = []
    for pa in root.findall(".//PubmedArticle"):
        pmid = text_of(pa.find(".//PMID"))
        article = pa.find(".//Article")
        if article is None or not pmid:
            continue
        title = text_of(article.find("ArticleTitle"))
        abstract_parts = []
        for at in article.findall(".//AbstractText"):
            label = at.get("Label")
            body = text_of(at)
            if body:
                abstract_parts.append(f"{label}: {body}" if label else body)
        abstract = "\n".join(abstract_parts)
        doi = ""
        for el in article.findall(".//ELocationID"):
            if el.get("EIdType") == "doi":
                doi = text_of(el)
                break
        if not doi:
            for aid in pa.findall(".//ArticleId"):
                if aid.get("IdType") == "doi":
                    doi = text_of(aid)
                    break
        pub_types = [text_of(pt) for pt in article.findall(".//PublicationType")]
        authors = []
        for au in article.findall(".//AuthorList/Author"):
            last = text_of(au.find("LastName"))
            initials = text_of(au.find("Initials"))
            if last:
                authors.append(f"{last} {initials}".strip())
        articles.append({
            "pmid": pmid,
            "title": title,
            "journal": text_of(article.find(".//Journal/Title")),
            "journal_abbrev": text_of(article.find(".//Journal/ISOAbbreviation")),
            "pub_date": parse_pubdate(article),
            "doi": doi,
            "pubmed_url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
            "doi_url": f"https://doi.org/{doi}" if doi else "",
            "publication_types": pub_types,
            "authors": authors,
            "abstract": abstract,
            "has_abstract": bool(abstract),
            "mesh": [text_of(m.find("DescriptorName")) for m in pa.findall(".//MeshHeading")],
        })
    return articles


def load_state(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            print(f"warning: state file {path} is corrupt; starting fresh",
                  file=sys.stderr)
    return {"seen_pmids": [], "last_run": None}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=int, default=3,
                    help="look back this many days by PubMed entry date (default 3)")
    ap.add_argument("--per-journal", type=int, default=50,
                    help="max articles per journal (default 50)")
    ap.add_argument("--state", type=Path, default=DEFAULT_STATE,
                    help="seen-state JSON path")
    ap.add_argument("--all", action="store_true",
                    help="ignore seen-state and return everything in range")
    ap.add_argument("--no-mark", action="store_true",
                    help="do not add returned PMIDs to seen-state")
    ap.add_argument("--out", type=Path, default=None,
                    help="also write result JSON to this file")
    ap.add_argument("--include-all-types", action="store_true",
                    help="disable the review/original-article filter")
    args = ap.parse_args()

    end = date.today()
    start = end - timedelta(days=args.days - 1)

    state = load_state(args.state)
    seen = set(state.get("seen_pmids", []))

    all_pmids: list[str] = []
    per_journal_counts = {}
    for display, ta in JOURNALS:
        try:
            ids = esearch(ta, start, end, args.per_journal)
        except Exception as exc:  # network/API failure must not look like "no news"
            print(f"error: esearch failed for {display}: {exc}", file=sys.stderr)
            return 1
        per_journal_counts[display] = len(ids)
        all_pmids.extend(ids)
        time.sleep(REQUEST_DELAY)

    # Deduplicate while preserving order.
    unique_pmids = list(dict.fromkeys(all_pmids))
    new_pmids = unique_pmids if args.all else [p for p in unique_pmids if p not in seen]

    articles: list[dict] = []
    # efetch in batches of 100.
    for i in range(0, len(new_pmids), 100):
        batch = new_pmids[i:i + 100]
        try:
            articles.extend(efetch(batch))
        except Exception as exc:
            print(f"error: efetch failed: {exc}", file=sys.stderr)
            return 1
        time.sleep(REQUEST_DELAY)

    # Review/original articles only (Kim's filter), unless disabled.
    filtered_out = []
    if not args.include_all_types:
        kept = []
        for a in articles:
            if is_review_or_original(a["publication_types"]):
                kept.append(a)
            else:
                filtered_out.append({
                    "pmid": a["pmid"], "title": a["title"],
                    "journal_abbrev": a["journal_abbrev"],
                    "publication_types": a["publication_types"],
                })
        articles = kept

    # Infection filter: general journals -> infection articles only.
    kept, dropped = [], []
    for a in articles:
        reason = infection_match(a)
        if reason:
            a["infection_match"] = reason
            kept.append(a)
        else:
            dropped.append({"pmid": a["pmid"], "title": a["title"],
                            "journal_abbrev": a["journal_abbrev"]})
    articles = kept

    # Newest first by publication date, then PMID descending as a tiebreak.
    articles.sort(key=lambda a: (a["pub_date"], int(a["pmid"])), reverse=True)

    result = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "date_range_edat": [start.isoformat(), end.isoformat()],
        "journals": [display for display, _ in JOURNALS],
        "per_journal_counts_in_range": per_journal_counts,
        "total_in_range": len(unique_pmids),
        "type_filter": "all types" if args.include_all_types
                       else "review + original articles only",
        "filtered_out_count": len(filtered_out),
        "filtered_out": filtered_out,
        "non_infection_filtered_out_count": len(dropped),
        "non_infection_filtered_out": dropped,
        "new_count": len(articles),
        "articles": articles,
    }
    payload = json.dumps(result, ensure_ascii=False, indent=2)
    print(payload)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload, encoding="utf-8")

    if not args.no_mark and not args.all:
        seen.update(a["pmid"] for a in articles)
        state["seen_pmids"] = sorted(seen, key=int)
        state["last_run"] = result["generated_at"]
        save_state(args.state, state)
    return 0


if __name__ == "__main__":
    sys.exit(main())

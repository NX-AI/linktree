#!/usr/bin/env python3
"""Refresh stats.json with all-time download counts.

Reads the "hf" (Hugging Face repo id) and "pypi" (package name) fields from
links.json, plus likes for the "hf" repos, plus the GitHub repo behind every entry with a "github" icon (taken
from its url) for star counts. With --citations it also refreshes paper citation counts from
Semantic Scholar (monthly; see paper_citations). If a lookup fails, the previous value is kept so a flaky API
never blanks a number on the page.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def get_json(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": "nxai-linktree-stats", **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.load(res)


def hf_downloads(repo):
    return get_json(f"https://huggingface.co/api/models/{repo}?expand[]=downloadsAllTime")["downloadsAllTime"]


def hf_likes(repo):
    return get_json(f"https://huggingface.co/api/models/{repo}?expand[]=likes")["likes"]


def pypi_downloads(package):
    # All-time downloads from the public ClickHouse PyPI dataset (the data behind
    # clickpy.clickhouse.com), read with its public read-only "play" user. Same source as
    # https://nx-ai.github.io, so both pages show the same numbers.
    name = re.sub(r"[-_.]+", "-", package).lower()  # PEP 503 normalised name
    if not re.fullmatch(r"[a-z0-9-]+", name):
        raise ValueError(f"invalid package name {package!r}")
    query = f"SELECT sum(count) AS total FROM pypi.pypi_downloads_per_day WHERE project = '{name}' FORMAT JSON"
    req = urllib.request.Request(
        "https://sql-clickhouse.clickhouse.com/?user=play",
        data=query.encode(),
        headers={"User-Agent": "nxai-linktree-stats"},
    )
    with urllib.request.urlopen(req, timeout=60) as res:
        total = int(json.load(res)["data"][0]["total"])
    if not total:
        # An unknown package sums to 0; keep the previous value rather than showing 0.
        raise ValueError(f"no downloads found for {name}")
    return total


def github_stars(repo):
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return get_json(f"https://api.github.com/repos/{repo}", headers)["stargazers_count"]


S2_API = "https://api.semanticscholar.org/graph/v1"


def s2_call(path, body=None, attempts=30, wait=30):
    # Semantic Scholar's keyless API is shared and often answers 429. A monthly job can afford
    # to wait: retry for up to attempts * wait seconds before giving up on this call.
    headers = {"User-Agent": "nxai-linktree-stats", "Content-Type": "application/json"}
    if os.environ.get("S2_API_KEY"):
        headers["x-api-key"] = os.environ["S2_API_KEY"]
    for _ in range(attempts):
        req = urllib.request.Request(S2_API + path, data=body, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as res:
                return json.load(res)
        except urllib.error.HTTPError as err:
            if err.code != 429:
                raise
            time.sleep(wait)
    raise RuntimeError(f"Semantic Scholar still rate-limited after {attempts} attempts: {path}")


def s2_batch(ids):
    if not ids:
        return {}
    res = s2_call("/paper/batch?fields=citationCount,title", json.dumps({"ids": ids}).encode())
    return dict(zip(ids, res))


def s2_citing_papers(paper_id):
    # IDs of all papers citing this record; citers without an ID are counted separately.
    ids, unknown, offset = set(), 0, 0
    while True:
        page = s2_call(f"/paper/{urllib.parse.quote(paper_id, safe=':')}/citations?fields=paperId&limit=1000&offset={offset}")
        for c in page.get("data", []):
            pid = (c.get("citingPaper") or {}).get("paperId")
            if pid:
                ids.add(pid)
            else:
                unknown += 1
        if page.get("next") is None:
            return ids, unknown
        offset = page["next"]
        time.sleep(3)


def is_arxiv_paper(link):
    # Citations are looked up by arXiv ID; papers tagged otherwise (e.g. a workshop page) are skipped.
    return link.get("type") == "paper" and bool(re.fullmatch(r"\d{4}\.\d{4,5}", link.get("tag", "")))


def paper_citations(links, old):
    """Citation counts per arXiv ID, combined over every version of a paper.

    Semantic Scholar usually merges a paper's arXiv and conference versions into one record, so
    its citationCount already covers both. Versions it keeps apart are listed in the entry's
    "cites_also" field (e.g. "DOI:10.xxxx/...", "arXiv:2701.00001", "CorpusId:123"); for those we
    count distinct citing papers across all records, so a paper citing two versions counts once.
    A count never goes down: a lower or failed lookup keeps the previous value, so the page never
    understates a paper because of an incomplete answer.
    """
    papers = [l for l in links if is_arxiv_paper(l)]
    main_ids = ["arXiv:" + p["tag"] for p in papers]
    extra_ids = sorted({i for p in papers for i in p.get("cites_also", [])})
    records = {**s2_batch(main_ids), **s2_batch(extra_ids)}

    counts = {}
    for p in papers:
        key = p["tag"]
        ids = ["arXiv:" + key, *p.get("cites_also", [])]
        found = [records.get(i) for i in ids]
        for i, r in zip(ids, found):
            if r is None:
                print(f"warning: citations {key}: {i} not found on Semantic Scholar")
        best = max((r["citationCount"] or 0 for r in found if r), default=None)
        if best is not None and len(ids) > 1:
            try:
                union, unknown = set(), 0
                for i, r in zip(ids, found):
                    if r:
                        citing, nameless = s2_citing_papers(i)
                        union |= citing
                        unknown = max(unknown, nameless)
                        time.sleep(3)
                best = max(best, len(union) + unknown)
            except Exception as err:
                # Fall back to adding up the records rather than showing only one of them.
                print(f"warning: citations {key}: could not combine versions ({err}); adding counts instead")
                best = sum(r["citationCount"] or 0 for r in found if r)
        prev = old.get(key)
        if best is None:
            if prev is not None:
                counts[key] = prev
            continue
        counts[key] = max(best, prev or 0)
    return counts


def warn_split_records(links):
    # Best effort: look for other Semantic Scholar records with the same title, which usually
    # means a version that needs adding to "cites_also". Skipped quietly when rate-limited.
    def words(t):
        return set(re.sub(r"[^a-z0-9 ]", " ", t.lower()).split())

    for p in (l for l in links if is_arxiv_paper(l)):
        known = {"arXiv:" + p["tag"], *p.get("cites_also", [])}
        try:
            time.sleep(5)
            res = s2_call("/paper/search?limit=10&fields=title,citationCount,externalIds&query=" + urllib.parse.quote(p["title"][:200]), attempts=3, wait=20)
        except Exception:
            print(f"note: could not check {p['tag']} for split records (rate-limited)")
            continue
        for c in res.get("data", []):
            ext = c.get("externalIds") or {}
            ids = {f"arXiv:{ext['ArXiv']}" if "ArXiv" in ext else None, f"DOI:{ext['DOI']}" if "DOI" in ext else None, f"CorpusId:{ext.get('CorpusId')}"}
            if ids & known:
                continue
            title_words = words(p["title"])
            if len(words(c["title"]) & title_words) >= 0.8 * len(title_words):
                print(f"warning: possible split record for {p['tag']} ({p['title'][:60]}): "
                      f"'{c['title']}' with {c['citationCount']} citations, ids {ext}. "
                      f"If it is the same paper, add it to \"cites_also\" in links.json.")


def github_repo(link):
    m = re.match(r"https://github\.com/([^/]+/[^/#?]+)", link.get("url", ""))
    return m.group(1) if link.get("icon") == "github" and m else None


def main():
    links = json.loads((ROOT / "links.json").read_text())
    stats_path = ROOT / "stats.json"
    old = json.loads(stats_path.read_text()) if stats_path.exists() else {}
    for l in links:
        repo = github_repo(l)
        if repo:
            l["github"] = repo
    stats = {"hf": {}, "pypi": {}, "hf_likes": {}, "github": {}}

    for source, field, fetch in (("hf", "hf", hf_downloads), ("hf_likes", "hf", hf_likes), ("pypi", "pypi", pypi_downloads), ("github", "github", github_stars)):
        for key in sorted({l[field] for l in links if field in l}):
            try:
                stats[source][key] = fetch(key)
            except Exception as err:
                print(f"warning: {source} {key}: {err}")
                if key in old.get(source, {}):
                    stats[source][key] = old[source][key]

    # Citations refresh monthly (--citations); the weekly run carries the last values forward.
    stats["citations"] = dict(old.get("citations", {}))
    if "citations_updated" in old:
        stats["citations_updated"] = old["citations_updated"]
    if "--citations" in sys.argv:
        try:
            stats["citations"] = paper_citations(links, old.get("citations", {}))
            stats["citations_updated"] = date.today().isoformat()
        except Exception as err:
            print(f"warning: citations not refreshed, keeping previous values: {err}")
        if "--no-split-check" not in sys.argv:
            warn_split_records(links)

    stats["updated"] = date.today().isoformat()
    if {k: v for k, v in stats.items() if k != "updated"} == {k: v for k, v in old.items() if k != "updated"}:
        return
    stats_path.write_text(json.dumps(stats, indent=2) + "\n")


if __name__ == "__main__":
    main()

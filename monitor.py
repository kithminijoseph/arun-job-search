#!/usr/bin/env python3
"""Job alert monitor: checks company careers sites and reports new matching jobs.

Reads config.toml, remembers jobs it has already seen in seen.json, and for
every new matching job sends notifications (GitHub issue and/or ntfy push).
Standard library only, so it runs on GitHub Actions with no installs.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

USER_AGENT = "Mozilla/5.0 (job-alerts monitor; personal use)"
TIMEOUT = 30


@dataclass
class Job:
    company: str
    job_id: str
    title: str
    locations: list[str]
    url: str
    posted: str = ""
    tags: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.company}|{self.job_id}"


# --------------------------------------------------------------------------- HTTP

def http(method: str, url: str, body: dict | None = None, headers: dict | None = None):
    """Return parsed JSON (or text if not JSON). Retries once on network errors."""
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if body is not None:
        hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    last_err = None
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return raw
        except urllib.error.HTTPError as e:
            if e.code < 500:
                raise
            last_err = e
        except (urllib.error.URLError, TimeoutError) as e:
            last_err = e
        time.sleep(3)
    raise last_err  # type: ignore[misc]


# ------------------------------------------------------------------ Fetchers
# Each fetcher returns a list of Job. Location filtering happens afterwards,
# except Workday multi-location jobs, which need a detail lookup (see below).

def fetch_workday(c: dict, f: dict, wanted) -> list[Job]:
    host, tenant, site = c["host"], c["tenant"], c["site"]
    api = f"https://{host}/wday/cxs/{tenant}/{site}"
    url_base = c.get("job_url_base") or f"https://{host}/{site}"
    jobs: dict[str, Job] = {}
    for term in f["search_terms"]:
        for page in range(f["max_pages"]):
            data = http("POST", f"{api}/jobs",
                        {"appliedFacets": {}, "limit": 20, "offset": page * 20, "searchText": term})
            postings = data.get("jobPostings") or []
            for p in postings:
                path = p.get("externalPath", "")
                job_id = (p.get("bulletFields") or [path])[0]
                if job_id in jobs or not wanted(p.get("title", "")):
                    continue
                locs = [p.get("locationsText", "")]
                # "2 Locations" hides the real places: look them up on the detail page.
                if re.fullmatch(r"\d+ Locations?", locs[0] or ""):
                    try:
                        info = http("GET", f"{api}{path}").get("jobPostingInfo", {})
                        locs = [info.get("location", "")] + list(info.get("additionalLocations") or [])
                    except Exception as e:  # keep the job; location filter will decide
                        print(f"  ! {c['name']}: detail lookup failed for {job_id}: {e}", file=sys.stderr)
                jobs[job_id] = Job(c["name"], job_id, p.get("title", ""), locs,
                                   url_base + path, p.get("postedOn", ""))
            if len(postings) < 20:
                break
    return list(jobs.values())


_oracle_site_cache: dict[str, str] = {}


def oracle_site_number(c: dict) -> str:
    if c.get("site_number"):
        return c["site_number"]
    key = f"{c['host']}/{c['site']}"
    if key in _oracle_site_cache:
        return _oracle_site_cache[key]
    # 1) ask the REST API for the site by its URL code
    try:
        data = http("GET", f"https://{c['host']}/hcmRestApi/resources/latest/recruitingCESites"
                           f"?onlyData=true&finder=SiteByCode;SiteCode={urllib.parse.quote(c['site'])}")
        items = (data.get("items") or []) if isinstance(data, dict) else []
        if items and items[0].get("SiteNumber"):
            _oracle_site_cache[key] = items[0]["SiteNumber"]
            return _oracle_site_cache[key]
    except Exception:
        pass
    # 2) fall back to reading it out of the careers page HTML
    html = http("GET", f"https://{c['host']}/hcmUI/CandidateExperience/en/sites/{c['site']}",
                headers={"Accept": "text/html"})
    m = re.search(r"CX_\d+", html if isinstance(html, str) else json.dumps(html))
    if not m:
        raise RuntimeError("could not find the Oracle site number; set site_number in config.toml")
    _oracle_site_cache[key] = m.group(0)
    return m.group(0)


def fetch_oracle(c: dict, f: dict, wanted) -> list[Job]:
    host = c["host"]
    site_no = oracle_site_number(c)
    jobs: dict[str, Job] = {}
    for term in f["search_terms"]:
        for page in range(f["max_pages"]):
            # Oracle's default order is relevance, which puts real .NET roles first;
            # date order mixes in jobs that only mention the keyword in passing.
            finder = f"findReqs;siteNumber={site_no},limit=25,offset={page * 25},keyword=\"{term}\""
            if c.get("sort_by"):
                finder += f",sortBy={c['sort_by']}"
            url = (f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
                   f"?onlyData=true&expand=requisitionList.secondaryLocations"
                   f"&finder={urllib.parse.quote(finder, safe='=;,')}")
            data = http("GET", url)
            items = data.get("items") or []
            reqs = items[0].get("requisitionList", []) if items else []
            for r in reqs:
                job_id = str(r.get("Id"))
                if job_id in jobs or not wanted(r.get("Title", "")):
                    continue
                locs = [r.get("PrimaryLocation", "")] + [
                    s.get("Name", "") for s in (r.get("secondaryLocations") or [])]
                jobs[job_id] = Job(c["name"], job_id, r.get("Title", ""), locs,
                                   f"https://{host}/hcmUI/CandidateExperience/en/sites/{site_no}/job/{job_id}",
                                   r.get("PostedDate", ""))
            if len(reqs) < 25:
                break
    return list(jobs.values())


def fetch_greenhouse(c: dict, f: dict, wanted) -> list[Job]:
    data = http("GET", f"https://boards-api.greenhouse.io/v1/boards/{c['board']}/jobs")
    return [Job(c["name"], str(j["id"]), j["title"], [(j.get("location") or {}).get("name", "")],
                j.get("absolute_url", ""), (j.get("first_published") or j.get("updated_at") or "")[:10])
            for j in data.get("jobs", []) if wanted(j.get("title", ""))]


def fetch_lever(c: dict, f: dict, wanted) -> list[Job]:
    data = http("GET", f"https://api.lever.co/v0/postings/{c['board']}?mode=json")
    out = []
    for j in data:
        if not wanted(j.get("text", "")):
            continue
        cats = j.get("categories") or {}
        locs = list(cats.get("allLocations") or []) or [cats.get("location", "")]
        posted = datetime.fromtimestamp(j["createdAt"] / 1000, timezone.utc).date().isoformat() if j.get("createdAt") else ""
        out.append(Job(c["name"], j["id"], j["text"], locs, j.get("hostedUrl", ""), posted))
    return out


def fetch_ashby(c: dict, f: dict, wanted) -> list[Job]:
    data = http("GET", f"https://api.ashbyhq.com/posting-api/job-board/{c['board']}")
    out = []
    for j in data.get("jobs", []):
        if not wanted(j.get("title", "")):
            continue
        locs = [j.get("location", "")] + [s.get("location", "") for s in (j.get("secondaryLocations") or [])]
        if j.get("isRemote"):
            locs.append("Remote")
        out.append(Job(c["name"], j["id"], j["title"], locs, j.get("jobUrl", ""), (j.get("publishedAt") or "")[:10]))
    return out


def fetch_smartrecruiters(c: dict, f: dict, wanted) -> list[Job]:
    out, offset = [], 0
    while True:
        data = http("GET", f"https://api.smartrecruiters.com/v1/companies/{c['board']}/postings?limit=100&offset={offset}")
        content = data.get("content", [])
        for j in content:
            if not wanted(j.get("name", "")):
                continue
            loc = j.get("location") or {}
            locs = [", ".join(x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x)]
            if loc.get("remote"):
                locs.append("Remote")
            out.append(Job(c["name"], str(j["id"]), j["name"], locs,
                           f"https://jobs.smartrecruiters.com/{c['board']}/{j['id']}", (j.get("releasedDate") or "")[:10]))
        offset += 100
        if offset >= data.get("totalFound", 0) or not content:
            return out


FETCHERS = {
    "workday": fetch_workday, "oracle": fetch_oracle, "greenhouse": fetch_greenhouse,
    "lever": fetch_lever, "ashby": fetch_ashby, "smartrecruiters": fetch_smartrecruiters,
}


# ------------------------------------------------------------------ Filtering

def build_filters(f: dict):
    inc = [re.compile(p, re.I) for p in f["title_include"]]
    exc = [re.compile(p, re.I) for p in f.get("title_exclude", [])]
    locs = [l.lower() for l in f.get("locations", [])]

    def wanted(title: str) -> bool:
        return any(p.search(title) for p in inc) and not any(p.search(title) for p in exc)

    def in_location(job: Job) -> bool:
        if not locs:
            return True
        hay = " | ".join(job.locations).lower()
        return any(l in hay for l in locs)

    return wanted, in_location


def tag(job: Job) -> Job:
    if re.search(r"\.net|dotnet|c#|csharp", job.title, re.I):
        job.tags.append(".NET")
    return job


# ------------------------------------------------------------------ Notify

def format_markdown(jobs: list[Job], heading: str) -> str:
    lines = [heading, ""]
    by_company: dict[str, list[Job]] = {}
    for j in jobs:
        by_company.setdefault(j.company, []).append(j)
    for company, items in sorted(by_company.items()):
        lines.append(f"### {company}")
        for j in items:
            star = " **[.NET]**" if ".NET" in j.tags else ""
            posted = f" · {j.posted}" if j.posted else ""
            lines.append(f"- [{j.title}]({j.url}){star} — {'; '.join(l for l in j.locations if l)}{posted}")
        lines.append("")
    return "\n".join(lines)


def notify_github_issue(jobs: list[Job], baseline: bool) -> None:
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not (token and repo):
        return
    if baseline:
        title = f"Job alerts set up: {len(jobs)} matching jobs open right now"
        heading = ("First run: these matching jobs are already open. From now on, "
                   "you'll only get an issue when something new is posted.")
    else:
        names = ", ".join(f"{j.company}: {j.title}" for j in jobs[:3])
        more = f" +{len(jobs) - 3} more" if len(jobs) > 3 else ""
        title = f"{len(jobs)} new job{'s' if len(jobs) != 1 else ''} — {names}{more}"[:250]
        heading = f"New matching jobs found {datetime.now(timezone.utc):%d %b %Y, %H:%M} UTC."
    body = format_markdown(jobs, heading)[:65000]
    http("POST", f"https://api.github.com/repos/{repo}/issues",
         {"title": title, "body": body, "labels": ["job-alert"]},
         headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})


def notify_ntfy(jobs: list[Job]) -> None:
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    for j in jobs[:10]:  # one push per job, capped so a big batch doesn't spam the phone
        req = urllib.request.Request(
            f"{server}/{topic}", method="POST",
            data=f"{j.company} · {'; '.join(l for l in j.locations if l)}".encode(),
            headers={"Title": j.title.encode("ascii", "replace").decode(), "Click": j.url,
                     "Tags": "briefcase", "User-Agent": USER_AGENT})
        urllib.request.urlopen(req, timeout=TIMEOUT).read()
    if len(jobs) > 10:
        req = urllib.request.Request(f"{server}/{topic}", method="POST",
                                     data=f"...and {len(jobs) - 10} more new jobs. See the GitHub issue.".encode(),
                                     headers={"Title": "More new jobs", "User-Agent": USER_AGENT})
        urllib.request.urlopen(req, timeout=TIMEOUT).read()


# ------------------------------------------------------------------ Main

def run(config_path: Path, seen_path: Path, dry_run: bool = False) -> int:
    cfg = tomllib.loads(config_path.read_text())
    f = {"max_pages": 5, **cfg["filters"]}
    wanted, in_location = build_filters(f)

    seen: dict = json.loads(seen_path.read_text()) if seen_path.exists() else {}
    baseline = not seen
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    found: list[Job] = []
    failures = []
    for c in cfg.get("companies", []):
        fetch = FETCHERS.get(c.get("type", ""))
        if not fetch:
            print(f"! {c.get('name')}: unknown type {c.get('type')!r}", file=sys.stderr)
            continue
        try:
            jobs = [tag(j) for j in fetch(c, f, wanted) if in_location(j)]
            print(f"{c['name']}: {len(jobs)} matching")
            found.extend(jobs)
        except Exception as e:  # one broken site shouldn't stop the others
            failures.append(c["name"])
            print(f"! {c['name']}: {type(e).__name__}: {e}", file=sys.stderr)

    new = [j for j in found if j.key not in seen]
    new.sort(key=lambda j: (".NET" not in j.tags, j.company, j.title))
    print(f"{len(found)} matching jobs, {len(new)} new" + (" (first run)" if baseline else ""))

    if new and not dry_run:
        notify_github_issue(new, baseline)
        if not baseline:
            notify_ntfy(new)
    if dry_run and new:
        print(format_markdown(new, "Would notify:"))

    for j in found:
        seen.setdefault(j.key, {"title": j.title, "first_seen": now})
    if not dry_run:
        seen_path.write_text(json.dumps(seen, indent=1, sort_keys=True) + "\n")

    # Fail the run only if every site failed, so a single outage doesn't spam errors.
    return 1 if failures and len(failures) == len(cfg.get("companies", [])) else 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--seen", default="seen.json")
    ap.add_argument("--dry-run", action="store_true", help="print new jobs; don't notify or save")
    a = ap.parse_args()
    sys.exit(run(Path(a.config), Path(a.seen), a.dry_run))


if __name__ == "__main__":
    main()

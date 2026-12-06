#!/usr/bin/env python3
"""Job alert monitor: checks company careers sites and reports new matching jobs.

Reads config.toml, remembers jobs it has already seen in seen.json, and for every
new job that is recent, in the right place, and fits the candidate's skills and
level, sends notifications (GitHub issue and/or ntfy push).
Standard library only, so it runs on GitHub Actions with no installs.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable

USER_AGENT = "Mozilla/5.0 (job-alerts monitor; personal use)"
TIMEOUT = 30


@dataclass
class Job:
    company: str
    job_id: str
    title: str
    locations: list[str]
    url: str
    posted: str = ""                 # as shown by the site, e.g. "Posted 2 Days Ago" or "2026-12-04"
    age_days: int | None = None      # None = the site didn't say
    description: str = ""
    tags: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)   # Arun's skills the job asks for
    gaps: list[str] = field(default_factory=list)     # in-demand skills the job asks for that his CV lacks
    years_asked: int | None = None
    fit: str = ""
    why: str = ""
    sector: str = ""
    detail: Callable[[], dict] | None = field(default=None, repr=False)  # lazy description lookup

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
    for _ in range(2):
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


# ------------------------------------------------------------------ Dates

def today() -> date:
    return datetime.now(timezone.utc).date()


def age_from_iso(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return max(0, (today() - date.fromisoformat(value[:10])).days)
    except ValueError:
        return None


def age_from_workday(text: str | None) -> int | None:
    """Workday shows 'Posted Today', 'Posted Yesterday', 'Posted 3 Days Ago', 'Posted 30+ Days Ago'."""
    t = (text or "").lower()
    if "today" in t:
        return 0
    if "yesterday" in t:
        return 1
    m = re.search(r"(\d+)\+?\s*days?", t)
    return int(m.group(1)) if m else None


def strip_html(s: str) -> str:
    s = re.sub(r"<(br|/p|/li|/div|/h\d)[^>]*>", "\n", s or "", flags=re.I)
    return re.sub(r"[ \t]+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


# ------------------------------------------------------------------ Fetchers
# Each fetcher returns a list of Job matching the title filter. Location,
# recency and skill checks happen afterwards in run().

def workday_location_facets(facets: list, wanted_locs: list[str]) -> dict[str, list[str]]:
    """Find the site's own location filter values that match our locations (e.g. 'London')."""
    picked: dict[str, list[str]] = {}

    def walk(nodes, param):
        for n in nodes or []:
            p = n.get("facetParameter", param)
            if n.get("id") and n.get("descriptor") and "loc" in (param or "").lower():
                if any(l in n["descriptor"].lower() for l in wanted_locs):
                    picked.setdefault(param, []).append(n["id"])
            walk(n.get("values"), p)

    walk(facets, None)
    return picked


def fetch_workday(c: dict, f: dict, wanted) -> list[Job]:
    host, tenant, site = c["host"], c["tenant"], c["site"]
    api = f"https://{host}/wday/cxs/{tenant}/{site}"
    url_base = c.get("job_url_base") or f"https://{host}/{site}"
    # Use the site's own location filter when it has one, so pages aren't wasted on other countries.
    applied: dict = {}
    try:
        probe = http("POST", f"{api}/jobs", {"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""})
        applied = workday_location_facets(probe.get("facets") or [], [l.lower() for l in f.get("locations", [])])
    except Exception as e:
        print(f"  ! {c['name']}: couldn't read location filters ({e}); searching all locations", file=sys.stderr)
    jobs: dict[str, Job] = {}
    for term in f["search_terms"]:
        for page in range(f["max_pages"]):
            data = http("POST", f"{api}/jobs",
                        {"appliedFacets": applied, "limit": 20, "offset": page * 20, "searchText": term})
            postings = data.get("jobPostings") or []
            for p in postings:
                path = p.get("externalPath", "")
                job_id = (p.get("bulletFields") or [path])[0]
                if job_id in jobs or not wanted(p.get("title", "")):
                    continue
                job = Job(c["name"], job_id, p.get("title", ""), [p.get("locationsText", "")],
                          url_base + path, p.get("postedOn", ""), age_from_workday(p.get("postedOn")))

                def detail(path=path):
                    info = http("GET", f"{api}{path}").get("jobPostingInfo", {})
                    return {"description": strip_html(info.get("jobDescription", "")),
                            "locations": [info.get("location", "")] + list(info.get("additionalLocations") or []),
                            "posted_iso": info.get("startDate")}
                job.detail = detail
                # "2 Locations" hides the real places: look them up now so the location filter works.
                if re.fullmatch(r"\d+ Locations?", job.locations[0] or ""):
                    try:
                        d = detail()
                        job.locations, job.description = d["locations"], d["description"]
                        job.detail = None
                    except Exception as e:
                        print(f"  ! {c['name']}: detail lookup failed for {job_id}: {e}", file=sys.stderr)
                jobs[job_id] = job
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
    try:  # 1) ask the REST API for the site by its URL code
        data = http("GET", f"https://{c['host']}/hcmRestApi/resources/latest/recruitingCESites"
                           f"?onlyData=true&finder=SiteByCode;SiteCode={urllib.parse.quote(c['site'])}")
        items = (data.get("items") or []) if isinstance(data, dict) else []
        if items and items[0].get("SiteNumber"):
            _oracle_site_cache[key] = items[0]["SiteNumber"]
            return _oracle_site_cache[key]
    except Exception:
        pass
    # 2) fall back to reading it out of the careers page HTML
    page = http("GET", f"https://{c['host']}/hcmUI/CandidateExperience/en/sites/{c['site']}",
                headers={"Accept": "text/html"})
    m = re.search(r"CX_\d+", page if isinstance(page, str) else json.dumps(page))
    if not m:
        raise RuntimeError("could not find the Oracle site number; set site_number in config.toml")
    _oracle_site_cache[key] = m.group(0)
    return m.group(0)


def fetch_oracle(c: dict, f: dict, wanted) -> list[Job]:
    host = c["host"]
    site_no = oracle_site_number(c)
    base = f"https://{host}/hcmRestApi/resources/latest"
    max_age = f.get("max_age_days")
    # With a recency limit: newest first, and stop paging once jobs are too old.
    # Without one: relevance order (Oracle's default), which puts real .NET roles first.
    sort_by = c.get("sort_by") or ("POSTING_DATES_DESC" if max_age is not None else None)
    pages = c.get("max_pages", 20 if sort_by == "POSTING_DATES_DESC" else f["max_pages"])
    jobs: dict[str, Job] = {}
    for term in f["search_terms"]:
        for page in range(pages):
            finder = f"findReqs;siteNumber={site_no},limit=25,offset={page * 25},keyword=\"{term}\""
            if sort_by:
                finder += f",sortBy={sort_by}"
            data = http("GET", f"{base}/recruitingCEJobRequisitions?onlyData=true"
                               f"&expand=requisitionList.secondaryLocations"
                               f"&finder={urllib.parse.quote(finder, safe='=;,')}")
            items = data.get("items") or []
            reqs = items[0].get("requisitionList", []) if items else []
            for r in reqs:
                job_id = str(r.get("Id"))
                if job_id in jobs or not wanted(r.get("Title", "")):
                    continue
                locs = [r.get("PrimaryLocation", "")] + [s.get("Name", "") for s in (r.get("secondaryLocations") or [])]

                def detail(job_id=job_id):
                    q = urllib.parse.quote(f'ById;Id="{job_id}",siteNumber={site_no}', safe='=;,')
                    d = http("GET", f"{base}/recruitingCEJobRequisitionDetails?onlyData=true&expand=all&finder={q}")
                    it = (d.get("items") or [{}])[0]
                    parts = [it.get(k, "") or "" for k in
                             ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr")]
                    return {"description": strip_html(" \n".join(parts))}
                jobs[job_id] = Job(c["name"], job_id, r.get("Title", ""), locs,
                                   f"https://{host}/hcmUI/CandidateExperience/en/sites/{site_no}/job/{job_id}",
                                   r.get("PostedDate", ""), age_from_iso(r.get("PostedDate")), detail=detail)
            if len(reqs) < 25:
                break
            oldest = age_from_iso(reqs[-1].get("PostedDate"))
            if sort_by == "POSTING_DATES_DESC" and max_age is not None and oldest is not None and oldest > max_age:
                break
    return list(jobs.values())


def fetch_greenhouse(c: dict, f: dict, wanted) -> list[Job]:
    data = http("GET", f"https://boards-api.greenhouse.io/v1/boards/{c['board']}/jobs?content=true")
    out = []
    for j in data.get("jobs", []):
        if not wanted(j.get("title", "")):
            continue
        posted = j.get("first_published") or j.get("updated_at") or ""
        out.append(Job(c["name"], str(j["id"]), j["title"], [(j.get("location") or {}).get("name", "")],
                       j.get("absolute_url", ""), posted[:10], age_from_iso(posted),
                       strip_html(html.unescape(j.get("content", "")))))
    return out


def fetch_lever(c: dict, f: dict, wanted) -> list[Job]:
    data = http("GET", f"https://api.lever.co/v0/postings/{c['board']}?mode=json")
    out = []
    for j in data:
        if not wanted(j.get("text", "")):
            continue
        cats = j.get("categories") or {}
        locs = list(cats.get("allLocations") or []) or [cats.get("location", "")]
        posted = datetime.fromtimestamp(j["createdAt"] / 1000, timezone.utc).date().isoformat() if j.get("createdAt") else ""
        desc = " \n".join([j.get("descriptionPlain", "")] +
                          [f"{l.get('text', '')}: {strip_html(l.get('content', ''))}" for l in j.get("lists") or []])
        out.append(Job(c["name"], j["id"], j["text"], locs, j.get("hostedUrl", ""), posted, age_from_iso(posted), desc))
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
        posted = j.get("publishedAt") or ""
        out.append(Job(c["name"], j["id"], j["title"], locs, j.get("jobUrl", ""), posted[:10],
                       age_from_iso(posted), j.get("descriptionPlain", "")))
    return out


def fetch_smartrecruiters(c: dict, f: dict, wanted) -> list[Job]:
    out, offset = [], 0
    api = f"https://api.smartrecruiters.com/v1/companies/{c['board']}/postings"
    while True:
        data = http("GET", f"{api}?limit=100&offset={offset}")
        content = data.get("content", [])
        for j in content:
            if not wanted(j.get("name", "")):
                continue
            loc = j.get("location") or {}
            locs = [", ".join(x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x)]
            if loc.get("remote"):
                locs.append("Remote")

            def detail(jid=j["id"]):
                sections = (http("GET", f"{api}/{jid}").get("jobAd") or {}).get("sections") or {}
                return {"description": strip_html(" \n".join((v or {}).get("text", "") for v in sections.values()))}
            posted = j.get("releasedDate") or ""
            out.append(Job(c["name"], str(j["id"]), j["name"], locs,
                           f"https://jobs.smartrecruiters.com/{c['board']}/{j['id']}", posted[:10],
                           age_from_iso(posted), detail=detail))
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


YEARS_RE = re.compile(
    r"(\d{1,2})\s*\+?\s*(?:(?:-|–|to)\s*\d{1,2}\s*\+?\s*)?(?:years?|yrs?)\b[^.\n]{0,60}?\bexperience"
    r"|experience[^.\n]{0,30}?\b(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b", re.I)

FIT_ORDER = {"Strong": 0, "Possible": 1, "Stretch": 2, "Weak": 3}


def years_asked(text: str) -> int | None:
    """Smallest 'N+ years ... experience' figure in the description (the minimum bar)."""
    found = [int(a or b) for a, b in YEARS_RE.findall(text or "")]
    found = [n for n in found if 0 < n <= 20]
    return min(found) if found else None


def norm_title(title: str) -> str:
    """Title reduced for repost matching: 'Software Engineer - London (R_123-1)' -> 'software engineer london'."""
    t = re.sub(r"\(?\b[a-z]{0,3}[_-]?\d{4,}(-\d+)?\)?", " ", title.lower())   # requisition numbers
    return " ".join(re.sub(r"[^a-z0-9#+.]+", " ", t).split())


def evaluate(job: Job, profile: dict) -> str | None:
    """Work out fit, why, skills and gaps for a job. Return a reason to skip it, or None."""
    if re.search(r"\.net|dotnet|c#|csharp", job.title, re.I):
        job.tags.append(".NET")
    text = f"{job.title}\n{job.description}"
    job.skills = [k for k, p in profile.get("skills", {}).items() if re.search(p, text, re.I)]
    job.gaps = [k for k, p in profile.get("gaps", {}).items() if re.search(p, job.description, re.I)]
    job.years_asked = years_asked(job.description)

    max_years = profile.get("max_years_asked")
    if max_years is not None and job.years_asked is not None and job.years_asked > max_years:
        return f"asks {job.years_asked}+ years"

    exp = profile.get("years_experience")
    core = [s for s in profile.get("core_skills", []) if s in job.skills]
    stretch_title = any(re.search(p, job.title, re.I) for p in profile.get("stretch_titles", []))
    stretch_years = exp is not None and job.years_asked is not None and job.years_asked > exp
    stretch = stretch_title or stretch_years
    n = len(job.skills)

    if not job.description:          # nothing but the title to go on
        job.fit = "Possible" if core and not stretch else "Stretch"
    elif core and n >= 4 and not stretch:
        job.fit = "Strong"
    elif (core and (stretch or n < 4)) or (n >= 4 and not stretch):
        job.fit = "Possible"
    elif n >= 2:
        job.fit = "Stretch"
    else:
        job.fit = "Weak"

    why = []
    if core:
        why.append(f"Asks for {' and '.join(core)}")
    elif job.description:
        why.append("No C#/.NET in the ad")
    if job.description:
        why.append(f"matches {n} of his skills")
    else:
        why.append("description not available, judged on the title")
    if stretch_title:
        why.append("senior-level title, a step up at %s years" % exp if exp else "senior-level title")
    if job.years_asked is not None:
        why.append(f"asks {job.years_asked}+ years" + (" (more than he has)" if stretch_years else ""))
    job.why = "; ".join(why) + "."
    return None


def repost_signature(company: str, title: str) -> str:
    return f"{company}|{norm_title(title)}"


# ------------------------------------------------------------------ Notify

def describe_age(job: Job) -> str:
    if job.age_days is None:
        return job.posted
    return {0: "posted today", 1: "posted yesterday"}.get(job.age_days, f"posted {job.age_days} days ago")


def where(job: Job) -> str:
    return "; ".join(l for l in job.locations if l)


def format_markdown(jobs: list[Job], heading: str) -> str:
    lines = [heading, ""]
    for fit in FIT_ORDER:
        group = [j for j in jobs if j.fit == fit]
        if not group:
            continue
        lines.append(f"### {fit} fit")
        for j in group:
            meta = " · ".join(m for m in (j.company, where(j), describe_age(j)) if m)
            lines.append(f"- [{j.title}]({j.url}) — {meta}")
            lines.append(f"  - {j.why}")
            if j.skills:
                lines.append(f"  - Already on CV: {', '.join(j.skills)}")
            if j.gaps:
                lines.append(f"  - Could add (if true): {', '.join(j.gaps)}")
        lines.append("")
    return "\n".join(lines)


def notify_github_issue(jobs: list[Job], baseline: bool, max_age: int | None) -> None:
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not (token and repo):
        return
    window = f" in the last {max_age} days" if max_age is not None else ""
    if baseline:
        title = f"Job alerts set up: {len(jobs)} matching jobs posted{window}"
        heading = (f"First run: these matching jobs were posted{window}. From now on, "
                   "you'll only get an issue when something new is posted.")
    else:
        names = ", ".join(f"{j.company}: {j.title}" for j in jobs[:3])
        more = f" +{len(jobs) - 3} more" if len(jobs) > 3 else ""
        title = f"{len(jobs)} new job{'s' if len(jobs) != 1 else ''} — {names}{more}"[:250]
        heading = f"New matching jobs found {datetime.now(timezone.utc):%d %b %Y, %H:%M} UTC."
    http("POST", f"https://api.github.com/repos/{repo}/issues",
         {"title": title, "body": format_markdown(jobs, heading)[:65000], "labels": ["job-alert"]},
         headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})


def tracker_payload(job: Job, key: str) -> dict:
    return {
        "key": key, "company": job.company, "title": job.title, "location": where(job),
        "posted": (date.today() if job.age_days is None else
                   date.fromordinal(today().toordinal() - job.age_days)).isoformat(),
        "url": job.url, "sector": job.sector, "fit": job.fit, "why": job.why,
        "have": ", ".join(job.skills), "add": ", ".join(job.gaps),
        "years": "" if job.years_asked is None else f"{job.years_asked}+",
    }


def notify_ntfy(jobs: list[Job], top: int) -> None:
    """One push per job (best first), with 'Open job' and 'Applied: add to tracker' buttons."""
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    tracker_url, tracker_key = os.environ.get("TRACKER_URL"), os.environ.get("TRACKER_KEY", "")
    for j in jobs[:top]:
        actions = [{"action": "view", "label": "Open job", "url": j.url}]
        if tracker_url:
            actions.append({"action": "http", "label": "✅ Applied: add to tracker", "url": tracker_url,
                            "method": "POST", "headers": {"Content-Type": "application/json"},
                            "body": json.dumps(tracker_payload(j, tracker_key)), "clear": True})
        lines = [f"{j.company} · {where(j)} · {describe_age(j)}", j.why]
        if j.gaps:
            lines.append("Could add: " + ", ".join(j.gaps[:5]))
        http("POST", server, {"topic": topic, "title": f"{j.fit} fit: {j.title}"[:250],
                              "message": "\n".join(lines), "click": j.url, "tags": ["briefcase"],
                              "priority": 4 if j.fit == "Strong" else 3, "actions": actions})
    if len(jobs) > top:
        http("POST", server, {"topic": topic, "title": f"{len(jobs) - top} more new jobs",
                              "message": "Lower-ranked matches are listed in the GitHub issue.", "tags": ["memo"]})


# ------------------------------------------------------------------ Main

def run(config_path: Path, seen_path: Path, dry_run: bool = False, test_push: bool = False) -> int:
    cfg = tomllib.loads(config_path.read_text())
    f = {"max_pages": 5, **cfg["filters"]}
    profile = cfg.get("profile", {})
    notify = {"phone_top": 5, "min_fit": "Possible", **cfg.get("notify", {})}
    min_rank = FIT_ORDER[notify["min_fit"]]
    max_age = f.get("max_age_days")
    wanted, in_location = build_filters(f)

    seen: dict = json.loads(seen_path.read_text()) if seen_path.exists() else {}
    baseline = not seen
    # Reposts: the same company and title under a new ID count as already reported.
    reported_sigs = {repost_signature(k.split("|", 1)[0], v.get("title", "")) for k, v in seen.items()}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    found: list[Job] = []
    failures = []
    for c in cfg.get("companies", []):
        fetch = FETCHERS.get(c.get("type", ""))
        if not fetch:
            print(f"! {c.get('name')}: unknown type {c.get('type')!r}", file=sys.stderr)
            continue
        try:
            jobs = [j for j in fetch(c, f, wanted) if in_location(j)]
            for j in jobs:
                j.sector = c.get("sector", "")
            print(f"{c['name']}: {len(jobs)} matching title + location")
            found.extend(jobs)
        except Exception as e:  # one broken site shouldn't stop the others
            failures.append(c["name"])
            print(f"! {c['name']}: {type(e).__name__}: {e}", file=sys.stderr)

    alerts: list[Job] = []
    sigs_this_run: set[str] = set()
    for j in found:
        if j.key in seen and not test_push:
            continue
        sig = repost_signature(j.company, j.title)
        reason = None
        if not test_push and sig in reported_sigs:
            reason = "repost of a job already reported"
        elif sig in sigs_this_run:
            reason = "same job listed twice"
        elif max_age is not None and j.age_days is not None and j.age_days > max_age:
            reason = f"posted {j.age_days} days ago"
        if reason is None:
            if j.detail and not j.description:  # only read descriptions for new, recent jobs
                try:
                    d = j.detail()
                    j.description = d.get("description", "")
                    if j.age_days is None and d.get("posted_iso"):
                        j.age_days = age_from_iso(d["posted_iso"])
                except Exception as e:
                    print(f"  ! {j.company}: couldn't read description for {j.job_id}: {e}", file=sys.stderr)
            reason = evaluate(j, profile)
            if reason is None and FIT_ORDER[j.fit] > min_rank:
                reason = f"{j.fit.lower()} fit"
        sigs_this_run.add(sig)
        if reason:
            print(f"  skip {j.company}: {j.title} ({reason})")
        else:
            alerts.append(j)
        if not test_push:  # remember every new job, reported or not, so it's never re-checked
            seen[j.key] = {"title": j.title, "first_seen": now, **({"skipped": reason} if reason else {})}

    alerts.sort(key=lambda j: (FIT_ORDER[j.fit], -len(j.skills), j.age_days if j.age_days is not None else 99))
    print(f"{len(found)} matching title + location, {len(alerts)} to report"
          + (" (first run)" if baseline else "") + (" (test push)" if test_push else ""))

    if dry_run:
        if alerts:
            print(format_markdown(alerts, "Would report:"))
    elif test_push:
        notify_ntfy(alerts, notify["phone_top"])
    else:
        if alerts:
            notify_github_issue(alerts, baseline, max_age)
            if not baseline:
                notify_ntfy(alerts, notify["phone_top"])
        seen_path.write_text(json.dumps(seen, indent=1, sort_keys=True) + "\n")

    # Fail the run only if every site failed, so a single outage doesn't spam errors.
    return 1 if failures and len(failures) == len(cfg.get("companies", [])) else 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--seen", default="seen.json")
    ap.add_argument("--dry-run", action="store_true", help="print what would be reported; don't notify or save")
    ap.add_argument("--test-push", action="store_true",
                    help="push the current best matches to the phone even if already seen; saves nothing")
    a = ap.parse_args()
    sys.exit(run(Path(a.config), Path(a.seen), a.dry_run, a.test_push or os.environ.get("TEST_PUSH") == "true"))


if __name__ == "__main__":
    main()

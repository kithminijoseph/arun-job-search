#!/usr/bin/env python3
"""Job alert monitor: checks company careers sites and UK job boards and reports new matching jobs.

Reads config.toml, remembers jobs it has already seen in seen.json, and for every
new job that is recent, in the right place, pays enough, is with an employer that
holds a Skilled Worker sponsor licence, and fits the candidate's skills and level,
sends notifications (GitHub issue and/or ntfy push).
Standard library only, so it runs on GitHub Actions with no installs.
"""
from __future__ import annotations

import argparse
import base64
import csv
import html
import io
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
    salary_min: int | None = None
    salary_max: int | None = None
    salary_est: bool = False         # the job board estimated the pay; the ad didn't state it
    sponsor: str = ""                # what we know about visa sponsorship, shown in the alert
    from_board: bool = False         # found on a job board (employer must be checked) vs a company's own site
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


# ------------------------------------------------------------------ Job boards
# Boards cover every employer, not just the ones listed in config.toml. They need
# free API keys (set as GitHub secrets); a board without keys is skipped quietly.

class SkipSource(Exception):
    """A source that isn't set up (e.g. no API key): skipped, not counted as a failure."""


def _money(v) -> int | None:
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        return None
    return n if n >= 1000 else None      # small numbers are day or hourly rates, not salaries


def fetch_adzuna(b: dict, f: dict, wanted) -> list[Job]:
    app_id, app_key = os.environ.get("ADZUNA_APP_ID"), os.environ.get("ADZUNA_APP_KEY")
    if not (app_id and app_key):
        raise SkipSource("set the ADZUNA_APP_ID and ADZUNA_APP_KEY secrets to use Adzuna")
    jobs: dict[str, Job] = {}
    for term in f.get("board_search_terms") or f["search_terms"]:
        for page in range(1, b.get("max_pages", 1) + 1):
            q = {"app_id": app_id, "app_key": app_key, "what": term, "where": b.get("where", "London"),
                 "distance": b.get("distance_km", 25), "max_days_old": f.get("max_age_days") or 7,
                 "sort_by": "date", "results_per_page": 50, "content-type": "application/json"}
            data = http("GET", f"https://api.adzuna.com/v1/api/jobs/gb/search/{page}?" + urllib.parse.urlencode(q))
            results = (data.get("results") if isinstance(data, dict) else None) or []
            for r in results:
                jid, title = str(r.get("id")), strip_html(r.get("title", ""))
                if f"adzuna-{jid}" in jobs or not wanted(title):
                    continue
                if (r.get("contract_type") or "") == "contract":
                    continue
                job = Job(strip_html((r.get("company") or {}).get("display_name", "")) or "Unknown employer",
                          f"adzuna-{jid}", title, [(r.get("location") or {}).get("display_name", "")],
                          r.get("redirect_url", ""), (r.get("created") or "")[:10], age_from_iso(r.get("created")),
                          strip_html(r.get("description", "")), from_board=True)
                job.salary_min, job.salary_max = _money(r.get("salary_min")), _money(r.get("salary_max"))
                job.salary_est = str(r.get("salary_is_predicted")) in ("1", "True", "true")
                jobs[job.job_id] = job
            if len(results) < 50:
                break
    return list(jobs.values())


def fetch_reed(b: dict, f: dict, wanted) -> list[Job]:
    key = os.environ.get("REED_API_KEY")
    if not key:
        raise SkipSource("set the REED_API_KEY secret to use Reed")
    auth = {"Authorization": "Basic " + base64.b64encode(f"{key}:".encode()).decode()}
    api = "https://www.reed.co.uk/api/1.0"
    jobs: dict[str, Job] = {}
    for term in f.get("board_search_terms") or f["search_terms"]:
        for page in range(b.get("max_pages", 1)):
            q = {"keywords": term, "locationName": b.get("location", "London"),
                 "distanceFromLocation": b.get("distance_miles", 15), "resultsToTake": 100,
                 "resultsToSkip": page * 100}
            if b.get("direct_employers_only", True):   # agencies hide who the employer is
                q["postedByDirectEmployer"] = "true"
            data = http("GET", f"{api}/search?" + urllib.parse.urlencode(q), headers=auth)
            results = (data.get("results") if isinstance(data, dict) else None) or []
            for r in results:
                jid, title = str(r.get("jobId")), r.get("jobTitle", "")
                if f"reed-{jid}" in jobs or not wanted(title):
                    continue
                try:
                    posted = datetime.strptime(r.get("date", ""), "%d/%m/%Y").date().isoformat()
                except ValueError:
                    posted = ""

                def detail(jid=jid):
                    d = http("GET", f"{api}/jobs/{jid}", headers=auth)
                    return {"description": strip_html(d.get("jobDescription", "")),
                            "salary_min": _money(d.get("yearlyMinimumSalary")),
                            "salary_max": _money(d.get("yearlyMaximumSalary"))}
                job = Job(r.get("employerName", "") or "Unknown employer", f"reed-{jid}", title,
                          [r.get("locationName", "")], r.get("jobUrl") or f"https://www.reed.co.uk/jobs/{jid}",
                          posted, age_from_iso(posted), strip_html(r.get("jobDescription", "")),
                          from_board=True, detail=detail)
                job.salary_min, job.salary_max = _money(r.get("minimumSalary")), _money(r.get("maximumSalary"))
                jobs[job.job_id] = job
            if len(results) < 100:
                break
    return list(jobs.values())


BOARD_FETCHERS = {"adzuna": fetch_adzuna, "reed": fetch_reed}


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


# --- Years of experience -------------------------------------------------------
# Ads write this many ways: "3+ years", "3-5 years", "three (3) years", "minimum of
# 3 years", "at least three years", "5 yrs", "experience of 4+ years".
WORD_NUMS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
             "eight": 8, "nine": 9, "ten": 10, "twelve": 12, "fifteen": 15}
_WORD_NUM_RE = re.compile(r"\b(" + "|".join(WORD_NUMS) + r")\b(\s*\(\s*\d+\s*\))?", re.I)
_N = r"(\d{1,2})\s*\+?\s*(?:(?:-|–|—|to|or)\s*\d{1,2}\s*\+?\s*)?(?:plus\s+|or more\s+|\+\s*)?"
YEARS_RE = re.compile(
    _N + r"(?:years?|yrs?)'?\b[^.\n;]{0,70}?\b(?:experience|exp\b|background|track record|working|developing|"
    r"development|building|commercial|professional|hands-on|programming|coding|engineering)"
    r"|(?:experience|exp)\b[^.\n;]{0,40}?\b(?:of\s+|at least\s+|minimum (?:of\s+)?|over\s+)?" + _N + r"(?:years?|yrs?)\b",
    re.I)

FIT_ORDER = {"Strong": 0, "Possible": 1, "Stretch": 2, "Weak": 3}


def years_asked(text: str) -> int | None:
    """Smallest 'N years ... experience' figure in the description (the minimum bar)."""
    t = _WORD_NUM_RE.sub(lambda m: str(WORD_NUMS[m.group(1).lower()]), text or "")
    found = [int(next(g for g in groups if g)) for groups in YEARS_RE.findall(t)]
    found = [n for n in found if 0 < n <= 20]
    return min(found) if found else None


# --- Salary ---------------------------------------------------------------------
_AMOUNT = r"£\s?(\d{2,3})(?:[,.](\d{3})|\s?k)\b"
_SALARY_RE = re.compile(_AMOUNT + r"(?:\s*(?:-|–|—|to)\s*(?:£\s?)?(\d{2,3})(?:[,.](\d{3})|\s?k)\b)?", re.I)


def salary_from_text(text: str) -> tuple[int | None, int | None]:
    """'£50,000 - £65,000', '£50k-60k', 'up to £70k' -> (min, max). Ignores day rates and small sums."""
    lo = hi = None
    for m in _SALARY_RE.finditer(text or ""):
        tail = (text[m.end():m.end() + 25]).lower()
        if re.match(r"\s*(per|a|/)\s*(day|hour|hr|month)", tail):
            continue
        nums = [int(m.group(1)) * 1000 + (int(m.group(2)) if m.group(2) else 0)]
        if m.group(3):
            nums.append(int(m.group(3)) * 1000 + (int(m.group(4)) if m.group(4) else 0))
        nums = [n for n in nums if 20_000 <= n <= 300_000]
        if not nums:
            continue
        lo = min(nums) if lo is None else min(lo, min(nums))
        hi = max(nums) if hi is None else max(hi, max(nums))
    return lo, hi


def fmt_salary(job: Job) -> str:
    if job.salary_min is None and job.salary_max is None:
        return ""
    k = lambda n: f"£{round(n / 1000)}k"
    lo, hi = job.salary_min, job.salary_max
    text = k(lo) if hi in (None, lo) else (f"up to {k(hi)}" if lo is None else f"{k(lo)}–{k(hi)}")
    return text + (" (board's estimate)" if job.salary_est else "")


# --- Contract roles (can't be sponsored through an agency/umbrella) --------------
CONTRACT_RE = re.compile(r"\b(inside|outside) ir35\b|\bday rate\b|£\s?\d{3,4}\s*(per|a|/)\s*day|\bumbrella\b|"
                         r"\b(\d{1,2}|six|three|twelve)[- ]month contract\b|\bcontract role\b", re.I)


# --- Visa wording in the ad -------------------------------------------------------
_SP = r"(?:visa\s+)?sponsor(?:ship|ed|ing)?"
NO_SPONSOR_RES = [re.compile(p, re.I) for p in (
    r"\bno\s+(?:visa\s+)?sponsorship\b",
    r"\b(?:not|unable|cannot|can ?not|can't|won't|will not|do not|don't|does not|are not able|is not able)\s+"
    r"(?:be\s+)?(?:able\s+to\s+|in a position to\s+|currently\s+|to\s+)?(?:offer|provide|support|consider|accept)\b[^.\n]{0,50}?" + _SP,
    r"\b(?:unable|not able|cannot|can't|do not|don't|will not|won't)\s+(?:to\s+)?sponsor\b",
    r"\bsponsorship\s+(?:is\s+|will\s+)?(?:not|cannot be|can't be|unavailable)\b(?!\s+(?:a\s+)?(?:barrier|problem|issue))",
    r"\bwithout\s+(?:the\s+)?(?:need|requirement|requiring)\s+(?:for\s+|of\s+)?(?:a\s+|current\s+or\s+future\s+)?" + _SP,
    r"\b(?:must|should|will)\s+not\s+(?:now\s+or\s+in\s+the\s+future\s+)?(?:require|need)\b[^.\n]{0,40}?" + _SP,
    r"\bnot\s+(?:require|need)\s+(?:visa\s+)?sponsorship\s+(?:now\s+or\s+in\s+the\s+future|to work)",
    r"\b(?:only|unfortunately)\b[^.\n]{0,60}(?:british|uk) (?:citizens|nationals)\b",
    r"\bsc clearance\b|\bdv clearance\b|\bsecurity clearance (?:is )?required\b|\beligible for (?:sc|dv)\b",
)]
YES_SPONSOR_RES = [re.compile(p, re.I) for p in (
    r"\b(?:visa\s+)?sponsorship\s+(?:is\s+|may be\s+|can be\s+|will be\s+)?(?:available|offered|provided|considered)\b",
    r"\b(?:can|will|able to|happy to|open to|willing to)\s+(?:offer|provide|support|consider)\s+(?:visa\s+)?sponsorship\b",
    r"\b(?:we|company)\s+(?:can\s+|will\s+|do\s+)?sponsor\b", r"\blicensed\s+sponsor\b",
)]
RIGHT_TO_WORK_RE = re.compile(r"right to work in the uk", re.I)


def visa_wording(text: str) -> str:
    """'no' if the ad rules out sponsorship, 'yes' if it offers it, 'rtw' if it only asks for right to work, else ''."""
    if any(p.search(text or "") for p in NO_SPONSOR_RES):
        return "no"
    if any(p.search(text or "") for p in YES_SPONSOR_RES):
        return "yes"
    return "rtw" if RIGHT_TO_WORK_RE.search(text or "") else ""


# --- Employers: agencies and the Home Office sponsor register --------------------
_LEGAL = {"ltd", "limited", "plc", "llp", "llc", "inc", "incorporated", "corp", "corporation", "co", "company",
          "the", "uk", "gb", "group", "holdings", "holding", "europe", "emea", "na"}


def norm_company(name: str) -> str:
    """'J.P. Morgan Securities PLC' -> 'jp morgan securities'; 'Lloyds Bank plc' -> 'lloyds bank'."""
    n = re.sub(r"\.co\.uk\b|\.com\b|\.io\b", " ", name.lower())
    n = n.replace("&", " and ").replace(".", "").replace("'", "")
    words = [w for w in re.sub(r"[^a-z0-9]+", " ", n).split() if w not in _LEGAL]
    return " ".join(words)


class SponsorRegister:
    """Skilled Worker licence holders, from the gov.uk register (updated every working day).
    Downloaded only when a job actually needs checking, and at most once per run."""
    PAGE = "https://www.gov.uk/api/content/government/publications/register-of-licensed-sponsors-workers"

    def __init__(self, aliases: dict | None = None, rows: list[str] | None = None):
        self.aliases = {norm_company(k): norm_company(v) for k, v in (aliases or {}).items()}
        self._names: set[str] | None = None
        self._squashed: set[str] = set()
        self._prefixes: set[str] = set()
        self.error = ""
        if rows is not None:
            self._index(rows)

    def _index(self, names: list[str]) -> None:
        self._names = set()
        for raw in names:
            for part in re.split(r"\bt/a\b|\btrading as\b", raw, flags=re.I):   # "X Ltd T/A Y": index both
                n = norm_company(part)
                if not n:
                    continue
                self._names.add(n)
                self._squashed.add(n.replace(" ", ""))
                words = n.split()
                for i in range(1, min(len(words), 4)):
                    self._prefixes.add(" ".join(words[:i]))

    def _load(self) -> None:
        try:
            page = http("GET", self.PAGE)
            url = next(a["url"] for a in page["details"]["attachments"] if a.get("url", "").endswith(".csv"))
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=120) as resp:
                text = resp.read().decode("utf-8-sig", errors="replace")
            names = [r.get("Organisation Name", "") for r in csv.DictReader(io.StringIO(text))
                     if "skilled worker" in (r.get("Route") or "").lower()]
            if len(names) < 1000:
                raise RuntimeError(f"only {len(names)} rows")
            self._index(names)
            print(f"Sponsor register: {len(self._names or ())} Skilled Worker licence holders loaded")
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            self._names = set()
            print(f"! couldn't load the sponsor register ({self.error}); employers won't be checked this run",
                  file=sys.stderr)

    def check(self, company: str) -> bool | None:
        """True = holds a licence, False = not on the register, None = register unavailable."""
        if self._names is None:
            self._load()
        if not self._names:
            return None
        n = self.aliases.get(norm_company(company), norm_company(company))
        if not n:
            return False
        if n in self._names or n.replace(" ", "") in self._squashed:
            return True
        # "Barclays" on a job board vs "Barclays Bank" on the register. Short single words are too vague.
        return n in self._prefixes and (" " in n or len(n) >= 5)


def is_agency(company: str, patterns: list[str]) -> bool:
    return any(re.search(p, company or "", re.I) for p in patterns)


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

    partial = not job.description or (job.from_board and len(job.description) < 700)  # no ad, or a board's snippet
    if partial:                       # judge mostly on the title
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
    elif not partial:
        why.append("No C#/.NET in the ad")
    if not partial:
        why.append(f"matches {n} of his skills")
    elif job.description:
        why.append(f"only a snippet of the ad was available (mentions {n} of his skills)")
    else:
        why.append("description not available, judged on the title")
    if stretch_title:
        why.append("senior-level title, a step up at %s years" % exp if exp else "senior-level title")
    if job.years_asked is not None:
        why.append(f"asks {job.years_asked}+ years" + (" (more than he has)" if stretch_years else ""))
    pay = fmt_salary(job)
    if pay:
        why.append(f"pays {pay}")
    if job.sponsor:
        why.append(job.sponsor)
    job.why = "; ".join(why) + "."
    return None


def check_employer_and_pay(job: Job, visa: dict, register: SponsorRegister, stage: str) -> str | None:
    """Visa-related checks. stage 'listing' uses only what the search results showed (cheap, before
    reading the full ad); stage 'ad' uses the full description. Returns a reason to skip, or None."""
    min_pay = visa.get("min_salary")
    if stage == "listing":
        if job.from_board and visa.get("skip_agencies", True) and is_agency(job.company, visa.get("agency_patterns", [])):
            return "posted by a recruitment agency, employer hidden"
    else:
        text = f"{job.title}\n{job.description}"
        if job.salary_min is None and job.salary_max is None:
            job.salary_min, job.salary_max = salary_from_text(job.description)
        if CONTRACT_RE.search(text):
            return "contract role"
        wording = visa_wording(job.description)
        if wording == "no":
            return "ad says no visa sponsorship"
        notes = []
        if wording == "yes":
            notes.append("ad says visa sponsorship is available")
        if job.from_board or visa.get("check_all_employers"):
            licensed = register.check(job.company)
            if licensed is False and wording != "yes" and visa.get("require_sponsor_licence", True):
                return "employer not on the Skilled Worker sponsor register"
            notes.append({True: "licensed visa sponsor", False: "not found on the sponsor register",
                          None: "sponsor register unavailable, check the employer"}[licensed])
        if wording == "rtw":
            notes.append("asks for UK right to work, so confirm they'll sponsor a job change")
        job.sponsor = "; ".join(dict.fromkeys(notes))
    # Pay: only a stated top of range below the minimum rules a job out. No pay listed = kept.
    if min_pay and job.salary_max is not None and not job.salary_est and job.salary_max < min_pay:
        return f"pays up to £{job.salary_max:,}"
    return None


def repost_signature(company: str, title: str) -> str:
    return f"{norm_company(company)}|{norm_title(title)}"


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
            meta = " · ".join(m for m in (j.company, where(j), fmt_salary(j), describe_age(j)) if m)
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
        "posted": (today() if job.age_days is None else
                   date.fromordinal(today().toordinal() - job.age_days)).isoformat(),
        "url": job.url, "sector": job.sector, "fit": job.fit, "why": job.why,
        "have": ", ".join(job.skills), "add": ", ".join(job.gaps),
        "years": "" if job.years_asked is None else f"{job.years_asked}+",
        "salary": fmt_salary(job),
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
        lines = [" · ".join(m for m in (j.company, where(j), fmt_salary(j), describe_age(j)) if m), j.why]
        if j.gaps:
            lines.append("Could add: " + ", ".join(j.gaps[:5]))
        http("POST", server, {"topic": topic, "title": f"{j.fit} fit: {j.title}"[:250],
                              "message": "\n".join(lines), "click": j.url, "tags": ["briefcase"],
                              "priority": 4 if j.fit == "Strong" else 3, "actions": actions})
    if len(jobs) > top:
        http("POST", server, {"topic": topic, "title": f"{len(jobs) - top} more new jobs",
                              "message": "Lower-ranked matches are listed in the GitHub issue.", "tags": ["memo"]})


# ------------------------------------------------------------------ Main

def board_due(meta: dict, name: str, hours: float, now: datetime) -> bool:
    last = (meta.get("boards") or {}).get(name)
    if not last:
        return True
    try:
        return (now - datetime.fromisoformat(last)).total_seconds() >= hours * 3600 - 900  # 15 min slack
    except ValueError:
        return True


def run(config_path: Path, seen_path: Path, dry_run: bool = False, test_push: bool = False,
        register: SponsorRegister | None = None) -> int:
    cfg = tomllib.loads(config_path.read_text())
    f = {"max_pages": 5, **cfg["filters"]}
    profile = cfg.get("profile", {})
    visa = cfg.get("visa", {})
    notify = {"phone_top": 5, "min_fit": "Possible", **cfg.get("notify", {})}
    min_rank = FIT_ORDER[notify["min_fit"]]
    max_age = f.get("max_age_days")
    wanted, in_location = build_filters(f)
    register = register or SponsorRegister(visa.get("sponsor_aliases"))

    seen: dict = json.loads(seen_path.read_text()) if seen_path.exists() else {}
    meta = seen.pop("_meta", {})
    baseline = not seen
    # Reposts: the same company and title under a new ID count as already reported.
    reported_sigs = {repost_signature(k.split("|", 1)[0], v.get("title", "")) for k, v in seen.items()}
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat(timespec="seconds")

    found: list[Job] = []
    failures, attempted = [], 0
    for c in cfg.get("companies", []):
        fetch = FETCHERS.get(c.get("type", ""))
        if not fetch:
            print(f"! {c.get('name')}: unknown type {c.get('type')!r}", file=sys.stderr)
            continue
        attempted += 1
        try:
            jobs = [j for j in fetch(c, f, wanted) if in_location(j)]
            for j in jobs:
                j.sector = c.get("sector", "")
            print(f"{c['name']}: {len(jobs)} matching title + location")
            found.extend(jobs)
        except Exception as e:  # one broken site shouldn't stop the others
            failures.append(c["name"])
            print(f"! {c['name']}: {type(e).__name__}: {e}", file=sys.stderr)

    for b in cfg.get("boards", []):
        name, fetch = b.get("name") or b.get("type", ""), BOARD_FETCHERS.get(b.get("type", ""))
        if not fetch:
            print(f"! board {name}: unknown type {b.get('type')!r}", file=sys.stderr)
            continue
        if not test_push and not board_due(meta, name, b.get("every_hours", 3), now_dt):
            print(f"{name}: not due yet (runs every {b.get('every_hours', 3)} hours)")
            continue
        try:
            jobs = fetch(b, f, wanted)
            attempted += 1
            print(f"{name}: {len(jobs)} matching title")
            found.extend(jobs)
            if not (dry_run or test_push):
                meta.setdefault("boards", {})[name] = now
        except SkipSource as e:
            print(f"{name}: skipped ({e})")
        except Exception as e:
            attempted += 1
            failures.append(name)
            print(f"! {name}: {type(e).__name__}: {e}", file=sys.stderr)

    # Careers sites first, so a job found on both a careers site and a board is reported with the direct link.
    found.sort(key=lambda j: j.from_board)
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
        else:
            reason = check_employer_and_pay(j, visa, register, "listing")
        if reason is None:
            if j.detail and (not j.description or (j.from_board and len(j.description) < 700)):
                # only read full ads for new, recent jobs
                try:
                    d = j.detail()
                    j.description = d.get("description") or j.description
                    if j.age_days is None and d.get("posted_iso"):
                        j.age_days = age_from_iso(d["posted_iso"])
                    if d.get("salary_max") or d.get("salary_min"):
                        j.salary_min, j.salary_max = d.get("salary_min"), d.get("salary_max")
                except Exception as e:
                    print(f"  ! {j.company}: couldn't read description for {j.job_id}: {e}", file=sys.stderr)
            reason = check_employer_and_pay(j, visa, register, "ad") or evaluate(j, profile)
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
        seen["_meta"] = meta
        seen_path.write_text(json.dumps(seen, indent=1, sort_keys=True) + "\n")

    # Fail the run only if every source failed, so a single outage doesn't spam errors.
    return 1 if failures and len(failures) == attempted else 0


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

"""Build watchlist.json: well-paying tech and fintech employers that hold a UK Skilled Worker sponsor
licence and hire software engineers in London.

Where the companies come from: career-ops' employer registry (github.com/career-ops-hq/career-ops,
folder employers/boards), a list of ~49,000 companies matched to their careers feeds, licensed
CC BY 4.0. Only Greenhouse, Lever and Ashby boards are used: they answer one request per company,
so hundreds can be checked every run. (Workday rate-limits, so Workday employers are hand-picked in
config.toml instead.)

A company makes the watchlist only if:
  1. its name is on the gov.uk register of licensed Skilled Worker sponsors,
  2. its name doesn't suggest an unrelated sector (care, schools, councils, law firms, agencies...),
  3. it has at least [watchlist] min_open_jobs open roles (a stand-in for size: small firms rarely
     reach the pay a visa needs),
  4. at least min_engineering_share of its roles are engineering/tech (so it's a tech or fintech
     company, not, say, a retailer with one developer), and
  5. it has at least one software role in London (or UK remote) right now.

Run weekly by .github/workflows/watchlist.yml:
    python build_watchlist.py --registry career-ops/employers/boards
"""
import argparse
import concurrent.futures
import glob
import json
import re
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path

import monitor

ATS = ("greenhouse", "lever", "ashby")
ENGINEERING_RE = re.compile(
    r"engineer|developer|software|data scien|data analy|machine learning|\bml\b|\bai\b|platform|devops|"
    r"\bsre\b|infrastructure|security|architect|product manager|designer|\bqa\b|technical", re.I)


def load_registry(folder: str) -> list[dict]:
    rows, seen = [], set()
    for ats in ATS:
        for path in sorted(glob.glob(f"{folder}/{ats}/*.ndjson")):
            for line in open(path, encoding="utf-8"):
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                key = (r.get("ats"), str(r.get("board", "")).lower())
                if r.get("ats") in ATS and r.get("board") and r.get("name") and key not in seen:
                    seen.add(key)
                    rows.append(r)
    return rows


def probe(row: dict, filters: dict, wanted, in_location) -> dict:
    """Read one board once: total roles, engineering share, London software roles."""
    c = {"name": row["name"], "board": row["board"], "light": True}
    jobs = monitor.FETCHERS[row["ats"]](c, filters, lambda title: True)
    titles = [j.title for j in jobs]
    eng = sum(bool(ENGINEERING_RE.search(t)) for t in titles)
    london_sw = [j.title for j in jobs if wanted(j.title) and in_location(j)]
    return {"name": row["name"], "type": row["ats"], "board": row["board"], "open_jobs": len(jobs),
            "engineering_share": round(eng / len(jobs), 2) if jobs else 0.0,
            "london_software_jobs": len(london_sw), "examples": london_sw[:3]}


def build(registry_dir: str, config_path: Path, register: monitor.SponsorRegister | None = None,
          workers: int = 16) -> tuple[list[dict], list[str]]:
    cfg = tomllib.loads(config_path.read_text())
    wl = {"min_open_jobs": 20, "min_engineering_share": 0.25, "min_london_software_jobs": 1,
          "max_companies": 300, "exclude_name_patterns": [], **cfg.get("watchlist", {})}
    filters = {"max_pages": 1, **cfg["filters"]}
    wanted, in_location = monitor.build_filters(filters)
    register = register or monitor.SponsorRegister(cfg.get("visa", {}).get("sponsor_aliases"))
    have = {monitor.norm_company(c["name"]) for c in cfg.get("companies", [])}
    exclude = [re.compile(p, re.I) for p in wl["exclude_name_patterns"]]
    agencies = cfg.get("visa", {}).get("agency_patterns", [])

    rows = load_registry(registry_dir)
    log = [f"{len(rows)} Greenhouse/Lever/Ashby boards in the registry"]
    candidates = []
    for r in rows:
        name = r["name"]
        if monitor.norm_company(name) in have or any(p.search(name) for p in exclude) \
                or monitor.is_agency(name, agencies):
            continue
        if register.check(name):
            candidates.append(r)
    if register.error:
        raise RuntimeError(f"sponsor register unavailable ({register.error}); not rebuilding the watchlist")
    log.append(f"{len(candidates)} of them are licensed visa sponsors (and not an excluded sector)")

    kept, dropped = [], {"too small": 0, "not mainly tech": 0, "no London software roles": 0, "unreadable": 0}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(probe, r, filters, wanted, in_location): r for r in candidates}
        for fut in concurrent.futures.as_completed(futures):
            try:
                p = fut.result()
            except Exception:
                dropped["unreadable"] += 1
                continue
            if p["open_jobs"] < wl["min_open_jobs"]:
                dropped["too small"] += 1
            elif p["engineering_share"] < wl["min_engineering_share"]:
                dropped["not mainly tech"] += 1
            elif p["london_software_jobs"] < wl["min_london_software_jobs"]:
                dropped["no London software roles"] += 1
            else:
                kept.append(p)
    # One entry per company (some have several boards): keep the board with most London software roles.
    best: dict[str, dict] = {}
    for p in kept:
        k = monitor.norm_company(p["name"])
        if k not in best or p["london_software_jobs"] > best[k]["london_software_jobs"]:
            best[k] = p
    kept = sorted(best.values(), key=lambda p: (-p["london_software_jobs"], -p["open_jobs"]))[:wl["max_companies"]]
    log.append("dropped: " + ", ".join(f"{v} {k}" for k, v in dropped.items()))
    log.append(f"{len(kept)} companies on the watchlist")
    return kept, log


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--registry", required=True, help="path to career-ops employers/boards")
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--out", default="watchlist.json")
    ap.add_argument("--report", default="watchlist-report.md")
    a = ap.parse_args()
    kept, log = build(a.registry, Path(a.config))
    now = datetime.now(timezone.utc).strftime("%d %b %Y %H:%M")
    Path(a.out).write_text(json.dumps({
        "built": now + " UTC",
        "source": "career-ops employer registry (github.com/career-ops-hq/career-ops, employers/boards), CC BY 4.0; "
                  "gov.uk register of licensed sponsors",
        "companies": [{"name": p["name"], "sector": "Tech (watchlist)", "type": p["type"], "board": p["board"],
                       **({"light": True} if p["type"] == "greenhouse" else {})} for p in kept],
    }, indent=1) + "\n")
    lines = [f"# Watchlist, built {now} UTC", "", *[f"- {l}" for l in log], "",
             "| Company | Board | Open roles | Tech share | London software roles | e.g. |", "|---|---|---|---|---|---|"]
    lines += [f"| {p['name']} | {p['type']}:{p['board']} | {p['open_jobs']} | {p['engineering_share']:.0%} | "
              f"{p['london_software_jobs']} | {'; '.join(p['examples'])} |" for p in kept]
    Path(a.report).write_text("\n".join(lines) + "\n")
    print("\n".join(log))


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        print(f"! {e}", file=sys.stderr)
        sys.exit(1)

"""Tests using response shapes captured from the live sites (Dec 2026)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import monitor  # noqa: E402

FILTERS = {
    "search_terms": [".NET"],
    "title_include": [r"\.net", "c#", "software (engineer|developer)", "full[- ]?stack"],
    "title_exclude": ["graduate", "manager", r"\bjava\b(?!.*\.net)", r"\bios\b"],
    "locations": ["London", "Fleet Place"],
    "max_pages": 3,
}
WANTED, IN_LOC = monitor.build_filters(FILTERS)

WORKDAY_LIST = {"total": 4, "jobPostings": [
    {"title": "Senior .NET Engineer", "externalPath": "/job/London-United-Kingdom/Senior-NET-Engineer_R1",
     "locationsText": "London, United Kingdom", "postedOn": "Posted Today", "bulletFields": ["R1", "Division: Engineering"]},
    {"title": "Data Integration Developer", "externalPath": "/job/Prague/Data_R2",
     "locationsText": "Gemini Building A, Prague", "postedOn": "Posted 2 Days Ago", "bulletFields": ["R2"]},
    {"title": "Full Stack Software Developer", "externalPath": "/job/Multi/FS_R3",
     "locationsText": "2 Locations", "postedOn": "Posted Yesterday", "bulletFields": ["R3"]},
    {"title": "Senior Java Developer", "externalPath": "/job/London/Java_R4",
     "locationsText": "London", "postedOn": "Posted Today", "bulletFields": ["R4"]},
]}
WORKDAY_DETAIL_R3 = {"jobPostingInfo": {"location": "Bristol Office", "additionalLocations": ["Fleet Place Office"]}}

ORACLE_LIST = {"items": [{"TotalJobsCount": 2, "requisitionList": [
    {"Id": "210001", "Title": "Software Engineer III - C#/.NET", "PostedDate": "2026-12-05",
     "PrimaryLocation": "London, United Kingdom", "secondaryLocations": []},
    {"Id": "210002", "Title": "Software Engineer II", "PostedDate": "2026-12-04",
     "PrimaryLocation": "Glasgow, United Kingdom", "secondaryLocations": [{"Name": "London, United Kingdom"}]},
    {"Id": "210003", "Title": "Wealth Advisor", "PostedDate": "2026-12-04",
     "PrimaryLocation": "London, United Kingdom", "secondaryLocations": []},
]}]}


def fake_http_factory(routes):
    calls = []

    def fake(method, url, body=None, headers=None):
        calls.append((method, url, body))
        for key, resp in routes:
            if key in url:
                if isinstance(resp, Exception):
                    raise resp
                return resp(method, url, body) if callable(resp) else resp
        raise AssertionError(f"unexpected request {method} {url}")
    return fake, calls


def workday_pages(method, url, body):
    return WORKDAY_LIST if body["offset"] == 0 else {"total": 4, "jobPostings": []}


class FetcherTests(unittest.TestCase):
    def test_workday_filters_and_resolves_multi_location(self):
        fake, calls = fake_http_factory([("/job/Multi/FS_R3", WORKDAY_DETAIL_R3), ("/jobs", workday_pages)])
        c = {"name": "JET", "host": "wd3.myworkdaysite.com", "tenant": "takeaway", "site": "JET-ECS-R",
             "job_url_base": "https://wd3.myworkdaysite.com/recruiting/takeaway/JET-ECS-R"}
        with mock.patch.object(monitor, "http", fake):
            jobs = [j for j in monitor.fetch_workday(c, FILTERS, WANTED) if IN_LOC(j)]
        self.assertEqual({j.job_id for j in jobs}, {"R1", "R3"})  # Prague and Java-only dropped
        r3 = next(j for j in jobs if j.job_id == "R3")
        self.assertIn("Fleet Place Office", r3.locations)
        self.assertEqual(r3.url, "https://wd3.myworkdaysite.com/recruiting/takeaway/JET-ECS-R/job/Multi/FS_R3")
        # Page 1 had fewer than 20 jobs, so it must not request page 2.
        self.assertEqual(sum(1 for m, u, b in calls if u.endswith("/jobs")), 1)

    def test_oracle_primary_and_secondary_locations(self):
        fake, calls = fake_http_factory([("recruitingCEJobRequisitions", ORACLE_LIST)])
        c = {"name": "JPMorgan Chase", "host": "jpmc.fa.oraclecloud.com", "site_number": "CX_1001"}
        with mock.patch.object(monitor, "http", fake):
            jobs = [j for j in monitor.fetch_oracle(c, FILTERS, WANTED) if IN_LOC(j)]
        self.assertEqual({j.job_id for j in jobs}, {"210001", "210002"})
        self.assertEqual(jobs[0].url, "https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/210001")
        url = calls[0][1]
        self.assertIn("siteNumber=CX_1001", url)
        self.assertIn("keyword=%22.NET%22", url)
        self.assertNotIn("sortBy", url)  # relevance order by default

    def test_oracle_site_number_from_page_html(self):
        monitor._oracle_site_cache.clear()
        fake, _ = fake_http_factory([
            ("recruitingCESites", {"items": []}),
            ("/sites/BNY-Careers", '<script>var cfg={siteNumber:"CX_1002"}</script>'),
        ])
        with mock.patch.object(monitor, "http", fake):
            self.assertEqual(monitor.oracle_site_number({"host": "eofe.fa.us2.oraclecloud.com", "site": "BNY-Careers"}), "CX_1002")

    def test_greenhouse_lever_ashby(self):
        fake, _ = fake_http_factory([
            ("greenhouse.io", {"jobs": [{"id": 7, "title": "Backend Software Engineer", "location": {"name": "London"},
                                         "absolute_url": "https://g/7", "updated_at": "2026-12-01T10:00:00Z"}]}),
            ("lever.co", [{"id": "abc", "text": "Senior .NET Developer", "categories": {"location": "London"},
                           "hostedUrl": "https://l/abc", "createdAt": 1764950400000}]),
            ("ashbyhq.com", {"jobs": [{"id": "x1", "title": "Software Engineer", "location": "Berlin",
                                        "secondaryLocations": [{"location": "London"}], "jobUrl": "https://a/x1"}]}),
        ])
        with mock.patch.object(monitor, "http", fake):
            g = monitor.fetch_greenhouse({"name": "G", "board": "g"}, FILTERS, WANTED)
            l = monitor.fetch_lever({"name": "L", "board": "l"}, FILTERS, WANTED)
            a = monitor.fetch_ashby({"name": "A", "board": "a"}, FILTERS, WANTED)
        self.assertEqual([j.job_id for j in g + l + a], ["7", "abc", "x1"])
        self.assertTrue(all(IN_LOC(j) for j in g + l + a))
        self.assertEqual(l[0].posted, "2025-12-05")


class RunTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cfg = self.dir / "config.toml"
        self.seen = self.dir / "seen.json"
        self.cfg.write_text("""
[filters]
search_terms = [".NET"]
title_include = ['\\.net', 'software (engineer|developer)']
locations = ["London"]
max_pages = 2

[[companies]]
name = "JPMorgan Chase"
type = "oracle"
host = "jpmc.fa.oraclecloud.com"
site_number = "CX_1001"

[[companies]]
name = "Broken Co"
type = "workday"
host = "broken.wd1.myworkdayjobs.com"
tenant = "broken"
site = "Careers"
""")

    def _run(self, oracle_resp):
        issues, pushes = [], []
        fake, _ = fake_http_factory([
            ("recruitingCEJobRequisitions", oracle_resp),
            ("broken.wd1", ConnectionError("site down")),
            ("api.github.com", lambda m, u, b: issues.append(b) or {}),
        ])
        env = {"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "kit/job-alerts", "NTFY_TOPIC": "arun-jobs"}
        with mock.patch.object(monitor, "http", fake), mock.patch.dict("os.environ", env), \
                mock.patch.object(monitor.urllib.request, "urlopen",
                                  lambda req, timeout=0: pushes.append(req) or mock.MagicMock()):
            code = monitor.run(self.cfg, self.seen)
        return code, issues, pushes

    def test_first_run_is_baseline_then_only_new_jobs_alert(self):
        code, issues, pushes = self._run(ORACLE_LIST)
        self.assertEqual(code, 0)  # one broken site doesn't fail the run
        self.assertEqual(len(issues), 1)
        self.assertIn("set up", issues[0]["title"])
        self.assertEqual(pushes, [])  # no phone spam on the first run
        self.assertEqual(len(json.loads(self.seen.read_text())), 2)

        code, issues, pushes = self._run(ORACLE_LIST)  # nothing new
        self.assertEqual((issues, pushes), ([], []))

        newer = json.loads(json.dumps(ORACLE_LIST))
        newer["items"][0]["requisitionList"].insert(0, {
            "Id": "210999", "Title": "Lead .NET Software Engineer", "PostedDate": "2026-12-06",
            "PrimaryLocation": "London, United Kingdom", "secondaryLocations": []})
        code, issues, pushes = self._run(newer)
        self.assertEqual(len(issues), 1)
        self.assertIn("1 new job", issues[0]["title"])
        self.assertIn("Lead .NET Software Engineer", issues[0]["body"])
        self.assertIn("[.NET]", issues[0]["body"])
        self.assertEqual(len(pushes), 1)
        self.assertEqual(pushes[0].get_header("Click"),
                         "https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/210999")


class ConfigTests(unittest.TestCase):
    def test_shipped_config_is_valid_and_filters_behave(self):
        import tomllib
        cfg = tomllib.loads((Path(__file__).resolve().parent.parent / "config.toml").read_text())
        for c in cfg["companies"]:
            self.assertIn(c["type"], monitor.FETCHERS, c["name"])
        wanted, _ = monitor.build_filters(cfg["filters"])
        keep = ["Senior .NET Engineer - Real Time Product Engineering", "Software Engineer III - C#/.NET",
                "Full Stack Software Developer - Bristol", "Senior Software Developer (DotNet)", "Java/.NET Developer"]
        drop = ["Senior Java Developer", "Software Engineer Graduate Scheme (London)", "Engineering Manager",
                "Director, AI Product Management", "Wealth Advisor", "iOS Software Engineer"]
        self.assertEqual([t for t in keep if not wanted(t)], [])
        self.assertEqual([t for t in drop if wanted(t)], [])


if __name__ == "__main__":
    unittest.main()

"""Tests using response shapes captured from the live sites (Dec 2026)."""
import json
import sys
import tempfile
import tomllib
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import monitor  # noqa: E402

CFG = tomllib.loads((ROOT / "config.toml").read_text())
PROFILE = CFG["profile"]


def days_ago(n):
    return (monitor.today() - timedelta(days=n)).isoformat()


FILTERS = {**CFG["filters"], "search_terms": [".NET"], "max_pages": 3}
WANTED, IN_LOC = monitor.build_filters(FILTERS)

NET_DESC = ("We need strong C# / .NET backend experience, TypeScript and React on the frontend, "
            "event-driven microservices on Azure, SQL Server, Kafka and Kubernetes. 2+ years of experience.")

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
WORKDAY_DETAIL_R3 = {"jobPostingInfo": {"location": "Bristol Office", "additionalLocations": ["Fleet Place Office"],
                                        "jobDescription": "<p>" + NET_DESC + "</p>"}}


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


class DateAndTitleTests(unittest.TestCase):
    def test_workday_posted_text(self):
        self.assertEqual([monitor.age_from_workday(t) for t in
                          ["Posted Today", "Posted Yesterday", "Posted 3 Days Ago", "Posted 30+ Days Ago", ""]],
                         [0, 1, 3, 30, None])

    def test_repost_signature_ignores_requisition_numbers(self):
        self.assertEqual(monitor.repost_signature("JET", "Software Engineer (R_052625-1)"),
                         monitor.repost_signature("JET", "Software Engineer R_060001"))

    def test_years_asked_takes_the_minimum_bar(self):
        self.assertEqual(monitor.years_asked("3+ years of experience in C#. 5+ years experience preferred."), 3)
        self.assertIsNone(monitor.years_asked("A company with 20 years of history."))

    def test_title_filters_for_three_years_experience(self):
        keep = ["Software Engineer III - Backend Engineer - Chase UK", "Senior Fullstack Software Engineer (oriented Backend)",
                "Full Stack Software Developer - Bristol", "Software Engineer (.NET)", "Java/.NET Developer"]
        drop = ["Lead Software Engineer - Backend Engineer - Chase UK", "Senior Lead Software Engineer - Python",
                "Sr Lead Software Engineer - KDB+ / Q", "Senior Lead Software Engineer - Quant Investment Strategies",
                "Senior Vice President, Full-Stack Engineer", "Software Engineer Graduate Scheme", "Senior Java Developer",
                "Lead eSoftware Engineer - C++", "Engineering Manager"]
        self.assertEqual([t for t in keep if not WANTED(t)], [])
        self.assertEqual([t for t in drop if WANTED(t)], [])


class EvaluateTests(unittest.TestCase):
    def job(self, title, desc):
        return monitor.Job("JET", "1", title, ["London"], "https://x", description=desc)

    def test_strong_possible_stretch_and_skip(self):
        strong = self.job("Software Engineer", NET_DESC)
        self.assertIsNone(monitor.evaluate(strong, PROFILE))
        self.assertEqual(strong.fit, "Strong")
        self.assertIn("C#", strong.skills)
        self.assertIn("Kafka", strong.gaps)
        self.assertIn("Kubernetes", strong.gaps)
        self.assertTrue(strong.why.startswith("Asks for C# and .NET"))

        senior = self.job("Senior Fullstack Software Engineer", NET_DESC)
        monitor.evaluate(senior, PROFILE)
        self.assertEqual(senior.fit, "Possible")
        self.assertIn("step up", senior.why)

        python_only = self.job("Software Engineer", "Python services on AWS with Docker and REST APIs.")
        monitor.evaluate(python_only, PROFILE)
        self.assertEqual(python_only.fit, "Possible")

        java = self.job("Software Engineer", "Java and Spring Boot on AWS.")
        monitor.evaluate(java, PROFILE)
        self.assertEqual(java.fit, "Weak")

        too_senior = self.job("Software Engineer", "C# .NET. 7+ years of professional experience.")
        self.assertEqual(monitor.evaluate(too_senior, PROFILE), "asks 7+ years")

    def test_no_description_judged_on_title(self):
        j = self.job("Software Engineer (.NET)", "")
        monitor.evaluate(j, PROFILE)
        self.assertEqual(j.fit, "Possible")


class FetcherTests(unittest.TestCase):
    def test_workday_uses_location_facet_and_resolves_multi_location(self):
        facets = {"total": 900, "jobPostings": [], "facets": [{"facetParameter": "locationMainGroup", "values": [
            {"facetParameter": "locations", "values": [{"descriptor": "London", "id": "LON1"},
                                                       {"descriptor": "Prague", "id": "PRG1"}]}]}]}
        bodies = []

        def jobs(method, url, body):
            bodies.append(body)
            if body["searchText"] == "":
                return facets
            return WORKDAY_LIST if body["offset"] == 0 else {"jobPostings": []}
        fake, _ = fake_http_factory([("/job/Multi/FS_R3", WORKDAY_DETAIL_R3), ("/jobs", jobs)])
        c = {"name": "JET", "host": "wd3.myworkdaysite.com", "tenant": "takeaway", "site": "JET-ECS-R",
             "job_url_base": "https://wd3.myworkdaysite.com/recruiting/takeaway/JET-ECS-R"}
        with mock.patch.object(monitor, "http", fake):
            found = [j for j in monitor.fetch_workday(c, FILTERS, WANTED) if IN_LOC(j)]
        self.assertEqual(bodies[1]["appliedFacets"], {"locations": ["LON1"]})
        self.assertEqual({j.job_id for j in found}, {"R1", "R3"})  # Prague and Java-only dropped
        r3 = next(j for j in found if j.job_id == "R3")
        self.assertIn("Fleet Place Office", r3.locations)
        self.assertIn("C#", r3.description)
        self.assertEqual(r3.age_days, 1)

    def test_oracle_newest_first_stops_at_old_jobs(self):
        page = {"items": [{"requisitionList": [
            {"Id": str(i), "Title": "Software Engineer III" if i == 1 else "Wealth Advisor",
             "PostedDate": days_ago(0 if i < 20 else 9), "PrimaryLocation": "LONDON, United Kingdom",
             "secondaryLocations": []} for i in range(25)]}]}
        fake, calls = fake_http_factory([("recruitingCEJobRequisitions", page)])
        c = {"name": "JPMorgan Chase", "host": "jpmc.fa.oraclecloud.com", "site_number": "CX_1001"}
        with mock.patch.object(monitor, "http", fake):
            found = monitor.fetch_oracle(c, FILTERS, WANTED)
        self.assertEqual([j.job_id for j in found], ["1"])
        self.assertEqual(len(calls), 1)  # oldest on page 1 is past max_age_days, so no page 2
        self.assertIn("sortBy=POSTING_DATES_DESC", calls[0][1])
        self.assertIn("keyword=%22.NET%22", calls[0][1])

    def test_oracle_description_lookup(self):
        fake, calls = fake_http_factory([
            ("recruitingCEJobRequisitionDetails", {"items": [{"ExternalDescriptionStr": "<p>C# and .NET</p>",
                                                              "ExternalQualificationsStr": "3+ years experience"}]}),
            ("recruitingCEJobRequisitions", {"items": [{"requisitionList": [
                {"Id": "9", "Title": "Software Engineer", "PostedDate": days_ago(1), "PrimaryLocation": "London"}]}]}),
        ])
        c = {"name": "BNY", "host": "eofe.fa.us2.oraclecloud.com", "site_number": "CX_3001"}
        with mock.patch.object(monitor, "http", fake):
            job = monitor.fetch_oracle(c, FILTERS, WANTED)[0]
            d = job.detail()
        self.assertIn("C# and .NET", d["description"])
        self.assertIn('ById;Id=%229%22,siteNumber=CX_3001', calls[-1][1])


class RunTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cfg = self.dir / "config.toml"
        self.seen = self.dir / "seen.json"
        text = (ROOT / "config.toml").read_text()
        head = text[:text.index("[[companies]]")]
        self.cfg.write_text(head + """
[[companies]]
name = "JPMorgan Chase"
sector = "Banking"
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
        self.reqs = [
            {"Id": "100", "Title": "Software Engineer III", "PostedDate": days_ago(1), "PrimaryLocation": "LONDON, United Kingdom"},
            {"Id": "101", "Title": "Software Engineer II (.NET)", "PostedDate": days_ago(10), "PrimaryLocation": "London"},
        ]
        self.descs = {"100": NET_DESC, "101": NET_DESC, "102": NET_DESC, "103": NET_DESC}

    def _run(self, test_push=False):
        issues, pushes = [], []

        def details(m, url, b):
            jid = url.split("Id=%22")[1].split("%22")[0]
            return {"items": [{"ExternalDescriptionStr": self.descs[jid]}]}
        fake, _ = fake_http_factory([
            ("recruitingCEJobRequisitionDetails", details),
            ("recruitingCEJobRequisitions", lambda m, u, b: {"items": [{"requisitionList": self.reqs}]}),
            ("broken.wd1", ConnectionError("site down")),
            ("api.github.com", lambda m, u, b: issues.append(b) or {}),
            ("ntfy.sh", lambda m, u, b: pushes.append(b) or {}),
        ])
        env = {"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "kit/arun-job-search", "NTFY_TOPIC": "arun-jobs",
               "TRACKER_URL": "https://script.google.com/macros/s/abc/exec", "TRACKER_KEY": "s3cret"}
        with mock.patch.object(monitor, "http", fake), mock.patch.dict("os.environ", env):
            code = monitor.run(self.cfg, self.seen, test_push=test_push)
        return code, issues, pushes

    def test_full_flow(self):
        # First run: baseline issue, no phone pushes, old job skipped.
        code, issues, pushes = self._run()
        self.assertEqual(code, 0)  # one broken site doesn't fail the run
        self.assertEqual(len(issues), 1)
        self.assertIn("set up", issues[0]["title"])
        self.assertIn("Software Engineer III", issues[0]["body"])
        self.assertNotIn("Software Engineer II (.NET)", issues[0]["body"])  # posted 10 days ago
        self.assertEqual(pushes, [])
        seen = json.loads(self.seen.read_text())
        self.assertEqual(seen["JPMorgan Chase|101"]["skipped"], "posted 10 days ago")

        # Nothing new: nothing sent.
        self.assertEqual(self._run()[1:], ([], []))

        # A repost of job 100 under a new ID, plus a genuinely new job.
        self.reqs += [
            {"Id": "102", "Title": "Software Engineer III", "PostedDate": days_ago(0), "PrimaryLocation": "London"},
            {"Id": "103", "Title": "Full Stack Software Engineer", "PostedDate": days_ago(0), "PrimaryLocation": "London"},
        ]
        code, issues, pushes = self._run()
        self.assertEqual(len(issues), 1)
        self.assertIn("1 new job", issues[0]["title"])
        self.assertIn("Full Stack Software Engineer", issues[0]["body"])
        self.assertEqual(json.loads(self.seen.read_text())["JPMorgan Chase|102"]["skipped"],
                         "repost of a job already reported")

        self.assertEqual(len(pushes), 1)
        p = pushes[0]
        self.assertEqual(p["title"], "Strong fit: Full Stack Software Engineer")
        self.assertEqual(p["topic"], "arun-jobs")
        view, applied = p["actions"]
        self.assertEqual(view["action"], "view")
        self.assertEqual(applied["action"], "http")
        self.assertEqual(applied["url"], "https://script.google.com/macros/s/abc/exec")
        body = json.loads(applied["body"])
        self.assertEqual(body["key"], "s3cret")
        self.assertEqual(body["company"], "JPMorgan Chase")
        self.assertEqual(body["sector"], "Banking")
        self.assertEqual(body["fit"], "Strong")
        self.assertEqual(body["posted"], days_ago(0))
        self.assertIn("Kafka", body["add"])
        self.assertIn("C#", body["have"])
        self.assertEqual(body["years"], "2+")

    def test_test_push_sends_without_saving(self):
        self._run()                       # baseline
        before = self.seen.read_text()
        code, issues, pushes = self._run(test_push=True)
        self.assertEqual(issues, [])
        self.assertEqual(len(pushes), 1)  # job 100 again (101 is too old)
        self.assertEqual(self.seen.read_text(), before)


class ConfigTests(unittest.TestCase):
    def test_every_company_has_a_known_type(self):
        for c in CFG["companies"]:
            self.assertIn(c["type"], monitor.FETCHERS, c["name"])

    def test_tracker_script_maps_every_field_the_monitor_sends(self):
        gs = (ROOT / "apps-script" / "Tracker.gs").read_text()
        payload = monitor.tracker_payload(monitor.Job("A", "1", "T", ["London"], "u", age_days=0), "k")
        for field in payload:
            if field != "key":
                self.assertIn(f"'{field}'", gs, field)


if __name__ == "__main__":
    unittest.main()

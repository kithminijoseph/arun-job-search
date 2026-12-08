"""Tests using response shapes captured from the live sites (Dec 2026)."""
import json
import sys
import tempfile
import tomllib
import unittest
import urllib.error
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
        head = text[:text.index("\n[[companies]]\n")]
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
        view, applied, pay = p["actions"]
        self.assertIn("levels.fyi/companies/jpmorgan-chase/", pay["url"])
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


class WordingTests(unittest.TestCase):
    """Phrasings taken from real UK job ads."""

    def test_years_phrasings(self):
        cases = {
            "3+ years' experience with C#": 3, "Minimum of 3 years commercial experience": 3,
            "At least three years of professional software development": 3, "three (3) years experience": 3,
            "2-4 years experience building web apps": 2, "Experience: 4+ yrs": 4,
            "experience of at least 5 years in .NET": 5, "5 or more years developing software": 5,
            "We have been trading for 15 years.": None, "Over 10 years in business, great culture": None,
        }
        for text, want in cases.items():
            self.assertEqual(monitor.years_asked(text), want, text)

    def test_salary_phrasings(self):
        cases = {
            "Salary: £50,000 - £65,000 + bonus": (50000, 65000), "£55k-£70k": (55000, 70000),
            "up to £60K plus benefits": (60000, 60000), "£45,000 to 52,000": (45000, 52000),
            "Day rate £550 per day": (None, None), "£2,000 learning budget, £500/day contract": (None, None),
            "Competitive salary": (None, None), "£48k per annum": (48000, 48000),
        }
        for text, want in cases.items():
            self.assertEqual(monitor.salary_from_text(text), want, text)

    def test_visa_wording(self):
        no = ["Unfortunately we are unable to offer visa sponsorship for this role.",
              "We cannot sponsor visas.", "Sponsorship is not available for this position.",
              "Applicants must have the right to work in the UK without the need for sponsorship.",
              "Candidates must not require sponsorship now or in the future.",
              "No sponsorship available.", "We are not in a position to provide sponsorship.",
              "You must be eligible for SC clearance."]
        yes = ["Visa sponsorship is available for the right candidate.",
               "We can offer visa sponsorship.", "We are a licensed sponsor."]
        for t in no:
            self.assertEqual(monitor.visa_wording(t), "no", t)
        for t in yes:
            self.assertEqual(monitor.visa_wording(t), "yes", t)
        self.assertEqual(monitor.visa_wording("You must have the right to work in the UK."), "rtw")
        self.assertEqual(monitor.visa_wording("A friendly team building payments software."), "")

    def test_more_title_cases(self):
        keep = ["Mid-Level .NET Developer", "C# Developer", "Backend Engineer (C#)", "Full-Stack Developer (React/.NET)",
                "Software Development Engineer", "Software Engineer 2", "Application Developer - C#", "Platform Engineer"]
        drop = ["Junior C# Developer", ".NET Developer - 6 Month Contract", "Salesforce Developer", "Data Engineer",
                "DevOps Engineer", "Senior .NET Tech Lead", "BI Developer", "Test Engineer", "Mobile Developer (Flutter)",
                "Software Engineer - Unity Games", "PHP Developer", "Graduate Software Engineer"]
        self.assertEqual([t for t in keep if not WANTED(t)], [])
        self.assertEqual([t for t in drop if WANTED(t)], [])
        # Words that merely contain a stack name are fine.
        self.assertTrue(WANTED("Software Engineer - Trust & Safety"))
        self.assertTrue(WANTED("Software Engineer, Community"))
        self.assertTrue(WANTED("Software Engineer - Scalable Platforms"))


REGISTER_ROWS = ["Barclays Bank PLC", "J.P. Morgan Securities plc", "Just Eat.co.uk Ltd",
                 "Acme Widgets Ltd T/A Brightside Software", "Hays Specialist Recruitment Limited",
                 "Monzo Bank Limited", "Wise Payments Limited"]


class SponsorTests(unittest.TestCase):
    def test_register_matching(self):
        reg = monitor.SponsorRegister({"JET": "Just Eat"}, rows=REGISTER_ROWS)
        self.assertTrue(reg.check("Barclays"))              # prefix of "Barclays Bank"
        self.assertTrue(reg.check("J.P. Morgan"))
        self.assertTrue(reg.check("JP Morgan Securities"))
        self.assertTrue(reg.check("Brightside Software Ltd"))  # trading name
        self.assertTrue(reg.check("JET"))                   # alias
        self.assertTrue(reg.check("Monzo"))
        self.assertFalse(reg.check("Tiny Startup Ltd"))
        self.assertFalse(reg.check("Unknown employer"))

    def test_register_unavailable_returns_none(self):
        reg = monitor.SponsorRegister()
        with mock.patch.object(monitor, "http", side_effect=ConnectionError("down")):
            self.assertIsNone(reg.check("Barclays"))

    def test_agency_names(self):
        pats = CFG["visa"]["agency_patterns"]
        for name in ["Hays Technology", "Harnham", "Opus Recruitment Solutions", "Burns Sheehan", "La Fosse Associates"]:
            self.assertTrue(monitor.is_agency(name, pats), name)
        for name in ["Monzo Bank", "Barclays", "Ocado Technology", "Deliveroo"]:
            self.assertFalse(monitor.is_agency(name, pats), name)


class BoardRunTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cfg = self.dir / "config.toml"
        self.seen = self.dir / "seen.json"
        text = (ROOT / "config.toml").read_text()
        head = text[:text.index("\n[[companies]]\n")]
        self.cfg.write_text(head + """
[[boards]]
name = "Adzuna"
type = "adzuna"
every_hours = 3

[[boards]]
name = "Reed"
type = "reed"
every_hours = 3
""")
        # Seed seen.json so this isn't a first run (first runs don't push to the phone).
        self.seen.write_text(json.dumps({"Old|1": {"title": "Old job", "first_seen": "2026-12-01T00:00:00+00:00"}}))
        long_net = NET_DESC + " " + ("We build payment platforms used by millions. " * 20)
        self.adzuna = {"results": [
            {"id": 1, "title": "<strong>.NET</strong> Developer", "company": {"display_name": "Monzo"},
             "location": {"display_name": "London"}, "created": days_ago(0) + "T09:00:00Z",
             "description": "C# .NET React Azure SQL Server", "redirect_url": "https://adzuna/1",
             "salary_min": 60000, "salary_max": 75000, "salary_is_predicted": "0"},
            {"id": 2, "title": "C# Developer", "company": {"display_name": "Hays Technology"},
             "location": {"display_name": "London"}, "created": days_ago(0), "description": "C#", "redirect_url": "u2"},
            {"id": 3, "title": "C# Developer", "company": {"display_name": "Tiny Startup Ltd"},
             "location": {"display_name": "London"}, "created": days_ago(0), "description": "C# .NET", "redirect_url": "u3"},
            {"id": 4, "title": ".NET Developer", "company": {"display_name": "Barclays"},
             "location": {"display_name": "London"}, "created": days_ago(1), "description": "C# .NET",
             "redirect_url": "u4", "salary_min": 40000, "salary_max": 45000, "salary_is_predicted": "0"},
            {"id": 5, "title": "Full Stack Developer", "company": {"display_name": "Wise Payments"},
             "location": {"display_name": "London"}, "created": days_ago(0), "description": "C# .NET React",
             "redirect_url": "u5", "salary_min": 41000, "salary_max": 41000, "salary_is_predicted": "1"},
        ]}
        self.reed = {"results": [
            {"jobId": 77, "employerName": "Barclays Bank PLC", "jobTitle": "C# Software Engineer", "locationName": "London",
             "date": (monitor.today()).strftime("%d/%m/%Y"), "jobDescription": "C# role...", "jobUrl": "https://reed/77"},
            {"jobId": 78, "employerName": "Monzo", "jobTitle": "Software Engineer (.NET)", "locationName": "London",
             "date": (monitor.today()).strftime("%d/%m/%Y"), "jobDescription": "short", "jobUrl": "https://reed/78"},
        ]}
        self.reed_details = {
            "77": {"jobDescription": long_net + " Salary £55,000 - £65,000."},
            "78": {"jobDescription": long_net + " Unfortunately we are unable to offer visa sponsorship."},
        }

    def _run(self, env_extra=None):
        pushes, calls = [], []

        def route(method, url, body=None, headers=None):
            calls.append(url)
            if "api.adzuna.com" in url:
                return self.adzuna if "what=.NET" in url else {"results": []}
            if "reed.co.uk/api/1.0/jobs/" in url:
                return self.reed_details[url.rsplit("/", 1)[1]]
            if "reed.co.uk/api/1.0/search" in url:
                assert headers["Authorization"].startswith("Basic ")
                return self.reed if "keywords=.NET" in url else {"results": []}
            if "ntfy.sh" in url:
                pushes.append(body)
                return {}
            if "api.github.com" in url:
                return {}
            raise AssertionError(url)
        env = {"ADZUNA_APP_ID": "a", "ADZUNA_APP_KEY": "b", "REED_API_KEY": "r", "NTFY_TOPIC": "t",
               "GITHUB_TOKEN": "x", "GITHUB_REPOSITORY": "k/r", **(env_extra or {})}
        reg = monitor.SponsorRegister(CFG["visa"].get("sponsor_aliases"), rows=REGISTER_ROWS)
        with mock.patch.object(monitor, "http", route), mock.patch.dict("os.environ", env, clear=True):
            code = monitor.run(self.cfg, self.seen, register=reg)
        return code, pushes, calls

    def test_board_filters(self):
        code, pushes, calls = self._run()
        self.assertEqual(code, 0)
        seen = json.loads(self.seen.read_text())
        reasons = {k: v.get("skipped") for k, v in seen.items() if not k.startswith("_")}
        self.assertEqual(reasons["Hays Technology|adzuna-2"], "posted by a recruitment agency, employer hidden")
        self.assertEqual(reasons["Tiny Startup Ltd|adzuna-3"], "employer not on the Skilled Worker sponsor register")
        self.assertEqual(reasons["Barclays|adzuna-4"], "pays up to £45,000")
        self.assertEqual(reasons["Monzo|reed-78"], "ad says no visa sponsorship")
        self.assertIsNone(reasons["Monzo|adzuna-1"])
        self.assertIsNone(reasons["Barclays Bank PLC|reed-77"])
        self.assertIsNone(reasons["Wise Payments|adzuna-5"])          # an estimate below £50k doesn't rule it out
        titles = [p["title"] for p in pushes]
        self.assertIn("Strong fit: C# Software Engineer", titles)       # full Reed ad, salary read from the text
        reed77 = next(p for p in pushes if p["title"].endswith("C# Software Engineer"))
        self.assertIn("£55k–£65k", reed77["message"])
        self.assertIn("licensed visa sponsor", reed77["message"])
        monzo = next(p for p in pushes if ".NET Developer" in p["title"])
        self.assertIn("£60k–£75k", monzo["message"])
        self.assertIn("snippet", monzo["message"])
        self.assertIn("Adzuna", seen["_meta"]["boards"])

        # Straight away again: boards aren't due, so no API calls are made.
        _, pushes2, calls2 = self._run()
        self.assertFalse(any("adzuna" in c or "reed.co.uk" in c for c in calls2))
        self.assertEqual(pushes2, [])

    def test_boards_without_keys_are_skipped_not_failed(self):
        code, pushes, calls = self._run({"ADZUNA_APP_ID": "", "REED_API_KEY": ""})
        self.assertEqual(code, 0)
        self.assertFalse(any("adzuna" in c or "reed.co.uk" in c for c in calls))


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        monitor.DISCOVERED.clear()

    def test_workday_site_found_from_redirect(self):
        tried = []

        def fake_final(url):
            tried.append(url)
            if "hsbc.wd3." in url:
                raise urllib.error.URLError("no such host")
            return "https://hsbc.wd5.myworkdayjobs.com/en-US/external"
        fake, calls = fake_http_factory([("hsbc.wd5.myworkdayjobs.com/wday/cxs/hsbc/external/jobs", {"total": 5})])
        with mock.patch.object(monitor, "final_url", fake_final), mock.patch.object(monitor, "http", fake):
            host, site = monitor.workday_discover({"name": "HSBC", "tenant": "hsbc"})
        self.assertEqual((host, site), ("hsbc.wd5.myworkdayjobs.com", "external"))
        self.assertEqual(monitor.DISCOVERED["HSBC"]["site"], "external")
        with mock.patch.object(monitor, "final_url", side_effect=AssertionError("should use the cache")):
            self.assertEqual(monitor.workday_discover({"name": "HSBC", "tenant": "hsbc"})[1], "external")

    def test_auto_tries_each_board(self):
        err404 = urllib.error.HTTPError("u", 404, "nf", {}, None)
        fake, calls = fake_http_factory([
            ("boards-api.greenhouse.io", err404),
            ("api.lever.co", [{"id": "a1", "text": "Software Engineer (.NET)", "categories": {"location": "London"},
                               "hostedUrl": "https://jobs.lever.co/x/a1", "createdAt": 1764979200000,
                               "descriptionPlain": "C#"}]),
        ])
        with mock.patch.object(monitor, "http", fake):
            jobs = monitor.fetch_auto({"name": "Acme", "slug": "acme"}, FILTERS, WANTED)
        self.assertEqual([j.title for j in jobs], ["Software Engineer (.NET)"])
        self.assertEqual(monitor.DISCOVERED["Acme"], {"type": "lever", "board": "acme"})

    def test_amazon(self):
        data = {"jobs": [{"id_icims": "123", "title": "Software Development Engineer", "normalized_location": "London, GBR",
                          "posted_date": "December 4, 2026", "job_path": "/en/jobs/123/sde",
                          "description": "Java or C#", "basic_qualifications": "3+ years experience"}]}
        fake, calls = fake_http_factory([("amazon.jobs", data)])
        with mock.patch.object(monitor, "http", fake):
            jobs = monitor.fetch_amazon({"name": "Amazon"}, FILTERS, WANTED)
        self.assertEqual(jobs[0].url, "https://www.amazon.jobs/en/jobs/123/sde")
        self.assertEqual(jobs[0].posted, "2026-12-04")

    def test_pay_estimate(self):
        monitor.PAY_CACHE.clear()
        results = {"results": [{"salary_min": n, "salary_max": n + 10000} for n in (50000, 55000, 60000, 65000, 70000)]}
        fake, calls = fake_http_factory([("api.adzuna.com", results)])
        job = monitor.Job("Barclays", "1", "Software Engineer (.NET)", ["London"], "u")
        with mock.patch.object(monitor, "http", fake), mock.patch.dict("os.environ", {"ADZUNA_APP_ID": "a", "ADZUNA_APP_KEY": "b"}):
            monitor.estimate_pay(job)
            again = monitor.Job("Barclays", "2", "C# Developer", ["London"], "u")
            monitor.estimate_pay(again)
        self.assertTrue(job.salary_est)
        self.assertEqual((job.salary_min, job.salary_max), (60000, 70000))
        self.assertEqual(len(calls), 1)        # second job reused the cached figure
        self.assertIn("company=Barclays", calls[0][1])


class LevelTests(unittest.TestCase):
    PROFILE = CFG["profile"]

    def job(self, title, desc):
        return monitor.Job("Acme", "1", title, ["London"], "u", description=desc)

    def test_mid_level_kept_and_marked(self):
        j = self.job("Software Engineer II", NET_DESC + " 2+ years of experience.")
        self.assertIsNone(monitor.evaluate(j, self.PROFILE))
        self.assertEqual(j.level, "mid")
        self.assertIn("pitched at his level", j.why)

    def test_senior_needs_strong_match(self):
        weak = self.job("Senior Software Engineer", "We use Go and Kubernetes. " * 40)
        self.assertEqual(monitor.evaluate(weak, self.PROFILE), "senior role without a strong C#/.NET match")
        strong = self.job("Senior .NET Engineer", NET_DESC)
        self.assertIsNone(monitor.evaluate(strong, self.PROFILE))
        self.assertEqual(strong.level, "senior")
        too_many = self.job("Senior .NET Engineer", NET_DESC.replace("2+ years", "5+ years"))
        self.assertEqual(monitor.evaluate(too_many, self.PROFILE), "asks 5+ years")

    def test_phone_order_caps_seniors(self):
        mk = lambda t, lvl: monitor.Job("A", t, t, [], "u", level=lvl)
        alerts = [mk("s1", "senior"), mk("s2", "senior"), mk("m1", "mid"), mk("m2", "mid"), mk("s3", "senior")]
        order = monitor.phone_order(alerts, 3, 1)
        self.assertEqual([j.title for j in order[:3]], ["m1", "m2", "s1"])
        only_seniors = monitor.phone_order([mk("s1", "senior"), mk("s2", "senior")], 3, 1)
        self.assertEqual(len(only_seniors), 2)   # filled with seniors when there are no mid-level roles


class WatchlistTests(unittest.TestCase):
    def test_build(self):
        import build_watchlist
        reg = Path(tempfile.mkdtemp())
        for ats, rows in {
            "greenhouse": [{"ats": "greenhouse", "board": "acmebank", "name": "Acme Bank"},
                           {"ats": "greenhouse", "board": "tinyco", "name": "Tiny Startup Ltd"},
                           {"ats": "greenhouse", "board": "bigshop", "name": "Big Shop"}],
            "ashby": [{"ats": "ashby", "board": "carehome", "name": "Sunny Care Homes"},
                      {"ats": "ashby", "board": "wise2", "name": "Wise Payments"},
                      {"ats": "ashby", "board": "notsponsor", "name": "Unlicensed Tech"}],
        }.items():
            (reg / ats).mkdir()
            (reg / ats / "a.ndjson").write_text("\n".join(json.dumps(r) for r in rows))

        def gh_jobs(n_eng, n_other, london_sw):
            jobs = [{"id": i, "title": "Software Engineer", "location": {"name": "London" if i < london_sw else "Berlin"}}
                    for i in range(n_eng)]
            jobs += [{"id": 100 + i, "title": "Store Assistant", "location": {"name": "London"}} for i in range(n_other)]
            return {"jobs": jobs}
        boards = {"greenhouse.io/v1/boards/acmebank": gh_jobs(30, 5, 4),
                  "greenhouse.io/v1/boards/tinyco": gh_jobs(3, 0, 1),
                  "greenhouse.io/v1/boards/bigshop": gh_jobs(2, 60, 2),
                  "ashbyhq.com/posting-api/job-board/wise2": {"jobs": [
                      {"id": str(i), "title": "Backend Engineer", "location": "London", "jobUrl": "u",
                       "publishedAt": "2026-12-01T00:00:00Z", "descriptionPlain": ""} for i in range(25)]}}

        def fake_http(method, url, body=None, headers=None):
            for k, v in boards.items():
                if k in url:
                    return v
            raise AssertionError(url)
        register = monitor.SponsorRegister(rows=["Acme Bank Limited", "Tiny Startup Ltd", "Big Shop Plc",
                                                 "Sunny Care Homes Ltd", "Wise Payments Limited"])
        with mock.patch.object(monitor, "http", fake_http):
            kept, log = build_watchlist.build(str(reg), ROOT / "config.toml", register=register, workers=2)
        names = sorted(p["name"] for p in kept)
        self.assertEqual(names, ["Acme Bank", "Wise Payments"])   # small, non-tech, care and unlicensed ones dropped
        self.assertTrue(any("too small" in l for l in log))

    def test_watchlist_companies_are_added_once(self):
        d = Path(tempfile.mkdtemp())
        (d / "config.toml").write_text('[filters]\nsearch_terms=[]\n[[companies]]\nname = "Monzo"\ntype = "greenhouse"\nboard = "monzo"\n')
        (d / "watchlist.json").write_text(json.dumps({"companies": [
            {"name": "Monzo Bank", "type": "greenhouse", "board": "monzo"},
            {"name": "Acme Fintech", "type": "ashby", "board": "acme"}]}))
        cfg = monitor.load_config(d / "config.toml")
        self.assertEqual([c["name"] for c in cfg["companies"]], ["Monzo", "Acme Fintech"])

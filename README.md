# Job alerts

Looks for new software engineer / full-stack roles in London that fit Arun (about 3 years' experience,
C#/.NET, on a Skilled Worker visa), and pushes the best ones to his phone. Tapping
**✅ Applied: add to tracker** on a notification adds the job to his Google Sheet tracker.

Two kinds of source:
- **Company careers sites**: about 120 London employers that hire software engineers (banks, asset managers, insurers,
  big tech, fintechs, consultancies), read directly from their Workday, Oracle, Greenhouse, Lever, Ashby,
  SmartRecruiters or Amazon jobs feeds. For most only the company's Workday or board name is given; the exact feed is
  found on the first run and remembered.
- **Job boards** (Adzuna and Reed), which cover every employer around London. Each needs a free API key.

**Schedule (UK time in winter):** every 30 minutes on weekdays 07:00–19:00, when most jobs are posted, and every 3 hours
the rest of the time. The job boards are checked every 3 hours to stay within their free limits.

## What happens each run

1. Every company's careers site is searched (.NET, C#, Software Engineer, Software Developer, Full Stack).
2. Jobs are kept only if they're in London, posted in the last 3 days, not too junior or too senior
   (no lead, senior lead, quant or SVP roles), not contract roles, and not asking for more than 4 years.
3. **Visa checks:**
   - Ads that say there's no sponsorship ("unable to offer sponsorship", "without the need for sponsorship",
     SC clearance and so on) are skipped.
   - Ads whose stated pay tops out below **£50,000** (`min_salary`) are skipped. Ads with no pay listed are kept.
   - Job-board ads must be from an employer on the **Home Office register of licensed Skilled Worker sponsors**
     (downloaded from gov.uk when needed). Recruitment-agency ads are skipped, because the real employer is hidden.
4. Each new job's description is read and scored against Arun's skills:
   - **Strong:** asks for C#/.NET, matches 4+ of his skills, and isn't a step up in level
   - **Possible:** asks for C#/.NET but is senior-titled or a thinner match, or matches 4+ skills without C#/.NET
   - Stretch and Weak fits aren't reported (change `min_fit` in `config.toml`).
5. A job is only ever reported once. A **repost** (same company and title under a new job ID, or the same job on a board) counts as already reported.
6. New matches go into a GitHub issue (all of them), and the **top 5** go to the phone via ntfy, each with:
   fit, why, pay, sponsorship, location, posting date, what to add to the CV, and two buttons: **Open job** and **✅ Applied: add to tracker**.

## Setup

### 1. Phone notifications (ntfy)
Install the free **ntfy** app and subscribe to a hard-to-guess topic, e.g. `arun-jobs-7f3k2`.

### 2. Tracker connection (Google Apps Script)
1. Open Arun's Job Tracker → **Extensions → Apps Script**. Delete what's there, paste in `apps-script/Tracker.gs`, save.
2. **Project Settings (gear) → Script properties → Add**: name `TRACKER_KEY`, value = any long random password.
3. **Deploy → New deployment →** type **Web app**, Execute as **Me**, Who has access **Anyone** → Deploy.
   Google asks you to authorise the script the first time; it only touches this spreadsheet.
4. Copy the **Web app URL**. Opening it in a browser should say "Job tracker endpoint is running."

### 3. GitHub secrets
Repo → Settings → Secrets and variables → Actions → New repository secret, three times:

| Name | Value |
|---|---|
| `NTFY_TOPIC` | the ntfy topic from step 1 |
| `TRACKER_URL` | the web app URL from step 2 |
| `TRACKER_KEY` | the same password as the Apps Script property |

Optional, for the job boards (both free; skip either and that board is just left out):

| Name | Where to get it |
|---|---|
| `ADZUNA_APP_ID` and `ADZUNA_APP_KEY` | sign up at developer.adzuna.com → the dashboard shows both |
| `REED_API_KEY` | sign up at reed.co.uk/developers/jobseeker → the key is emailed / shown |

Also: Settings → Actions → General → Workflow permissions → **Read and write permissions**.

### 4. Try it
Actions → **Job alerts → Run workflow**, tick **Test: push the current best matches**, Run.
Arun's phone should get the current top matches within a minute or two; tapping ✅ adds a row to the tracker.
A test run saves nothing, so the same jobs can still be reported for real later.

## Mid-level first
Arun has about 3 years' experience, so mid-level roles come first. Senior roles (Senior, Sr, VP) are only
reported when they're a strong C#/.NET match and don't ask for more than 4 years, and at most one senior role
is pushed to the phone per check (`max_senior_on_phone`). Change these in `[profile]` and `[notify]`.

## The watchlist: every well-paying tech and fintech sponsor
Every Monday, **Build watchlist** (`build_watchlist.py`) adds employers on top of the hand-picked ones in
`config.toml`. It takes career-ops' employer registry (about 49,000 companies matched to their careers feeds)
and keeps only companies that:
1. hold a Skilled Worker sponsor licence (gov.uk register),
2. aren't in an unrelated sector by name (care, schools, councils, law firms, recruitment agencies and so on),
3. have at least 20 open roles (small firms rarely pay enough for a visa),
4. are mainly tech (at least a quarter of roles are engineering/tech), and
5. are hiring software engineers in London right now.

The result is `watchlist.json`, with the numbers behind each choice in `watchlist-report.md`. Tune it in the
`[watchlist]` section of `config.toml`. To build it straight away: Actions → Build watchlist → Run workflow.
Only Greenhouse, Lever and Ashby employers are added automatically; Workday employers rate-limit heavy use,
so those stay hand-picked in `config.toml`.

Company data: career-ops employer registry, https://github.com/career-ops-hq/career-ops (employers/boards),
licensed CC BY 4.0.

## Phone alerts for more than one person
Everyone who subscribes to the same topic in the ntfy app gets the same alerts. Arun and anyone helping him can all
subscribe, and either person's ✅ tap adds the job to the tracker once (the script ignores a second tap).

## Checking which careers sites work
Actions → Job alerts → Run workflow → tick **Check every careers site** → Run. It tries every company once and
writes `company-check.md` with what worked. Fix or remove the failed ones in `config.toml`.

## Pay when the ad doesn't say
Most ads don't list pay. For those, the alert shows what similar London roles at that employer pay, from Adzuna's
salary data (needs the Adzuna keys), marked "(estimate)". If even that tops out under `estimate_skip_below`, the job
is skipped. Each alert also has a **💷 Pay (levels.fyi)** button to check the company's real pay bands by level.
LinkedIn, Indeed, Glassdoor and levels.fyi don't offer a free feed for this, so they aren't read automatically.

## Changing what it looks for
All in `config.toml`: search terms, title filters, locations, `max_age_days`, how many go to the phone
(`phone_top`), the lowest fit reported (`min_fit`), Arun's skills, and the "could add" skills.

## Good to know
- Scheduled runs can start a few minutes late, and GitHub pauses schedules on repositories with no activity for 60 days.
- A broken or changed site is skipped for that run; the others still run.
- The ntfy topic works like a password: anyone who knows it can read the alerts and their buttons. Keep it hard to guess.
- Job-board ads are often only a snippet, so those fits are judged mostly on the title; Reed ads are read in full.
- Employer names on job boards don't always match the sponsor register exactly. A company with a different
  registered name can be missed: add it under `[visa.sponsor_aliases]`.
- Most banks don't list pay, so the £50k check can't rule those out; check the offer.
- Repost matching is by company and title, so a genuinely new role with exactly the same title as one already reported is skipped too.
- Test locally without sending anything: `python monitor.py --dry-run`. Tests: `python -m unittest discover -s tests`.

# Job alerts

Checks company careers sites every 15 minutes for new software engineer / full-stack roles in London
that fit Arun (about 3 years' experience, C#/.NET), and pushes the best ones to his phone. Tapping
**✅ Applied: add to tracker** on a notification adds the job to his Google Sheet tracker.

Watching: **JPMorgan Chase, BNY, LSEG, Lloyds Banking Group, Barclays, Just Eat Takeaway.**

## What happens each run

1. Every company's careers site is searched (.NET, C#, Software Engineer, Software Developer, Full Stack).
2. Jobs are kept only if they're in London, posted in the last 3 days, not too junior or too senior
   (no lead, senior lead, quant or SVP roles), and not asking for more than 4 years.
3. Each new job's description is read and scored against Arun's skills:
   - **Strong:** asks for C#/.NET, matches 4+ of his skills, and isn't a step up in level
   - **Possible:** asks for C#/.NET but is senior-titled or a thinner match, or matches 4+ skills without C#/.NET
   - Stretch and Weak fits aren't reported (change `min_fit` in `config.toml`).
4. A job is only ever reported once, and a **repost** (same company and title under a new job ID) counts as already reported.
5. New matches go into a GitHub issue (all of them), and the **top 5** go to the phone via ntfy, each with:
   fit, why, location, posting date, what to add to the CV, and two buttons: **Open job** and **✅ Applied: add to tracker**.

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

Also: Settings → Actions → General → Workflow permissions → **Read and write permissions**.

### 4. Try it
Actions → **Job alerts → Run workflow**, tick **Test: push the current best matches**, Run.
Arun's phone should get the current top matches within a minute or two; tapping ✅ adds a row to the tracker.
A test run saves nothing, so the same jobs can still be reported for real later.

## Changing what it looks for
All in `config.toml`: search terms, title filters, locations, `max_age_days`, how many go to the phone
(`phone_top`), the lowest fit reported (`min_fit`), Arun's skills, and the "could add" skills.

## Good to know
- Scheduled runs can start a few minutes late, and GitHub pauses schedules on repositories with no activity for 60 days.
- A broken or changed site is skipped for that run; the others still run.
- The ntfy topic works like a password: anyone who knows it can read the alerts and their buttons. Keep it hard to guess.
- Repost matching is by company and title, so a genuinely new role with exactly the same title as one already reported is skipped too.
- Test locally without sending anything: `python monitor.py --dry-run`. Tests: `python -m unittest discover -s tests`.

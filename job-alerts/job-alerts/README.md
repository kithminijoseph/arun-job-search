# Job alerts

Checks company careers sites every 30 minutes and tells you when a matching job is posted.
It runs free on GitHub Actions. There's no server to keep running, and it costs nothing.

Currently set up for Arun: .NET / C# / software engineer roles in London at
**JPMorgan Chase, BNY, LSEG, Lloyds Banking Group, Barclays and Just Eat Takeaway**.

## How you get alerted

- **GitHub issue (on by default):** each batch of new jobs opens an issue in this repo,
  with links straight to the application pages. GitHub emails you about it, and the
  GitHub mobile app sends a push notification.
- **Phone push (optional, instant):** install the free **ntfy** app (iOS/Android),
  subscribe to a hard-to-guess topic name such as `arun-jobs-7f3k2`, and add that name as a
  repository secret called `NTFY_TOPIC` (see step 3). Each new job then arrives as a tappable notification.

The **first run** opens one issue listing every matching job that's open right now.
After that, you only hear about jobs that are new.

## Setup (about 5 minutes)

1. **Create a private repository** on GitHub (for example `job-alerts`) and upload every file
   in this folder, including the hidden `.github` folder. A private repo keeps your search to yourself;
   the free plan includes 2,000 Actions minutes a month, and checking every 30 minutes uses about 1,500.
2. **Allow the workflow to write:** repo → Settings → Actions → General → Workflow permissions →
   choose **Read and write permissions** → Save.
3. **(Optional) phone push:** repo → Settings → Secrets and variables → Actions → New repository secret →
   name `NTFY_TOPIC`, value = the topic you subscribed to in the ntfy app.
4. **Run it once now:** repo → Actions → Job alerts → **Run workflow**. Within a minute or two you'll see the
   first issue listing the jobs open right now. After that it runs on its own.

To make sure Arun gets the GitHub alerts too, add him as a collaborator on the repo,
or have him subscribe to the same ntfy topic on his phone.

## Changing what it looks for

Everything is in `config.toml`:

- `title_include` / `title_exclude`: which job titles count (Java-only, graduate, manager and director roles are skipped).
- `locations`: places that count as a match. Workday sites often show office names rather than cities,
  which is why JET's London office "Fleet Place" is listed.
- `companies`: add or remove employers. The file explains how to find the details for Workday,
  Greenhouse, Lever, Ashby and SmartRecruiters sites.

Edit the file on GitHub and commit; the next run picks it up.

## Good to know

- **Scheduled runs can be late.** GitHub sometimes starts them a few minutes after the scheduled time, and
  pauses schedules on repositories with no activity for 60 days. If that happens, Actions shows a
  banner with a button to turn it back on.
- **If a site changes or goes down,** that company is skipped for that run and the others still run.
  The error shows in the Actions log.
- **BNY:** its site number is looked up automatically. If BNY never shows any results, open BNY's job search,
  copy the `CX_…` number from the address bar into `site_number` in `config.toml`.
- **Test without sending anything:** `python monitor.py --dry-run` prints what it would alert on and doesn't save or notify.
- **Tests:** `python -m unittest discover -s tests`

It only reads public job listings, the same data the careers pages show, about once every
30 minutes per site. It never applies for anything.

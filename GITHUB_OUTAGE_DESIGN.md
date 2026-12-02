# GitHub Outages — Design Note

**Status (2026-12-02):** design only, awaiting the maintainer's approval. No
code until it is approved. The two recommendations below were chosen by the
maintainer on 2026-12-02 ("go with your recommendations").

## Why

On 2026-12-02 GitHub had an incident named "Incident with Webhooks and Actions"
(githubstatus id `121bhnw0ptrb`, opened 16:26 UTC). During it, GitHub did not
start the workflows that new issues should start:

- Instances #399 (16:47) and #400 (18:39) were opened by the portal. No workflow
  started for either within 10 minutes, so the portal marked both requests
  failed, emailed the admins ("no result from the request handler (last state:
  waiting)") and showed the member "Something went wrong".
- GitHub started the request handler for #399 late (17:23) and it validated the
  request (17:24). The portal had already given up, so nobody posted `/create`.
  The member had a validated request and no instance until the maintainer posted
  `/create` by hand (19:18).
- The member of #400 pressed Create again at 18:51 (#401). Nothing started for
  #401 within 10 minutes either. GitHub then acted on it late (first label
  19:08), and the request handler **rejected** it (19:13): the member already
  had another open request. So a late handler run does not always validate.
- Commands on existing issues (`/delete_instance` on #397) still started, about
  70 seconds late.

Two gaps showed:

1. **The record.** The harvester makes incidents only from workflow runs that
   failed. A workflow that GitHub never started has no run, so it is not an
   incident. The only trace is the portal's `request-failed` audit row, which
   the harvester copies as one line in `portal/<day>.jsonl`. The `github.*`
   signatures (`github.api_5xx`, `github.command_dropped`) never see it.
2. **The members.** The maintainer posted a banner by hand (Announcements
   discussion #402, label `portal-banner`). A banner reaches the portal only
   through GitHub: the runner reads the discussions from GitHub's API every 2
   minutes and pushes the list to the portal. When that read fails, the runner
   pushes nothing. A GitHub outage can therefore block the banner that explains
   it.

## Decisions (maintainer, 2026-12-02)

1. **What raises the banner:** GitHub's own status page only. Our own signal
   (requests whose workflow never started) is **recorded only**. It does not
   show a banner or send an email until it has a baseline and the maintainer
   decides (the "baseline before judgment" rule).
2. **Which GitHub components count:** `Actions`, `Webhooks`, `Issues`,
   `API Requests`. Every other component (Copilot, Pages, Packages, Codespaces,
   and so on) is ignored.

## Actors

Every actor that touches the new data, and what each one does:

| Actor                                            | Reads                                                                              | Writes                                                               |
| ------------------------------------------------ | ---------------------------------------------------------------------------------- | -------------------------------------------------------------------- |
| githubstatus.com (outside us)                    | —                                                                                  | its `incidents/unresolved.json` feed                                 |
| Portal root worker (`admin/worker.py`)           | the feed, every 2 minutes                                                          | the new `github_status` table; audit rows; admin emails              |
| Portal web app (`app/main.py`)                   | `github_status` (through `db.active_messages`)                                     | nothing new                                                          |
| Portal support assistant (`chatbot.py`)          | the active banners (through `active_messages`)                                     | nothing new                                                          |
| Runner `team_messages` push                      | GitHub discussions                                                                 | `team_messages` only (replaced whole); never touches `github_status` |
| Admins                                           | the emails; `/admin`                                                               | may still post a discussion banner by hand                           |
| Members                                          | the banner                                                                         | nothing                                                              |
| Harvester (acquire runner)                       | portal audit rows (`export-events`); issue timelines and comments (Instances only) | incidents in MorphoCloud/Incidents; the `attention` list             |
| Watchdog (`watchdog.yml`, MorphoCloud/Incidents) | `state/harvester.json`                                                             | admin emails                                                         |

The runner's push replaces the whole `team_messages` table every 2 minutes
(`db.replace_messages` deletes every row first). That is why the automatic
banner gets its own table: a row in `team_messages` would be deleted by the next
push.

## Part 1 — the automatic banner (portal, MorphoCloudPortal)

### Behaviour

- Every 2 minutes the root worker reads
  `https://www.githubstatus.com/api/v2/incidents/unresolved.json`. The portal VM
  reaches it (checked 2026-12-02: HTTP 200).
- **Qualifying incident:** an unresolved incident whose `components` list has a
  component whose `name` is exactly one of the four (case-sensitive). The banner
  is about GitHub, not about one incident.
- **Banner on:** the first read with at least one qualifying incident. The
  worker stores the ids and names of every qualifying incident in
  `github_status` (one row) and the time the banner went up.
- **While on:** each read replaces the stored list of qualifying incidents. One
  incident resolving while another still qualifies keeps the banner up; the
  change writes one `github-banner-incidents` audit row (the new list) and no
  email.
- **Banner off:** the first read that answers with no qualifying incident.
- **Feed unreadable** (timeout, error, not JSON): nothing changes. A banner that
  is up stays up; no banner is raised. The worker logs each failure. When the
  feed has been unreadable for 60 minutes or more, the admins get one email; one
  more when it answers again.
- **Banner age limit:** a banner with no successful read for 12 hours comes down
  (audit row `github-banner-off`, detail "feed unreadable 12 h"; one admin
  email). Without this, an incident that resolves while the feed is unreadable
  would leave the banner up for good.
- **Component names:** once a day the worker reads
  `https://www.githubstatus.com/api/v2/components.json` and checks that all four
  names exist. If GitHub renames or removes one, the admins get one email (and
  one a day while it lasts), because a renamed component would otherwise stop
  raising banners without any error. Checked 2026-12-02: all four exist.
- **Wording:** fixed text in the portal, never GitHub's text. It is the title of
  discussion #402 with "its Actions service" made "its services", because the
  banner also goes up for Webhooks, Issues and API Requests incidents
  (maintainer, 2026-12-02: the banner only needs to say that GitHub has
  problems, not which ones). The banner's **More** link goes to
  `https://www.githubstatus.com`:

  > GitHub has intermittent problems with its services, which MorphoCloud uses
  > to run your instance requests, so actions may be slow or fail. If an action
  > fails or shows "Something went wrong", please wait a few minutes and try
  > again.

- **Admin emails:** one when the banner goes up (GitHub's incident name and
  link) and one when it comes down (how long it was up).
- **Audit rows:** `github-banner-on` (detail: the qualifying incidents' ids and
  names), `github-banner-incidents` (the list changed while on) and
  `github-banner-off` (detail: minutes up, and why: resolved or feed unreadable
  12 h). The banner is a change every member can see, so it needs audit rows
  (`tests/test_events.py`). The harvester copies them into the store like every
  other audit row.
- **Shown:** `db.active_messages` returns the automatic banner first, before the
  team's banners. The dashboard template and the support assistant read
  `active_messages` already, so both see it without other changes.

### Our own signal: recorded only

When a request fails with "no result from the request handler (last state:
waiting)", the worker writes one more audit row, `github-not-started`, with the
request id, the issue number and whether the automatic banner was up at that
moment. Nothing else happens: no banner, no email beyond the existing "Instance
request failed" email. After about two months of rows the maintainer decides
whether this signal may raise the banner.

### Code

| Change                                                               | File                                                  |
| -------------------------------------------------------------------- | ----------------------------------------------------- |
| `github_status` table (id 1, incidents JSON, since, last_read_ok)    | `app/db.py`                                           |
| `set_github_status`, `clear_github_status` (each with its audit row) | `app/db.py`                                           |
| `active_messages` returns the automatic banner first                 | `app/db.py`                                           |
| `check_github_status` every 120 s; component-name check once a day   | `admin/worker.py`                                     |
| `github-not-started` row in `check_instance_requests`                | `admin/worker.py`                                     |
| feed URL and component list as settings (overridable for tests)      | `app/config.py`                                       |
| tests (below)                                                        | `tests/test_github_status.py`, `tests/test_events.py` |

## Part 2 — GitHub failures in the record (harvester, MorphoCloudWorkflow)

### New incidents from portal rows

The harvester already reads every portal audit row. From now on, a
`request-failed` row also becomes an incident. Only the production source
(MorphoCloud/Instances) has `portal_events`, so only Instances issues are
involved; course repositories are not.

- **Id:** `instances-portal-req<request id>`; directory
  `incidents/<yyyy>/<mm>/instances-portal-req<id>/`.
- **Source kind:** `portal_request`. It carries the issue number, the member's
  GitHub id and login (redacted like every other record), the request's flavor
  (from the `instance-request` row) and the failure text.
- **Context:** the same `github_status` and `js2_status` context that run
  incidents get, over the window from `request-waiting` to `request-failed`.
- **Issue timeline:** fetched as for run incidents.
- **/admin:** the harvester's `latest_incidents` lists every `incidents/`
  directory, so these incidents show on /admin with the run incidents. A test
  checks that every field it reads exists on a `portal_request` record.

### Signatures

Assigned in this order. All are in the existing `github.*` group, so "GitHub" is
one category in every count:

| Signature                | Evidence                                                                                                                                                                      |
| ------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `github.late_validation` | failure text "no result from the request handler (last state: waiting)" **and** the handler's "Instance request validated" comment was posted after the portal gave up (#399) |
| `github.not_started`     | the same failure text **and** the issue timeline has no event by a workflow bot before the portal gave up (#400, #401)                                                        |
| `github.api_5xx`         | the failure text (opening the issue, posting `/create`) matches the existing `github.api_5xx` pattern                                                                         |
| `unclassified`           | anything else, on purpose: for example a workflow acted on the issue in time but no result came; that handler's own failed run is already a run incident                      |

**How "did GitHub start anything" is answered.** Not from the Actions run list:
a run's `display_title` is the issue's title, and until the request handler
renames the issue (to `MC-Individual-<n>`) every request is titled "Individual
Instance Request" (checked 2026-12-02), so runs cannot be matched to an issue
number. The harvester reads the issue instead, which it already fetches for run
incidents: the timeline's events whose actor is a workflow bot
(`github-actions[bot]` or `morphocloud-workflow-app[bot]`: labels, renames,
comments, closing) and the bot comments. The first such event's time says when
GitHub first acted on the issue; the validation comment (the same
`### Validation Results` / "Instance request validated" text the portal looks
for) says whether it was validated, and when.

GitHub may act hours late, so the incident is re-checked every cycle for 24
hours: `github.not_started` becomes `github.late_validation` when a late
validation comment appears. A late rejection (#401) stays `github.not_started`;
the record keeps the late result. After 24 hours the signature is final.

An open GitHub incident on the status page is **context, never evidence**: a
request can fail during a GitHub incident for another reason.

### Late validations need a person

`github.late_validation` means a member holds a validated request with no
instance. Nobody is told today: the admins' "Instance request failed" email went
out before the late validation, and the portal stops looking at a failed
request. The portal cannot keep looking on its own: it holds no GitHub token,
only the member's while they are signed in.

So the harvester tells the admins. It adds the incident to a new `attention`
list in `state/harvester.json`. The watchdog (`watchdog.yml` in
MorphoCloud/Incidents) already reads that file on a 6-hourly GitHub schedule and
emails the admins when something is wrong. It also emails while the `attention`
list is not empty (issue number, member, "validated at <time>, no `/create`").
The watchdog keeps no state, so it repeats the email at each run until the entry
leaves the list. An admin then posts `/create` or tells the member. The entry
leaves the list when the issue gets a `/create` comment, is closed, or 72 hours
after the validation; the last email says the entry is being dropped. So an
admin who handles it another way (tells the member and leaves the issue open)
gets at most 72 hours of repeats. The removal check is one comments read per
entry per cycle, for a list that is empty except after a GitHub outage.

A member can wait 6 hours or more this way (GitHub runs scheduled workflows only
a few times a day). That is why the portal-side fix under "Not in this design"
matters more than this email.

### Re-derive

`--rederive` rebuilds each incident from its stored log. A `portal_request`
incident has no log; re-derive keeps its stored `incident.json` as it is,
signature included (a final `github.late_validation` is never reset), and never
removes it. A test covers this, because re-derive removes every directory it
cannot re-derive.

### Code

| Change                                                | File                                   |
| ----------------------------------------------------- | -------------------------------------- |
| `portal_request` incidents from `request-failed` rows | `scripts/harvest-incidents.py`         |
| 24-hour re-check list in `state/portal-requests.json` | `scripts/harvest-incidents.py`         |
| `attention` list in `state/harvester.json`            | `scripts/harvest-incidents.py`         |
| email while the `attention` list is not empty         | `watchdog.yml` (MorphoCloud/Incidents) |
| `github.not_started`, `github.late_validation`        | `incident-signatures.yml`              |
| `portal_request` kind; the workflow bots' logins      | `incident-sources.yml`                 |
| tests (below)                                         | `scripts/test_harvest_incidents.py`    |

## Tests

**Portal (pytest, no network):** the feed is a local file.

1. An unresolved incident with `Actions`: banner on, one `github-banner-on` row,
   one email.
2. The same feed again: no new row, no new email.
3. An incident with only `Copilot`: no banner. One with `actions` (wrong case):
   no banner.
4. Feed resolved: banner off, one `github-banner-off` row, one email.
5. Two qualifying incidents; the first resolves: banner stays, one
   `github-banner-incidents` row, no email; the second resolves: banner off.
6. Feed unreadable for 59 minutes: state unchanged, no email; at 60 minutes: one
   email; at 12 hours with a banner up: banner off, one row, one email.
7. `components.json` without `Webhooks`: one email; the next day again; with all
   four: none.
8. `replace_messages` (the runner's push) leaves the automatic banner in place.
9. `active_messages` returns the automatic banner first, also with `github_id`
   None (the assistant's call).
10. A request expiring in state `waiting` writes `github-not-started`; one
    expiring in `opening` does not.

**Harvester (pytest, no network):** fixtures from 2026-12-02's real audit rows.

1. #400, no workflow-bot event: `github.not_started`.
2. #399, validated 17:24 after the portal gave up (16:57):
   `github.late_validation`, one `attention` entry; the entry leaves when the
   issue gets `/create` (19:18).
3. #399 seen first before the late validation, then after: moves from
   `github.not_started` to `github.late_validation`; final after 24 hours.
4. #401, first bot event 19:08 after the portal gave up, then rejected:
   `github.not_started`, no `attention` entry.
5. A late validation with no `/create` and the issue left open: the entry leaves
   after 72 hours, with one last email.
6. A workflow-bot event before the portal gave up, no validation in time:
   `unclassified`.
7. A `request-failed` "opening the issue: HTTP 502": `github.api_5xx`.
8. `--rederive` keeps `portal_request` incidents unchanged, signature included.

**Backtest:** run the new harvester against the store's existing
`portal/*.jsonl` (all audit rows since the portal began) in dry-run mode and
list every `request-failed` row with the signature it would get. The maintainer
reads the list before the harvester writes any of them.

**Live, on production (the Test side is sunset):**

1. Portal: with the maintainer's OK on the time, set the feed URL to a file on
   the portal VM holding one fake unresolved `Actions` incident for 5 minutes.
   amm554 signs in and sees the banner; the admins get the "up" email. Then
   restore the URL; amm554 sees it gone; "down" email. Every signed-in member
   sees the banner during those 5 minutes, so this runs at a quiet hour.
2. Harvester: the backtest above, then one live cycle; the 2026-12-02 incidents
   (#399, #400, #401) appear in MorphoCloud/Incidents with the expected
   signatures.

## Delivery

One PR per repository, each reviewed once: MorphoCloudPortal (Part 1),
MorphoCloudWorkflow (Part 2, with the `watchdog.yml` change as a third, small PR
in MorphoCloud/Incidents). The portal PR ships first; its audit rows are what
Part 2's tests use. Deploys follow the usual procedures (portal: provision from
main; harvester: copy to the acquire runner).

## Not in this design

Listed so they are not lost; each is its own decision:

- **The portal gives up while GitHub later validates** (#399). The portal could
  keep watching a failed request for 24 hours and post `/create` when a late
  validation appears. That changes what the member sees and what runs, so it
  needs its own design.
- **"Something went wrong" while the banner is up** could say that GitHub is
  having problems.
- **The 10-minute request limit** could be longer while the banner is up.

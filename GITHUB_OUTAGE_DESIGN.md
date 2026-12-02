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

| Actor                                   | Reads                                            | Writes                                                               |
| --------------------------------------- | ------------------------------------------------ | -------------------------------------------------------------------- |
| githubstatus.com (outside us)           | —                                                | its `incidents/unresolved.json` feed                                 |
| Portal root worker (`admin/worker.py`)  | the feed, every 2 minutes                        | the new `github_status` table; audit rows; admin emails              |
| Portal web app (`app/main.py`)          | `github_status` (through `db.active_messages`)   | nothing new                                                          |
| Portal support assistant (`chatbot.py`) | the active banners (through `active_messages`)   | nothing new                                                          |
| Runner `team_messages` push             | GitHub discussions                               | `team_messages` only (replaced whole); never touches `github_status` |
| Admins                                  | the emails; `/admin`                             | may still post a discussion banner by hand                           |
| Members                                 | the banner                                       | nothing                                                              |
| Harvester (acquire runner)              | portal audit rows (`export-events`); Actions API | incidents in MorphoCloud/Incidents                                   |

The runner's push replaces the whole `team_messages` table every 2 minutes
(`db.replace_messages` deletes every row first). That is why the automatic
banner gets its own table: a row in `team_messages` would be deleted by the next
push.

## Part 1 — the automatic banner (portal, MorphoCloudPortal)

### Behaviour

- Every 2 minutes the root worker reads
  `https://www.githubstatus.com/api/v2/incidents/unresolved.json`. The portal VM
  reaches it (checked 2026-12-02: HTTP 200).
- **Banner on:** at least one unresolved incident lists one of the four
  components. The worker stores that incident's id, name and start time in
  `github_status` (one row).
- **Banner off:** the feed answers and no unresolved incident lists any of the
  four components. The worker clears the row.
- **Feed unreadable** (timeout, error, not JSON): nothing changes. A banner that
  is up stays up; no banner is raised. The worker logs each failure. When the
  feed has been unreadable for 1 hour, the admins get one email; one more when
  it answers again.
- **Wording:** fixed text in the portal, never GitHub's text. The banner line is
  the title of discussion #402. The banner's **More** link goes to
  `https://www.githubstatus.com`:

  > GitHub has intermittent problems with its Actions service, which MorphoCloud
  > uses to run your instance requests, so actions may be slow or fail. If an
  > action fails or shows "Something went wrong", please wait a few minutes and
  > try again.

- **Admin emails:** one when the banner goes up (GitHub's incident name and
  link) and one when it comes down (how long it was up).
- **Audit rows:** `github-banner-on` (detail: incident id and name) and
  `github-banner-off` (detail: incident id, minutes up). The banner is a change
  every member can see, so it needs audit rows (`tests/test_events.py`). The
  harvester copies them into the store like every other audit row.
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
| `github_status` table (id 1, incident_id, name, since, checked_at)   | `app/db.py`                                           |
| `set_github_status`, `clear_github_status` (each with its audit row) | `app/db.py`                                           |
| `active_messages` returns the automatic banner first                 | `app/db.py`                                           |
| `check_github_status` every 120 s in the main loop                   | `admin/worker.py`                                     |
| `github-not-started` row in `check_instance_requests`                | `admin/worker.py`                                     |
| feed URL and component list as settings (overridable for tests)      | `app/config.py`                                       |
| tests (below)                                                        | `tests/test_github_status.py`, `tests/test_events.py` |

## Part 2 — GitHub failures in the record (harvester, MorphoCloudWorkflow)

### New incidents from portal rows

The harvester already reads every portal audit row. From now on, a
`request-failed` row also becomes an incident:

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

| Signature            | Evidence                                                                                                                                                                    |
| -------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `github.not_started` | failure text "no result from the request handler (last state: waiting)" **and** no run of `on-instance-request-opened.yml` for that issue started before the portal gave up |
| `github.late_start`  | as above, but a run of that workflow for the issue started **after** the portal gave up (the #399 case: the member is left with a validated request and no instance)        |
| `github.api_5xx`     | the failure text (opening the issue, posting `/create`) matches the existing `github.api_5xx` pattern                                                                       |
| `unclassified`       | anything else                                                                                                                                                               |

The harvester answers "did the handler run for this issue" from the Actions API
(the source token already has Actions read): the runs of
`on-instance-request-opened.yml` created from `request-waiting` onward, matched
by issue number. GitHub may start a run hours late, so an incident stays open to
re-checking for 24 hours: each cycle checks again and moves `github.not_started`
to `github.late_start` when a run appears. After 24 hours the signature is
final.

An open GitHub incident on the status page is **context, never evidence**: a
request can fail during a GitHub incident for another reason.

### Late starts need a person

`github.late_start` means a member holds a validated request with no instance.
Nobody is told today: the admins' "Instance request failed" email went out
before the late run, and the portal stops looking at a failed request. The
portal cannot keep looking on its own: it holds no GitHub token, only the
member's while they are signed in.

So the harvester tells the admins. It adds the incident to a new `attention`
list in `state/harvester.json`. The watchdog (`watchdog.yml` in
MorphoCloud/Incidents) already reads that file on a 6-hourly GitHub schedule and
emails the admins when something is wrong. It also emails while the `attention`
list is not empty (issue number, member, "validated at <time>, no `/create`").
The watchdog keeps no state, so it repeats the email at each run until the entry
leaves the list. An admin then posts `/create` or tells the member. The entry
leaves the list when the issue gets a `/create` or is closed.

A member can wait 6 hours or more this way (GitHub runs scheduled workflows only
a few times a day). That is why the portal-side fix under "Not in this design"
matters more than this email.

### Re-derive

`--rederive` rebuilds each incident from its stored log. A `portal_request`
incident has no log; re-derive rebuilds it from its stored `incident.json` and
never removes it. A test covers this, because re-derive removes every directory
it cannot re-derive.

### Code

| Change                                                  | File                                   |
| ------------------------------------------------------- | -------------------------------------- |
| `portal_request` incidents from `request-failed` rows   | `scripts/harvest-incidents.py`         |
| 24-hour re-check list in `state/portal-requests.json`   | `scripts/harvest-incidents.py`         |
| `attention` list in `state/harvester.json`              | `scripts/harvest-incidents.py`         |
| email while the `attention` list is not empty           | `watchdog.yml` (MorphoCloud/Incidents) |
| `github.not_started`, `github.late_start`               | `incident-signatures.yml`              |
| `portal_request` kind; the handler workflow's file name | `incident-sources.yml`                 |
| tests (below)                                           | `scripts/test_harvest_incidents.py`    |

## Tests

**Portal (pytest, no network):** the feed is a local file.

1. An unresolved incident with `Actions`: banner on, one `github-banner-on` row,
   one email.
2. The same feed again: no new row, no new email.
3. An incident with only `Copilot`: no banner.
4. Feed resolved: banner off, one `github-banner-off` row, one email.
5. Feed unreadable for 59 minutes, then 61: state unchanged, one email at 61.
6. `replace_messages` (the runner's push) leaves the automatic banner in place.
7. `active_messages` returns the automatic banner first, also with `github_id`
   None (the assistant's call).
8. A request expiring in state `waiting` writes `github-not-started`; one
   expiring in `opening` does not.

**Harvester (pytest, no network):** fixtures from 2026-12-02's real audit rows.

1. #400 with no handler run: `github.not_started`.
2. #399 with the 17:23 handler run: `github.late_start`, one `attention` entry;
   the entry leaves when the issue gets `/create` (19:18).
3. #399 seen first before the late run, then after: moves from
   `github.not_started` to `github.late_start`; final after 24 hours.
4. A `request-failed` "opening the issue: HTTP 502": `github.api_5xx`.
5. `--rederive` keeps `portal_request` incidents unchanged.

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

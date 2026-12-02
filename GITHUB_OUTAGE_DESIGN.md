# GitHub Outages — Design Note

**Status (2026-12-02):** approved by the maintainer on 2026-12-02, after four
review rounds on PR #490. Part 1 (the portal) is built first. The two
recommendations below were chosen by the maintainer the same day ("go with your
recommendations").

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
- The same member pressed Create a third time at 19:21 (#403). By then GitHub
  was starting workflows again: the handler validated it in 18 seconds and the
  instance was created. #403 is the normal case the tests compare against.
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
3. **Recovered components do not count** (maintainer, 2026-12-02, after
   approval): a counted component that the incident lists as `operational` does
   not hold the banner up. On 2026-12-02 GitHub's 19:52 update said Actions had
   fully recovered, and the feed listed all four of the incident's components as
   `operational`, but the incident stayed open (`investigating`) for delayed
   notifications. Under the approved rule the banner would have stayed up after
   GitHub worked again. A component with no `status` counts as affected. Every
   status other than `operational` counts, including `under_maintenance`: a
   maintenance that GitHub lists in an unresolved incident can also slow
   MorphoCloud's actions.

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
  component whose `name` is exactly one of the four (case-sensitive) and whose
  `status` is not `operational` (decision 3; a component with no `status` counts
  as affected). The banner is about GitHub, not about one incident.
- **State:** one permanent row in `github_status`, never deleted. Banner part:
  `banner_since` (NULL when no banner is up) and `incidents` (the qualifying
  incidents' ids and names). Feed part, kept whether or not a banner is up:
  `last_read_ok`, `unreadable_since`, `unreadable_emailed`. Component check:
  `components_checked_at`, `components_missing`, `components_emailed_at`.
- **Banner on:** the first read with at least one qualifying incident. The
  worker sets `banner_since` and `incidents`.
- **While on:** each read replaces the stored list of qualifying incidents. One
  incident resolving while another still qualifies keeps the banner up; the
  change writes one `github-banner-incidents` audit row (the new list) and no
  email.
- **Banner off:** the first read that answers with no qualifying incident. The
  worker sets `banner_since` and `incidents` to NULL; the feed and component
  fields stay.
- **Feed unreadable** (timeout, error, not JSON): the banner part does not
  change. A banner that is up stays up; no banner is raised. The worker logs
  each failure and sets `unreadable_since` at the first one. When
  `unreadable_since` is 60 minutes or more ago and `unreadable_emailed` is not
  set, the admins get one email and the worker sets `unreadable_emailed`. The
  first successful read clears both, and sends one more email if
  `unreadable_emailed` was set. This works the same with or without a banner.
- **Banner age limit:** a banner with no successful read for 12 hours comes down
  (audit row `github-banner-off`, detail "feed unreadable 12 h"; one admin
  email). Without this, an incident that resolves while the feed is unreadable
  would leave the banner up for good. If the feed answers later and a qualifying
  incident is still open, the banner goes up again as a new banner (new
  `banner_since`, new "on" email); its `github-banner-on` row says "again after
  the age limit", so the record does not read as two outages.
- **Component names:** once a day the worker reads
  `https://www.githubstatus.com/api/v2/components.json` and checks that all four
  names exist. If GitHub renames or removes one, the admins get one email (and
  one a day while it lasts), because a renamed component would otherwise stop
  raising banners without any error. Checked 2026-12-02: all four exist.
  `components_checked_at` is set only by a successful read; `components_missing`
  is replaced by each successful read (empty when all four exist); an email goes
  out when it is not empty and `components_emailed_at` is 24 hours old or unset.
  If `components.json` itself cannot be read, the worker logs it, sends no
  email, and tries again at the next hour.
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
| `github_status` table: one permanent row, the fields under "State"   | `app/db.py`                                           |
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

| Signature                | Evidence                                                                                                                                                                          |
| ------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `github.late_validation` | failure text "no result from the request handler (last state: waiting)" **and** the handler's "Instance request validated" comment was posted after the portal gave up (#399)     |
| `github.not_started`     | the same failure text **and** the request handler left no output on the issue strictly before the portal gave up; output at or after that moment is late (#400, #401)             |
| `github.api_5xx`         | the failure text (opening the issue, posting `/create`) matches the existing `github.api_5xx` pattern                                                                             |
| `unclassified`           | anything else, on purpose: for example the handler left output in time but no result came; the incident is still written, and the handler's own failed run is also a run incident |

**How "did GitHub start anything" is answered.** Not from the Actions run list:
a run's `display_title` is the issue's title, and until the request handler
renames the issue (to `MC-Individual-<n>`) every request is titled "Individual
Instance Request" (checked 2026-12-02), so runs cannot be matched to an issue
number. The harvester reads the issue's timeline instead (it already fetches
timelines for run incidents), every page (`per_page=100`, following the `next`
links).

Only the **request handler's own output** counts, and only with the actor
`github-actions[bot]`:

- a `renamed` event whose new title is exactly `MC-Individual-<n>` for this
  issue's number (a member renaming their own issue does not count);
- a comment whose body starts with `### Validation Results` (validated or not)
  or `### Instance Request Rejected`.

The two headings and the title pattern live in `incident-sources.yml`. A test
checks each against `on-instance-request-opened.yml`'s source, as the existing
`refusal_errors` test does, so a heading edited in the handler fails a test
instead of quietly turning `not_started` into `unclassified`.

Other workflows' events do not count: `label-portal-request.yml`'s labels (by
`morphocloud-workflow-app[bot]`) and the runner-dispatched
`update-request-status-label.yml`, which adds `status:` labels to any request on
its own schedule. The 2026-12-02 timelines (REST, both logins with the `[bot]`
suffix) show the handler's output for #399 (rename 17:23:44, validation
17:24:06), #400 (rejected 19:12:19, no rename) and #403 (rename 19:22:11,
validation 19:22:29), and the label workflow's labels on all three.

The first handler output says when GitHub ran the handler; the validation
comment (the same text the portal looks for) says whether the request was
validated, and when.

GitHub may run the handler hours late, so the incident is re-checked every cycle
for 72 hours: `github.not_started` becomes `github.late_validation` when a late
validation comment appears. A late rejection (#400, #401) stays
`github.not_started`; the record keeps the late result. After 72 hours the
signature is final. The re-check list holds every `portal_request` incident that
is **not yet final**: younger than 72 hours, or older with no successful read
since its 72 hours ended. One timeline read each per cycle; the list is empty
except after a GitHub outage (3 entries on 2026-12-02).

**One clock.** Both 72-hour windows (this re-check and the `attention` entry
below) run from the portal's `request-failed` time, the `ts` of that audit row
(the portal's clock). "Before the portal gave up" compares that time with
GitHub's event times in whole seconds; the same second counts as late. A
validation that arrives more than 72 hours after the portal gave up is never
seen, and one that arrives just before gets reminders for only the time left;
both are accepted.

**A failed timeline read** (5xx, rate limit, timeout; likely during a GitHub
outage) changes nothing: the entry stays, the signature is not finalized, and
the next cycle tries again. A signature is finalized, and an entry removed for
age, only by a successful read made after the 72 hours.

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
list is not empty. Each entry in the email: issue number, member, "validated at
<time>, no create started", and "this reminder stops at <request-failed + 72
hours>". The watchdog keeps no state, so it repeats the email at each run until
the entry leaves the list; the stop time is in every email, so no separate last
email is needed. An admin then posts `/create` or tells the member.

**"No create started"** is read from the create workflow's own output, not from
comments or labels: the entry leaves the list when the issue gets a
`### Instance Creation Progress` comment by `github-actions[bot]` after the
validation comment (on #399: 19:20:00), or when the issue is closed, or at
request-failed + 72 hours.

- Not the `request:approved` label. On individual requests the create action
  adds it when provisioning begins (#399: 19:19:55, #403: 19:23:32, both after
  `/create`), but `update-approval` and `approve-workshop.yml` add it on an
  admin approval with no create, and a label already on the issue leaves no new
  `labeled` event when it is added again. The progress comment has neither
  problem.
- A create that starts and then fails still posted its progress comment, so the
  entry leaves; that failure is its own run incident, and the member sees it on
  the issue.
- A `/create` comment that GitHub never acts on keeps the entry, which is what
  an admin needs to know.

The check uses the same timeline read as the re-check above.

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
| 72-hour re-check list in `state/portal-requests.json` | `scripts/harvest-incidents.py`         |
| `attention` list in `state/harvester.json`            | `scripts/harvest-incidents.py`         |
| email while the `attention` list is not empty         | `watchdog.yml` (MorphoCloud/Incidents) |
| `github.not_started`, `github.late_validation`        | `incident-signatures.yml`              |
| `portal_request` kind; the handler output markers     | `incident-sources.yml`                 |
| tests (below)                                         | `scripts/test_harvest_incidents.py`    |

## Tests

**Portal (pytest, no network):** the feed is a local file.

1. An unresolved incident with `Actions`: banner on, one `github-banner-on` row,
   one email.
2. The same feed again: no new row, no new email.
3. An incident with only `Copilot`: no banner. One with `actions` (wrong case):
   no banner. An open incident whose counted components are all `operational`
   (the 2026-12-02 19:52 feed): no banner, and a banner that is up comes down.
4. Feed resolved: banner off, one `github-banner-off` row, one email.
5. Two qualifying incidents; the first resolves: banner stays, one
   `github-banner-incidents` row, no email; the second resolves: banner off.
6. Feed unreadable for 59 minutes: state unchanged, no email; at 60 minutes: one
   email; at 12 hours with a banner up: banner off, one row, one email; the feed
   back with the incident still open: banner on again, "again after the age
   limit".
7. Feed unreadable for 60 minutes with **no** banner: one email; the first good
   read: one more email; `unreadable_since` cleared.
8. `components.json` without `Webhooks`: one email; the next day again; with all
   four: none. `components.json` unreadable: no email, retried an hour later.
9. `replace_messages` (the runner's push) leaves the automatic banner in place.
10. `active_messages` returns the automatic banner first, also with `github_id`
    None (the assistant's call).
11. A request expiring in state `waiting` writes `github-not-started`; one
    expiring in `opening` does not.

**Harvester (pytest, no network):** fixtures from 2026-12-02's real audit rows.

Timelines are fixtures taken from the real #399, #400, #401 and #403 (REST, all
pages).

1. #400, the label workflow's labels at 18:59 but no handler output before the
   portal gave up (18:49), rejected 19:12: `github.not_started`, no `attention`
   entry.
2. #399, validated 17:24 after the portal gave up (16:57):
   `github.late_validation`, one `attention` entry; the entry leaves at the
   `### Instance Creation Progress` comment (19:20:00), not at the
   `request:approved` label 5 seconds earlier.
3. #399 seen first before the late validation, then after: moves from
   `github.not_started` to `github.late_validation`; final after 72 hours.
4. #401, rejected after the portal gave up: `github.not_started`, no `attention`
   entry.
5. A late validation, then a `/create` comment with no create output, the issue
   left open: the entry stays, and leaves at request-failed + 72 hours; every
   email names that stop time.
6. A comment quoting `/create` (`> /create`) or any other comment: the entry
   stays.
7. Only `update-request-status-label.yml`'s `status:` label and the label
   workflow's labels before the portal gave up: still `github.not_started`.
8. Handler output (the rename) before the portal gave up, no result in time: a
   `portal_request` incident with signature `unclassified`.
9. A timeline longer than one page: the handler output on page 2 is found.
10. Handler output in the same second as the portal's give-up time: late
    (`github.not_started`); one second earlier: in time. One-second values.
11. A member's rename to `MC-Individual-<n>`, or a rename by
    `github-actions[bot]` to another issue's number: does not count.
12. A failed timeline read: the entry stays, the signature is not finalized;
    after 72 hours with failed reads, still kept until one successful read.
13. After 72 hours and a successful read: the entry leaves the re-check list and
    its timeline is no longer read.
14. The `attention` email's stop time is exactly request-failed + 72 hours.
15. The handler headings and title pattern in `incident-sources.yml` are found
    in `on-instance-request-opened.yml`.
16. A `request-failed` "opening the issue: HTTP 502": `github.api_5xx`.
17. `--rederive` keeps `portal_request` incidents unchanged, signature included.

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
   (#399, #400, #401; #403 did not fail) appear in MorphoCloud/Incidents with
   the expected signatures.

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

# What's been built — Apr 23, 2026

Brief status report for testing against the i-CONNECTS Django MVP
(https://github.com/itchyshin/iconnects-django).

## To test locally

```bash
git pull origin main
cp .env.example .env   # if you haven't already
docker compose up --build
# open http://localhost:8000
```

### Quick way: load demo data (recommended first)

One command creates three demo users, a seeded project, and a mix of
approved / pending / open tasks so the app looks real when you sign in:

```bash
docker compose exec web python manage.py seed_demo
```

Sign in with any of:
- `alice@iconnects.test` (project manager — sees "Pending your approval")
- `bob@iconnects.test` (contributor — has open tasks + approved contributions)
- `cara@iconnects.test` (contributor — same)

All three use password `demopass`. The command is idempotent — running
twice is safe.

### Or: start fresh with your own superuser

```bash
docker compose exec web python manage.py createsuperuser
```

---

## What's new since the initial MVP

### 1. i-CONNECTS brand styling
Every page now wears the i-CONNECTS skin — navy `#323895`, coral `#f03d30`,
lavender surfaces, Inter font, logo in the top bar. Also a new public
landing page at `/` with a hero, feature cards, and "how it works" steps.

### 2. CRediT contribution tracking (the core differentiator)
A project picks how contributions are attributed when it is created —
"None" or the [CRediT taxonomy](https://credit.niso.org/) — and on a CRediT
project every task carries a **task type**, one of CRediT's 14 contributor
roles.

A lead verifying a member's part is the ledger event. Each task's
Completion table has a **Verified** column beside Done and Reviewed: a lead
ticks it for one member, or opens **Actions** beside the Completion heading
and picks **Verify → All marked done** (or **All reviewed**), and a
`ContributionRecord` is written for that
member. A part must be marked done to be verified; a review is not required.
Withdrawing the verification, or the assignee undoing their done mark,
takes that credit back. Closing and reopening the task write and withdraw
nothing.

The task's **assigned reviewers** are credited as well: once a part a
reviewer marked reviewed is verified, they earn one **Validation** record
for the task, however many parts they reviewed. Reviewing one's own part
earns nothing, and a Lead who reviews without being named a reviewer earns
nothing. Withdrawing the review or the verification takes it back, unless
another part they reviewed still stands verified; a reviewer taken off the
task keeps the credit they hold, as an assignee does. These rows show
"Reviewer credit" under Notes and `Reviewer` in the list CSV's
`credited_as` column. For reviews verified before this rule existed, run
`python manage.py backfill_reviewer_credit --dry-run`, then without
`--dry-run`.

Marking completed is a lead's action — tasks no longer complete themselves
when the last part is reviewed — and it does not stop the work around it:
assignees can still mark or unmark their own part, reviewers can still
review, and leads can still verify. What a completed task freezes is the
task itself (editing it, deleting it, changing its assignees or its
milestone) and a lead setting or clearing someone else's done mark, until a
lead marks it not complete.

Review is opt-in per task: tick **Require review** on the task form and the
Reviewers field appears (it asks for at least one). A task with no reviewers
has no Reviewed column and no review actions at all.

The ledger is correctable. A lead can change the role a contribution was
recorded under, withdraw one, or enter one by hand for work the automatic
writer passed over — a person who did the task without ever being an
assignee. Hand-entered rows are marked as such, and survive verifications
being withdrawn. Every correction is audit-logged.

Two pages show it:
- **Contribution Tracking** on the project (`/projects/<id>/contribution-tracking/`)
  — three views the section switches between, the same way the Tasks board
  switches Kanban / List / Calendar: **Contribution matrix** (a grid of
  every member against all 14 CRediT roles, sortable by any column and with
  a filter to narrow it to the roles and members that have contributions),
  **Contributions by member** (each member's name, expandable to the list of
  their contributions) and **Every contribution** (one row per record,
  naming its task and the lead who verified it). Visible to every project
  member.
- **Contributions** in the sidebar (`/contributions/`) — your own credit
  across every project, filterable by project, in three views picked like
  the Tasks views: **Overall** — one card headed by your total ("142
  contributions in total") over your totals by role;
  **Projects** — your projects down the side, every CRediT role
  across the top; and **List** — one row per contribution, 20 to a page.

### 3. Audit log
Every governance-relevant action is recorded in an append-only
`AuditLog` (same immutability as ContributionRecord):
- auth: login / logout / login failed / signup / password change / password reset
- projects: create / update / delete / invitation sent-accepted-declined, member add/remove, privilege change
- roles: create / delete / assign / unassign
- tasks: create / update / delete / complete / approve / reject

Two user-facing views:
- `/my/activity/` — your own audit trail
- `/projects/<id>/activity/` — project-scoped, PM-only

Plus the standard Django admin has a read-only view for platform admins.

### 4. Account lockout (WCAG-style security)
After **10 failed sign-in attempts in 15 minutes**, the account is locked
and the user is emailed a one-time unlock link (24h expiry, SHA-256-hashed
at rest). While locked, even the correct password is rejected with a
clear "check your email" message. Clicking the email link clears the
lockout (audit-logged).

### 5. Accessibility (WCAG 2.1 AA baseline)
Skip-to-content link, visible focus rings on every interactive element,
`aria-current` on active tabs, `aria-live` on messages, alt text on all
images, `aria-label` on icon-only buttons, `scope="col"` on data tables,
`role="main"` / `role="banner"` / `role="contentinfo"` landmarks.
One known gap: the SortableJS kanban has no keyboard alternative — a
known issue flagged for v2.

### 6. CSV downloads of contributions
Both contributions pages hand over a CSV in either of two shapes:
- **List** — one row per contribution: project, user_name, user_email,
  user_orcid, contribution_type, task, closed_at (ISO-8601), verified_by.
- **Matrix** — the grid the page shows: members (or, on your own download,
  projects) down the side, all 14 CRediT roles across the top, counts in
  the cells and totals on both edges.

The module's downloads carry its project filter. The matrix is open to
every project member — it is what their page already shows them — while
the list stays with the leads, since it carries everyone's email and ORCID.
Both stream server-side, so exports scale to thousands of rows, and are
designed to be paste-ready into an authorship / CRediT statement.

### 7. Role-differentiated dashboard widgets
The "My Projects" landing page (`/projects/mine/`) now surfaces two
attention-oriented widgets above the project grid:
- **My active tasks** — your 5 most-due open assignments across all
  projects.
- **Pending your approval** — for project managers only: completion
  events awaiting your sign-off. Clicking jumps straight to the task
  detail where you approve or reject.

Widgets only appear when they have content, so users with nothing
pending see the familiar pure project grid.

### 8. Public researcher profile page (`/people/<id>/`)
Any signed-in member can view any other researcher's public profile —
identity, ORCID iD (linked out), institution, and their contribution
counts by CRediT type + recent contributions. Email is only shown when
viewing your own profile. Auto-linked from the project contributions
"Recent activity" list so you can click any name to see the researcher's
full record.

### 9. Admin console (`/admin/console/`)
For platform admins (`User.role == ADMIN`) only: an 8-tile dashboard
of system health (users total / active / locked, projects, tasks
open / overdue, contributions recorded) plus three activity columns —
recent signups, recent failed logins, recent lockouts. Links through to
the Django admin audit-log view for full forensic detail.

### 10. Rate limiting on signup + password reset
5 submissions per IP per 10 minutes on each of `/accounts/signup/` and
`/accounts/password/forgot/`. The 6th attempt returns HTTP 429 with a
"Too many requests" message. Counters use the existing audit log —
visible in `/my/activity/` for operators investigating abuse. Does NOT
affect the login flow (which has per-email lockout already).

### 11. Kanban keyboard alternative
The task detail page now has a "Move to column" select in the sidebar
under a "Move to column" disclosure. Keyboard users can tab to any task
card's title link → reach the detail page → change column from the
dropdown. Closes the last WCAG 2.1 AA gap flagged in the accessibility
audit.

### 12. GitHub Actions CI + Dependabot
On every push / PR to `main`: pytest runs with Python 3.12, and
Tailwind CSS is rebuilt. Dependabot opens weekly PRs for pip, npm,
and GitHub Actions updates.

### 13. Full 15-item CRediT taxonomy
The "Contribution type" select on the task form now offers the complete
NISO CRediT 1.0 taxonomy: Conceptualization, Data curation, Formal
analysis, Funding acquisition, Investigation, Methodology, Project
administration, Resources, Software, Supervision, Validation,
Visualization, Writing – original draft, Writing – review & editing,
Other. Existing rows keep their v1 values verbatim (no data migration).

### 14. ICS calendar export for milestones
`/projects/<id>/milestones.ics` returns an iCalendar feed of every
milestone with a date. Researchers subscribe from Google/Apple/Outlook
and get deadlines in their calendar. A "Subscribe to calendar" button
lives on the milestone list page. Hand-rolled RFC 5545 builder — no
new dependency.

### 15. Bulk CSV task import
PMs can upload a CSV at `/projects/<id>/tasks/import/` with columns:
`name` (required), `description`, `deadline` (YYYY-MM-DD),
`contribution_type`, `column` (kanban column name; auto-created if
missing), `assignee_emails` (comma-separated existing member emails).
Unknown assignee emails produce per-row warnings rather than failure;
the whole import runs in one transaction. Each imported task is
audit-logged. "Import CSV" button added to the kanban board toolbar
for PMs.

### 16. Per-project mailing list + archive
PMs can compose an announcement at `/projects/<id>/mailing-list/compose/`
that emails every project member (excluding the sender). Each send is
archived at `/projects/<id>/mailing-list/` (paginated) and each message
has a permalink at `/projects/<id>/mailing-list/<msg_id>/` that future
members can read. Recipients can hit reply — the `Reply-To` header is
the sender's email. Audit-logged as `MAILING_LIST_MESSAGE_SENT`.

### 17. Discord webhook on task approval
Each project has an optional `discord_webhook_url` field in the project
settings (PM edits it on the project edit form). When a task completion
is approved, an embed is POSTed to the Discord channel:
`{title: "Task approved: <name>", project, type, approved_by}` in
navy. SSRF-safe: scheme must be https, host must be `discord.com` or
`discordapp.com`. Failures are swallowed so Discord downtime can never
block task approval. Webhook URL is never leaked to the API, CSV export,
or audit-log metadata.

### 18. GitHub issue / PR linking on tasks
Task form now has a `github_url` field. When set to a github.com issue
or pull-request URL, the task detail sidebar shows a clickable
`owner/repo#N` link with the GitHub octocat icon and an "issue" /
"pull request" label. Kanban cards also get a small GitHub icon when a
link is set. Pattern-based (regex); no API calls, no rate-limit risk.

### 19. Project wiki
The **Wiki** tab on a project is now a working wiki rather than a
"coming soon" placeholder (`/projects/<id>/wiki/`). Every member can read
it and write a page; markdown is supported, with an EasyMDE editor on the
form.

- **Wiki links.** Write another page's title in double brackets —
  `[[Data dictionary]]`, or `[[Data dictionary|what the columns mean]]` to
  show different words. A link to a page that doesn't exist yet renders in
  coral and opens the new-page form with the title filled in, so a wiki can
  grow an outline before it grows its pages. The page footer lists the gaps
  it still links to.
- **Revision history.** Every save keeps the previous text
  (`/projects/<id>/wiki/<page>/history/`). Each revision names its editor,
  their note on what changed, and how many lines moved; opening one shows a
  colour-coded diff of that edit and the page as it stood. **Restore** brings
  an old revision's text back as a *new* revision, so nothing is erased.
- **Edit conflicts.** The edit form remembers which revision it was opened
  from. If someone else saves first, the second save is refused with an
  explanation rather than silently overwriting their work.
- **Locking.** A lead can lock a page (a protocol, an approval number);
  contributors can still read it, but only leads can edit or restore it.
  Deleting a page is limited to a lead or the page's author.
- **Search and navigation.** The index searches titles and page text as you
  type, sorts A–Z or by recently updated, and each page with headings gets an
  "On this page" contents list.
- Page creation, edits, restores and deletions are audit-logged
  (`wiki.page_*`), so they show up in `/projects/<id>/activity/`.

A page's address is set from its first title and does not change when the
page is renamed, so links into the wiki keep working; the `[[link]]` form
resolves on the current title, so a renamed page is still reachable by its
new name from inside the wiki.

### 20. Survey renamed, Communication added
Navigation changes, no behaviour behind them yet:

- **Forms is now Survey**, everywhere it shows: the project tab, the module
  page, and the flash messages / labels on the builder screens beneath it.
  The rename is user-facing only — the app is still `forms_builder`, and the
  routes (`/forms/`, `/projects/<id>/forms/`) and the `Form` / `FormVersion`
  models are untouched, so nothing that links to them broke.
- **Survey is back in the sidebar**, in the slot it held before it was
  hidden, now under its new name. Its page is the "Coming soon" module page
  it already was.
- **Communication is a new module**, empty on purpose: a personal page in
  the sidebar directly after Survey, and a section on every project, after
  the project's Survey tab. Both render "Coming soon"; the project section
  is members-only like every other project tab.

Survey also picked up its own icon. It had been sharing the clipboard with
Tasks — the same SVG path in both navs — which was hard to read as two
different things once they sat next to each other.

Worth knowing: the per-project **mailing list** (item 16) is the obvious
thing to fold into Communication when it grows content. It is still at
`/projects/<id>/mailing-list/` and unlinked from the tab strip, so it is
reachable only by URL today.

### 21. Reminders from a Lead
On an open task, a Lead can remind people, in-app and by email, from the
Completion section:

- **Actions → Remind → Everyone not done**, in the menu beside the
  Completion heading, reminds every assignee who hasn't marked their part
  done. **Remind → Reviewers**, on a task under review, reminds every
  current reviewer while parts marked done
  are waiting for a review (each is reminded of the waiting parts they may
  review, never their own; see item 22 for parts assigned to particular
  reviewers).
- **One person at a time**: a **Remind** link under the Done column on each
  assignee not done, and beside each reviewer's name.
- Each opens one dialog listing everyone who can be reminded, ticked as
  chosen, with an optional note. Each person gets a notification of their
  own and an email (Part reminder / Review reminder in the email log). The
  email is skipped if they turned off **Email me when a Lead sends me a
  reminder** (on by default) or if, by the time it is due, there is nothing
  left to remind them of.
- Nobody is reminded on a completed task, the Lead is never sent their own
  reminder, and the same person is not reminded of the same thing on the
  same task twice within 60 minutes (`REMINDER_COOLDOWN_MINUTES`); the
  dialog marks who that skips.
- **History**: Leads see "Reminded Nov 28 by … · 2 reminders" on every row
  and every reviewer, and a project-wide **Reminders** page (Contributors →
  Reminders) listing each reminder with, per person, the in-app
  notification (read or unread) and the email (sent, failed, or why not)
  linked to the email log. Everyone else sees only their own reminders, on
  their own row.

The record (`apps/reminders`: `Reminder` per send, `ReminderRecipient` per
person reached, with both channels) is shaped for the wider reminders work:
`kind` and `trigger` leave room for automatic reminders (deadline coming up,
overdue), and `task` is optional for project-wide ones.

### 22. Reviewers for a particular assignee's part
On a task under review, a Lead can choose which of the task's reviewers
review a given assignee's part: expand the person's row in the Completion
section and use **Assign reviewers** (**Change reviewers** once set) beside
**Reviewers**. One or several can be chosen.

- **Only the chosen reviewers, and Leads, can review that part.** A part
  with nobody chosen stays open to every reviewer on the task, as before.
  The row shows "Reviewer: …" under the person's name for everyone.
- Anyone else who clicks that part's Reviewed box is told why it can't be
  ticked ("A Lead assigned it to Rita, and only that reviewer or a Lead can
  review it"); a member who is no reviewer at all is told that only the
  task's reviewers and Leads review.
- The **To review** tab and dashboard, **Remind reviewers**, and the
  "assigned as Reviewer" email follow the same rule. Newly chosen reviewers
  get a notification and that email; each change is in the audit log.
- Taking the assignee off the task, or the reviewer off its reviewers,
  drops the choice (unticking Require review clears them all). A part whose
  last chosen reviewer goes is open to every reviewer again.
- A review already given stays, and whoever gave it can still withdraw it.

### 23. Duplicate parts: more than one contribution for one task
Not everyone does a task's work once. Someone who ran a second round of
data collection, or wrote a second draft, can now be credited for each
time: their part is **duplicated**, and each duplicate is a part of its own.
It is marked done, reviewed (where the task asks for review) and verified
on its own, and each verified duplicate is one more contribution in the
ledger.

- **Duplicate part** (a Lead): expand the person's row in the Completion
  section and click **Duplicate part** under Duplicates. Choose how many (1
  to 5 at a time), the contribution type the duplicates are credited under
  (the task's, or any CRediT role), optionally a due date for them, and an
  optional note to the assignee. The person still shows once in the table, under their name, with
  "N parts" beside it.
- **One row per person.** Someone with duplicates is a single row that sums
  their parts: "2 of 5 parts done", "1 of 5 verified", each with a round box
  filled as far as they are along. **Expand** lists the parts under them,
  Original, Duplicate 2, Duplicate 3, …, each with its own ticks and its
  own Expand for its details, so each is still marked, reviewed and
  verified on its own. The summary row shows when the person is next due
  (the earliest due date among their parts not done, when it isn't the
  task's), Overdue if any part is late, and Remind.
- **Request to duplicate** (the assignee): "Did this work more than once?
  Request to duplicate your part" above the table, or the same link in
  their row's details. They say how many, why (required) and, if they like,
  the type they suggest. Leads are notified and see the request above the
  table; **Review request** opens it to **Approve** (as asked, or with fewer
  duplicates or another type) or **Decline**, with an optional note to the
  assignee. One request at a time per person; they can withdraw it.
- **A type for each part.** A duplicate is credited under the type it was
  made with, or the task's; each part's type can be changed afterwards with
  **Change type** in its details, moving that part's credit alone.
- **Removing a duplicate** (a Lead): **Remove duplicate** in its details,
  while it is not verified (withdraw the verification first). Comments left
  on it move to the person's original part; its number is never reused.
- **Dates and reviewers for each part.** A duplicate follows its
  original's start date, due date and assigned reviewers until a Lead gives
  it its own: its details say "Same as original: …", with **Set custom due
  date** / **Assign reviewers** to change that duplicate alone. Removing a
  duplicate's own date or reviewers puts it back on the original's, and
  changing the original's moves every duplicate still following it.
  Overdue, the "Your deadline" hint, the Tasks page's deadline and sort,
  deadline reminders and **Extend due date** for everyone not done all go
  part by part. Reminders themselves still go to the person.
- **Attachments on a duplicate** are added when it's marked done, and can
  be changed afterwards from its row (**Add attachment** / **View
  attachment** → **Edit**) until it is reviewed or verified, as on the
  original.
- Only on projects tracking CRediT, and only while the task is open.

**The record.** Every duplication is kept as a `PartDuplicate` row (who
asked, why, who decided, which parts it made and any later removed; also
in Django admin, read-only), in the audit log
(`task.part_duplicate_requested`, `task.part_duplicated`,
`task.part_duplicate_declined`, `task.part_duplicate_request_cancelled`,
`task.part_duplicate_removed`) and in the task's activity feed. In the
ledger, a duplicate's credit says "Duplicate N" under Notes, and the List
CSV has a new `part` column: 1 for the original, 2 and up for a duplicate,
empty on a reviewer's credit.

Reviewers still earn one Validation per task, however many parts they
reviewed. Under the hood a part is a `(member, TaskLog.copy_no)` pair;
`ContributionRecord` and `AssigneeContributionType` carry the same
`copy_no`, and every place that read "a member's current part" now reads
each of their parts (progress, overdue, To do / To review / To verify / To
close, the dashboard, batch verify, reminders).

---

## Golden-path test checklist

1. **Landing + signup + login**
   - Visit `/` as a logged-out user — landing page renders.
   - Sign up at `/accounts/signup/` — you're auto-logged in; welcome email in console.
   - Log out via user menu; log back in.
   - After login, the "My Projects" page now shows **My active tasks** and
     **Pending your approval** widgets when you have anything in flight.
2. **Project + tasks**
   - Create a project — set "Choose contribution tracking" to CRediT.
   - Add a kanban column, then create a task; note the "Task type" select,
     offering CRediT's 14 roles (it appears only on a CRediT project), and
     the "Require review" tickbox that reveals the Reviewers field.
   - Assign yourself, mark your own part done, tick Verified on your row
     (or Actions → Verify → All marked done), then close the task as lead.
   - With the task completed, Edit and Delete are gone and the header names
     who closed it and when; Mark Not Complete brings the buttons back and
     takes the attribution away.
3. **Contribution ledger + downloads**
   - Open the project's **Contribution Tracking** tab — Contributions by
     member shows 1 in the column matching the task's type; tick "Only roles
     and members with contributions" to narrow the grid, and click any
     column header to sort by it (click again to flip the direction).
   - Switch to Every contribution and click "Edit" on that row to correct its
     role or notes, or "Add contribution" to credit someone the ledger missed.
     Task is optional there: leave it as "No task" for work that was never a
     task, and say what it was under Notes. The row shows "No task", and its
     notes show under the role to leads only.
   - Untick Verified on the task's Completion table and reload — the earned
     credit is gone; tick it again and it is back. Reopening the task leaves
     it alone.
   - Name a reviewer on the task, have them mark the part reviewed, and
     verify it — the reviewer gains a Validation row marked "Reviewer
     credit". Undo the review and it goes.
   - Download "Matrix (CSV)" and "List (CSV)" from the same page.
   - Open **Contributions** in the sidebar — the same credit from your side,
     filterable by project, with both downloads carrying the filter.
     Switch between **Overall**, **Projects** and **List**.
4. **Audit log**
   - Open `/my/activity/` — see your login, signup, project-created, task-created, task-completed, task-approved.
   - As the PM, open `/projects/<id>/activity/` — project-scoped view.
   - A non-PM member hitting the same URL should get a 403.
5. **Account lockout**
   - Log out. Submit wrong credentials for your own account 10 times.
   - Check the email console: one lockout email with a link.
   - Try to log in with the correct password — rejected with "locked" message.
   - Click the link in the email — unlocked. Log in normally.
6. **Accessibility spot-checks**
   - Tab through the landing page — the skip-link should appear on first Tab.
   - Tab around the top navbar — coral focus ring visible on every control.
   - Zoom to 200% — layout holds without horizontal scroll.
7. **Project wiki**
   - Open a project's **Wiki** tab and write a page. Include a
     `[[Second page]]` link to a title that doesn't exist yet — it renders in
     coral; click it and the new-page form is prefilled.
   - Edit the first page and save. Open **History**: two revisions, with your
     note and a `+n −n lines` count. Open revision 1 to see the diff, then
     **Restore this revision** — the live page comes back with the old text
     and the history gains a third entry rather than losing the second.
   - As a lead, tick **Lock this page** and save. Sign in as a contributor on
     the same project: the page still reads, but Edit is gone and hitting the
     edit URL directly gives a 403.
8. **Survey + Communication**
   - The sidebar reads … Requests, **Survey**, **Communication**, Project
     discovery. Both open a "Coming soon" page; nothing says "Forms" any more.
   - A project's tab strip reads … Wiki, **Survey**, **Communication**,
     Settings. Both are empty for now.
   - A non-member hitting `/projects/<id>/communications/` gets a 403.
9. **Reminders**
   - As a lead, open a task with some assignees not done and a reviewer.
     Open **Actions** and click **Remind → Everyone not done**, add a note, send: each of them has a
     notification and an email (see the Email log), and their row says
     "Reminded … by" you.
   - Open the dialog again straight away: it marks them as reminded less
     than 60 minutes ago, and sending reminds nobody.
   - Mark a part done, then use **Remind** beside a reviewer's name.
   - Sign in as a reminded assignee: their own row shows the reminder;
     another member sees none of it. Close the task: the Remind buttons go.
   - Contributors → **Reminders** lists every reminder and each email's fate.
10. **Reviewers for a part**
   - As a lead, on a task with two assignees done and two reviewers, expand
     one assignee's row and **Assign reviewers**: pick one reviewer, save.
     The row shows "Reviewer: …".
   - Sign in as the other reviewer: that part's Reviewed box doesn't tick,
     and clicking it says who reviews it; the other part reviews as usual.
     Their **To review** tab no longer lists that part.
   - Sign in as the chosen reviewer: the part reviews as before.
11. **Duplicate parts**
   - As a lead on a CRediT project, expand an assignee's row and click
     **Duplicate part**: 2 duplicates, type Formal analysis, a note. The
     person is still one row, now "3 parts" and "0 of 3 parts done";
     **Expand** lists Original, Duplicate 2 and Duplicate 3, the two
     duplicates showing Formal analysis.
   - Give the Original a custom due date: Duplicate 2 and 3 say "Same as
     original". Give Duplicate 3 its own earlier one: only it changes, and
     the person's row reads "Next due" that date.
   - Tick Done on Duplicate 2 for them, then Verified: Contribution Tracking
     shows one more Formal analysis for that person, marked "Duplicate 2",
     and the List CSV's `part` column reads 2 on that row.
   - Try **Remove duplicate** on Duplicate 2: refused while verified.
     Remove Duplicate 3 instead: the row goes, and the task's activity says so.
   - Sign in as another assignee: **Request to duplicate your part**, with a
     reason. Back as the lead, the request shows above the table; **Review
     request** → **Approve**: their Duplicate 2 row appears.


---

## Known gaps (explicit, so you don't chase them)

### Paused pending external dependencies
1. **ORCID OAuth** — routes exist, but login 500s without an ORCID client id/secret and a `SocialApp` DB row. Needs the UA to obtain ORCID developer credentials.
2. **Production deployment** — local Docker boots clean, but no staging server exists yet. Needs UA IT to provision a subdomain, TLS cert, and backup policy.

### v2 / v3 work still deferred
- XLSX / ZIP export (CSV is shipped; XLSX adds `openpyxl` dep for little gain).
- Auto-formatted prose CRediT author contribution statement generator.
- Cross-project merit profile / public contributor directory.
- Trust / reliability scoring (v3 — requires careful anti-gaming design).
- Slack webhook (Discord is shipped; Slack is the same pattern).
- OSF / LimeSurvey integrations.
- Bidirectional GitHub sync (currently links are display-only, no API calls).

### Open design question
- **Accent coral `#f03d30`** is the working value (resolved from the logo since the brand sheet's `#231f20` is clearly a typo). If your designer confirms a different exact hex, it's a one-line change in `tailwind.config.js`.

---

## What I'd suggest you do next

1. **Skim the golden-path list** (10–15 min) to make sure the flows match your mental model.
2. **Write back one of:**
   - "Ready to invite a few lab members to try it on a real project"
   - "Change these N things first" (specific list)
   - "Proceed with ORCID/server dependencies in parallel"
3. Anything that *blocks on you*: UA IT ticket for server + ORCID credentials, designer confirmation of the coral hex.

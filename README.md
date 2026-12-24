# task-manager-cog

[![CI](https://github.com/mini-app-polis/task-manager-cog/actions/workflows/ci.yml/badge.svg)](https://github.com/mini-app-polis/task-manager-cog/actions/workflows/ci.yml)
[![Version](https://img.shields.io/github/v/tag/mini-app-polis/task-manager-cog?label=version)](https://github.com/mini-app-polis/task-manager-cog/releases)

Puts tasks on the board. Every source of tasks hands this cog a draft of the
work, and it adds what every task has in common: the board's template block,
an id, tags, the column and the assignee. Every 30 minutes it also sweeps the
board, moves each task that meets the definition of ready to Ready, and
dispatches an agent for each Ready task it can take. It is the only thing that
writes to the board. See
[ADR-0001](docs/decisions/ADR-0001-one-writer-to-the-board.md).

## Board process

The board is where planned work is tracked. This section is the process as
designed; the decisions behind it are ecosystem-standards ADR-0014 and
ADR-0015. The board is on Asana's free tier, so a task's state lives in its
column and its comments only.

### Columns

| Column | Holds |
|---|---|
| Inbox | New tasks, not yet refined |
| Refining | Tasks being refined, or waiting on the owner's answers |
| Ready | Tasks that meet the definition of ready |
| In progress | Tasks someone has started |
| Blocked | Tasks waiting only on other tasks or a date |
| On Hold | Tasks the owner has parked; nothing automatic reads or moves them |
| Review | Work someone says is finished, waiting for the Review check |
| Complete | Work that passed the Review check, marked complete |

### Who moves a task

This cog applies every move. Each move has one owner:

| Move | Owner |
|---|---|
| New to Refining | the sweep |
| Refining to Ready | the refiner's result, applied by the sweep |
| Ready to In progress | agent dispatch, or a `Started:` comment |
| In progress to Review | a `Handed off:` comment |
| Review to Complete, In progress or Refining | the Review check |
| Blocked to Ready | the sweep, once the blockers are done |
| Into or out of On Hold | the owner only |

### Comments that move work

| Prefix | Posted by | What happens |
|---|---|---|
| `Started:` | whoever picks the task up | The next sweep moves it from Ready to In progress. |
| `Handed off:` | whoever finished the work | The next sweep moves it from In progress to Review, or straight from Ready when it also has a `Started:` comment; without one, a task in Ready stays and the run report names it. The comment answers every Done when item, point by point, with what was done and where; with no pull request, each answer carries evidence (a link, a commit, a run id, or a plain statement from the owner). |
| `Rejected:` | the Review check | Names each Done when item not answered; the task goes back to In progress. |
| `Landed:` | the sweep, for an agent's pull request | Records that the pull request merged with green CI on `dev`. The Review check still decides. |
| `Refining questions:` | the refiner, or anyone | Holds the task in Refining until a later comment answers. `Grooming questions:` is still accepted. The cog's own `Sent back from Ready:` and `Refining left this task not ready:` comments are not answers. |

A comment counts only when it was posted after the task last entered its
column, so it moves a task once (`moves.py`). The owner's parking column is
`ON_HOLD_SECTION` (default On Hold): `Board.move` refuses to move a task into
it or out of it, and the sweep never brings a task there into step.

### The Review check

The sweep checks each task in Review, with no model call: its pull request,
when it has one, is merged and CI on `dev` is green (its `Landed:` comment),
and its latest `Handed off:` comment answers every Done when item, one list
item per item, in order. A task that passes moves
to Complete and is then marked complete. A task that fails gets a `Rejected:`
comment and moves to In progress; when the task itself is unclear, a person
moves it to Refining. A task marked complete by hand in Review is checked the
same way.

### Executors

Every task names one executor in its `Executor:` line (see
[Who does a task](#who-does-a-task)): `agent` for a headless run, `cowork` for
a working session with the owner, or `person` for the owner alone. Every task
is assigned to the owner, whoever does the work.

### What a working session does

- **Picks up a task:** posts `Started:`.
- **Finds the task unclear:** posts `Refining questions:` listing what needs
  deciding, and stops.
- **Finishes:** posts `Handed off:` answering the Done when point by point, and
  says where the work is to be committed.
- **Files new work:** through the API (`file-task` in common-python-utils),
  never directly on the board.
- **Edits a task by hand:** allowed at any time, and the edit is the answer
  to any open questions. After questions, a task whose name, body or tags a
  person edited moves on with no paid refining run when it passes (to Ready)
  or waits only on blockers (to Blocked). One that still fails is refined,
  keeping what the person wrote. Answers left only as comments still go to
  refining, which folds them into the task.

### Detected problems

Failed CI on `main`, cog run reports at ERROR or worse, every API 5xx answer
and conformance findings at WARN or worse open a GitHub Issue in the
affected repository, one per streak, closed when the streak clears. An API
500 is the exception: its Issue closes only through a pull request that
fixes it. Nothing
reaches the board automatically; the owner files a task from an Issue when it
warrants planned work.
Secret-rotation tasks are not detected problems: they are scheduled work for
the owner and stay on the board.

## Flow

```
source ──POST /v1/tasks──► api-kaianolevine-com ──► task-manager queue
                                                          │ one job at a time
                                                          ▼
                                             task-manager-cog (Lambda)
                                               1. look up the external id
                                                  (then scan the board for it)
                                               2. compose the task
                                               3. mint or take the id (by category,
                                                  or under the parent it names)
                                               4. create it on the board, nested
                                                  under that parent
                                               5. tell the API the id it became
                                                  (its request log)
                                               6. run report names the task

schedule (30 min) ──task.sweep──► task-manager queue ──► task-manager-cog
                                               1. read the board and the registry
                                               2. lint every open task in
                                                  Inbox, Refining, Blocked
                                                  and Ready
                                               3. move each ready task to Ready,
                                                  each task waiting only on
                                                  blockers to Blocked, and each
                                                  task failing in Ready back
                                                  (REFINE_AUTO_READY)
                                               4. send tasks that are not ready
                                                  and have changed to
                                                  task-refiner-cog (REFINE_DISPATCH)
                                               5. write the refining records
                                                  that changed (the API)
                                               6. dispatch an agent for each
                                                  Ready task it can take
                                                  (AGENT_DISPATCH)

task-refiner-cog ──proposal──► API ──task.refine-proposal──► task-manager queue
                                               apply it (refine.py): name, template,
                                               body; then Ready, or Refining with
                                               any questions as a comment

agent workflow ──result──► API ──task.agent-result──► task-manager queue
                                               apply it (results.py): PR line and
                                               Review, or a comment and In progress

source ──update──► API ──task.update──► task-manager queue
                                               apply it (update.py): find the task
                                               by external id (then a board scan),
                                               comment, and move it to the named
                                               column
```

### Updating a task

A `task.update` (`mini_app_polis.api.contract.TaskUpdateRequest`) names a
task by the `external_id` it was created under, with a comment and,
optionally, a column by name. `update.py` posts the comment and moves the
task there. `Review` is the board's Review column (`REVIEW_SECTION`); any
other name is matched against the board's columns, ignoring case.

- A task not on the board is reported in the run, not retried.
- A completed task, or one already in the named column, is left alone.
- A task in In progress gets the comment and is not moved.
- A column the board does not have still gets the comment, and the run
  reports the name as an issue.
- A comment whose text is already on the task is not posted again, so a
  redelivered update changes nothing. Nothing here completes a task.

An `external_id` that starts with `secret-rotation.` and ends in `.`
(`secret-rotation.<config>.<name>.`) is a key prefix: it names a secret, whose
rotation tasks each carry a key under it. The comment's first line must be

```
Rotated <ISO timestamp>; verification <ok|failed|unchecked>
```

(a timestamp without an offset is read as UTC). The update goes to the one
open task whose external id starts with the prefix: when the timestamp is
after that task's creation and the task is not already in Review, it moves
to Review, whatever column the request names, with the rotation as its
handoff: a `Handed off:` comment answering each Done when item with the
rotator's record. A later line `Old value retired <ISO timestamp>` says the
old value is gone. When the rotation verified `ok` and its old value is
retired, nothing is left for a person to confirm, so a `Landed:` comment
follows the move and the next sweep's Review check closes the task. Anything
less (unverified, failed, or not yet revoked) waits in Review for a person,
as any task does. A routine rotation's old value is retired a day after it,
so that update finds the task already in Review: a task there that carries
the rotator's `Handed off:` gets a new handoff with the retired line and its
`Landed:`, once, and is not moved. Each of these is left alone and noted in
the run, not reported as a missing task: no open task under the prefix, a
first line that does not parse, a timestamp not after the task's creation,
a task already in Review with nothing to land. More than one open task
under the prefix is left alone and reported as an issue. Any other
`external_id` is matched exactly, as above.

## The definition of ready

A task is ready when someone holding only the task and its repositories could
finish it without asking. Every task is held to the bar an agent needs. The
linter (`lint.py`) checks what can be checked without a model:

| Part | Ready when |
|---|---|
| Title | It starts with an id (`DTP-00012 · …`, `DTP-00012-01 · …`, or an older `MINI-12 · …`) and says something. It is not `[Needs review]`. |
| Done when | Filled in, with no `TBD` or open question. |
| Where | For an agent task, names repositories in the ecosystem registry (`ecosystem.yaml`), optionally with paths, and always at least one. A `cowork` or `person` task's Where may name any place, a repository or not (a service, a drive, an app); it is only checked to be filled in. With `REFINE_TASK_SHAPES` on, `None` is accepted for a `cowork` or `person` task with no repository. |
| Constraints | Filled in. `None` is an answer; blank is not. |
| Effort | `S`, `M` or `L`. An `L` task is ready: its implementation creates its subtasks. |
| PR | Blank. It belongs to whoever works the task. |
| Blocked by | Blank, `None`, or only tasks that are done and dates (`YYYY-MM-DD`, a UTC day) that have come. A task can wait on a date alone, beside task ids, or both. Before the date it is not ready (`Blocked until <date>`) and is not sent for refining; it moves to Ready on the first sweep on or after it. A date written any other way is a problem of its own. A **condition** is written `Condition: <text>` (for example `Condition: ten agent Effort M runs have happened`), alone or beside ids and dates, and runs to a `;` or the end of the line; ids and dates inside it are plain text. The task stays in Blocked, is not sent for refining and is never moved to Ready because of that line. Only a person or session clears it, by editing the line to `None` or moving the task; the automation never decides a condition is met. |
| Executor | An `Executor:` line naming `agent`, `cowork` or `person`. A task with no line, or another value, is not ready (see Who does a task). |
| Source | Not checked. The `Source:` line is the task manager's, written at create; tasks filed before it have none. |
| Tags | No `review` tag. |
| Body | Says why, and links what is needed. No open-questions section (a line starting with one of `OPEN_SECTION_HEADS` in `lint.py`, such as `Open questions:`) lists anything: empty or remove it once it is decided. The author's original text, from the `Before refining:` line on, is not checked. |
| Shape | With `REFINE_TASK_SHAPES=true`: a **leaf** (one executor: its `Executor:` line, or at most one executor tag; an agent task's Where names at most one repository, and only a `cowork` or `person` task may name several or none) or a **compound** task (Done when opens with its children's ids, "… are done", and Blocked by lists every one of them). Off until splitting is in place, so the existing board is not judged against it first. |
| Refining questions | None unanswered. A task whose last refining asked questions waits until a refining answers them, even if its template is complete, unless a person has since edited its name, body or tags and it passes or waits only on blockers (`edited_since_refining` in `records.py`). A task that passes everything else is also held while its last `Refining questions:` comment or reported split, from anyone, has no comment after it; it waits for its owner and is not sent for refining (`waiting_on_owner` in the run report). Comments are read only for such a task. |

A task whose only problems are blockers (a task in Blocked by that is not
done, a date still ahead, or a `Condition:`) is never sent for refining. With
`REFINE_AUTO_READY` on, the sweep moves it from the column it is in to
Blocked (`BLOCKED_SECTION`), and names it in the run report; with it off,
the report counts it (`blocked_not_moved`). From Blocked it moves to Ready
on the first sweep after its blockers are done and its date has come, unless
it names a condition, which only a person clears. A
task with any other problem stays where it is and is refined.

Ready is checked too, so a task put there by hand, or edited after it got
there, is held to the same bar. One that passes is left alone, and its
record is not rewritten. With `REFINE_AUTO_READY` on, one that fails moves
to Refining (`REFINING_SECTION`) with one comment starting
`Sent back from Ready:` that lists its problems, or to Blocked when its
blockers are its only problem. Either is in the run report
(`sent_back_from_ready`). A task put back
in Ready unchanged is moved again, but gets no second comment. Moving it
back does not send it for refining: it waits until a person changes it.
With `REFINE_AUTO_READY` off, the report counts it
(`failing_in_ready_not_moved`). Either way, the agent dispatch at the end of
the sweep never takes it.

The sweep never touches a task whose name says "do not work" (the board's
template), nor a task from a source `sources.py` marks unswept: steps only
a person can finish. Those wait for a person, neither refined nor moved to
Ready.

Each swept task's verdict is kept as a refining record in
api-kaianolevine-com (`/v1/tasks/refinings`), written only when it changed.
A record's fingerprint covers the task's name, body and tags, so a later
sweep can tell an edited task from one still waiting. A task this cog moved
to Ready that a person moves back, or that the sweep sends back from Ready,
is counted on its record: that count is how to tell whether ready meant
ready. So it leaves out a task put in Ready by hand, which this cog never
judged ready, and a task that left Ready only to wait on a blocker
(`came_back` in `records.py`).

Each sweep's run report has four sections. **Moved** has one line per task
moved or sent, saying where it went (`~ Ready: MINI-431 · …`). **Board**
counts what the sweep found, one count a line: tasks checked, not ready,
waiting on blockers, held without questions, and the rest, with the share
of tasks moved to Ready over the last 30 days that came back out
(`returned from Ready, 30 days: 3 of 40 (8%)`, from
`GET /v1/tasks/refinings/return-rate`; when that read fails the line is
left out and the report notes it). **Agent** has the dispatch's spend this
month, what it dispatched, and what it skipped by reason, one a line.
**Transient failures** counts the reruns and the failures left alone.

### Transient failures

Each sweep also looks, in every repository, at the latest failed CI run on
`dev`'s head and on the head of each open agent pull request (`agent/…`)
into `dev`. When every failed job's log matches a transient cause (a network
or DNS failure, a runner lost or out of disk, a GitHub or registry rate
limit or 5xx, a fleet package not yet on PyPI or npm) the sweep reruns the
run's failed jobs once, through the REST API's `rerun-failed-jobs`, and the
run report names it with the cause. A run already on its second attempt is
left alone, as is one with any failure that is not transient. A failed
dependency-audit or security job is never rerun: dependency-fix owns those.
No model is called. The causes are patterns in
`src/task_manager_cog/transient.yaml`, not code. It uses the agent GitHub
App, with `actions: write` and `pull_requests: read`, and is on unless
`TRANSIENT_RERUN=false`; a GitHub error names the repository in the report
and never fails the sweep.

A failure on `dev` that is not transient is not the sweep's: the shared
pipeline's dev fixer (mini-app-polis/.github, "The dev fixer") fixes it in
the failed run itself, as a pull request into `dev`.

## Review

Review holds work handed off and work done. The board process
(ecosystem-standards ADR-0014):

- **Handed off.** Moving a task to Review comes with a comment starting
  `Handed off:` that says what changed, the repo and files, the commit
  message, and whether it is committed yet. A succeeded agent run's result
  comment is one (Agent dispatch).
- **Landed.** A task is closed by a comment starting `Landed:` that names
  the repo, branch, commit and CI result, posted by whoever confirms green
  CI on dev: the sweep itself for a task whose `PR:` line names a pull
  request (agent PRs among them), or a Claude session or Kaiano. The sweep
  marks it complete. A later comment reopens it: the sweep closes a task only while
  `Landed:` is its latest comment, and never reopens one it has closed, so
  a closed task is reopened by hand.
- **Closing out Review.** A session closing out Review checks each
  incomplete task against its own Done when on dev: the change present, CI
  green, and the release out if the task needs one. Landed: post
  `Landed:`. Not landed: move it back to In progress with a comment saying
  what is missing. Can't tell: comment what could not be confirmed, and
  move it to Ready with its `Executor:` line set to `cowork`.
- **Matching.** Work is matched to a task by its Where and Done when, not
  by task ids in commit messages.

Each sweep first posts `Landed:` for pull requests that landed
(`landed.py`). For each incomplete task in Review whose `PR:` line names a
pull request in the organisation
(`https://github.com/mini-app-polis/<repo>/pull/<n>`), it reads the pull
request through GitHub's REST API, as the agent App with a token minted for
that one repository with only read access to pull requests and Actions:

- Merged, and the latest run of the CI workflow (`LANDED_CI_WORKFLOW`,
  default `CI`) on dev for the merge commit succeeded: a comment starting
  `Landed:` naming the repo, the branch, the merge commit and the run.
  Counted in the run report (`Review tasks given Landed:`), and closed by
  the rule below in the same sweep.
- Merged, and that run failed: no comment; named in the run report
  (`merged, CI on dev failed`).
- Merged, and that run still going: nothing until a later sweep.
- Merged, and no such run, a run that ended otherwise (cancelled), or a
  pull request the App cannot read (not installed there): no comment; named
  in the run report (`merged, landing unverified`).
- Not merged: nothing. No PR line: never read or touched.

A task with a `Landed:` comment since it entered Review gets no second one,
whether it is closed or a later comment reopened it. No model is called.

Then it runs the Review check on the tasks in Review (`REVIEW_SECTION`),
from their body, comments and column changes only (`review.py`):

- **Already complete before the check shipped** (marked complete before
  `COMPLETE_CHECK_SINCE`, default `2026-11-05T00:00:00Z`): moved to Complete
  with no check. This is the one-time move of tasks the old pass closed in
  place; after it, the check is the only way into Complete.
- **Latest comment starts with `Landed:`, or marked complete by hand:**
  checked. The latest `Handed off:` comment must answer every Done when item:
  one list item per item, in order, none empty. Done when's items are its own
  list items when it has any, and its sentences otherwise. With no pull
  request, the answers are the evidence (a link, a commit, a run id, or a
  plain statement from the owner). A task marked complete by hand needs its
  `Landed:` too.
  - Passes: moved to Complete (`COMPLETE_SECTION`, default Complete), then
    marked complete. Counted in the run report.
  - Fails: one `Rejected:` comment naming each item not answered (and a
    missing `Landed:`), reopened if it was complete, and moved to In progress
    (`IN_PROGRESS_SECTION`). A mechanical check cannot tell an unclear task
    from unfinished work: a person moves it to Refining when the task itself
    is the problem.
- Any comment after the `Landed:` comment: left open.
- No comment at all since it entered Review (and no `Handed off:` as the last
  comment before the move): missing a handoff. The first sweep to find it so
  posts a `No handoff:` comment and reports it once; while the sweep's own
  `No handoff:` and `Unverified:` comments are the only ones since it entered
  Review, later sweeps only count it ("still awaiting one"). A comment of any
  other kind, or a new move into Review, starts it over. A task whose name is
  blank is reported as a task with no name, with a link to it, instead.
- No `Landed:` comment more than `REVIEW_UNVERIFIED_HOURS` (default 24) after
  it entered Review: unverified. The first sweep to find it so posts an
  `Unverified:` comment and reports it once; while that comment is still the
  latest, later sweeps only count it ("still awaiting Landed:"). A later
  comment of any kind starts it over.

A task entered Review at its latest move into the column, or at its creation
when it has none. The lists give the task id and title, and make the run
WARN; no report line prints a blank title. No model is called. A board
missing the Review, Complete or In progress column skips the check, with a
warning.

## Who does a task

A task's executor is its `Executor:` line, the last line of the template
block, after `Blocked by` (`executor.py`). The values are `agent` and the
shared contract's executors (`mini_app_polis.api.contract.RefiningExecutor`):

| Executor | Who | Tag | Assigned |
|---|---|---|---|
| `agent` | a headless run with only the task and the repositories it names | none | Kaiano |
| `cowork` | a working session with Kaiano: his repositories, the board, Railway, his machine, his decisions | `cowork` | Kaiano |
| `person` | Kaiano alone: consoles behind his login, accounts, physical checks | `person` | Kaiano |

The line is the source of truth, because anyone who writes a task's body
can set it: a working session, the refiner, a source. The tag and the
assignment follow from it, and this cog is their only writer. Every sweep,
before it judges the board, brings up to `STEP_LIMIT` open tasks into step:

- a task with no line gets one, written from its tag (no tag is `agent`),
  into its rich body so its formatting survives;
- the executor tag is added or removed to match the line;
- every task is assigned to Kaiano, whoever does the work: he owns every
  task on the board.

Each change is named in the run report (`executor kept in step`; with
`REFINE_AUTO_READY` off, `executor out of step`, and nothing is written).
None of it counts as a change to the task: the refining fingerprint leaves
the line out and counts the executor once, so a task is not refined again
for it. A line that names no executor is left for the writer to fix.

An executor never blocks: a cowork or person task is held to the definition
of ready like any other and moves to Ready when it passes. Dispatch takes
only `agent` tasks, and counts each other task it passes over in the run
report (`agent_skipped_executor_cowork`, `agent_skipped_executor_person`).
The refiner proposes an executor for a task the agent cannot do, and
refining writes it into the line; an executor a task already has is never
replaced. A task this cog creates gets its line from its source's labels,
and is assigned to Kaiano whatever its executor.

## Refining

A task that is not ready is sent to task-refiner-cog when its content
differs from what was last sent for refining (the record's
`refined_fingerprint`): at most `REFINE_DISPATCH_LIMIT` a sweep (default 5),
and only when `REFINE_DISPATCH=true`, because each one is a paid run. A job
the API refuses is sent again next sweep. With `REFINE_TIMES` set (times of
day, comma-separated `HH:MM`, e.g. `04:15,05:15`, read in `SWEEP_TIMEZONE`,
default UTC), only the sweep starting within half an hour after one of them
sends any; the others still lint and move tasks. `AGENT_TIMES` does the same
for agent dispatch.

### Sweeping on demand

A sweep can be asked for now, rather than at the next half hour, through
api-kaianolevine-com's `POST /v1/tasks/sweeps` (scope
`tasks.sweeps.create`). It puts the same `task.sweep` message on this cog's
queue, so it runs in line with every other job. Its optional body says what
the sweep should do whatever the time of day:

- no body, or `{}`: the sweep the schedule sends; it refines and dispatches
  only at `REFINE_TIMES` and `AGENT_TIMES`;
- `{"refine": true}`: it counts as the sweep for `REFINE_TIMES`;
- `{"agents": true}`: it counts as the sweep for `AGENT_TIMES`;
- both, for both.

A flag stands in for the clock and nothing else: `REFINE_DISPATCH`,
`REFINE_DISPATCH_LIMIT`, the refiner's monthly cap, `AGENT_DISPATCH`,
`AGENT_DRY_RUN`, `AGENT_TASK_CAP_USD` and `AGENT_MONTHLY_CAP_USD` all apply
as they do to a scheduled sweep. Its run report opens with `sweep requested
on demand` and names the parts asked for.

Two ways to ask:

- From a working session, with common-python-utils' `request-sweep`, as the
  `claude-session` machine:

  ```bash
  doppler run --project owner-session --config prd -- uv run request-sweep --refine --agents
  ```

- From GitHub: the **sweep-now** workflow (Actions → sweep-now → Run
  workflow), with a `refine` and an `agents` checkbox. It calls the
  production API with the `TASK_MANAGER_SWEEP_API_KEY` repository secret,
  the `task-manager-sweep` machine in api-kaianolevine-com's identity
  registry, which may ask for a sweep and, like every fleet machine, post a
  notification, and nothing else.

A refining run the spent budget stopped is reported by the refiner, and the
task's record comes back with that content's fingerprint
(`budget_spent_fingerprint`). While it equals the task's content, the task
is sent again even though it was sent before, within the same limit and at
most once a sweep, so content the budget stopped is refined once there is
budget. A stop for older content is ignored.

A refining lost any other way (a run that crashes, a proposal that never
reaches the board) is sent again too. Sending stamps the record with
`refine_sent_at` and counts the send in `refine_attempts`; the record written
when a refining comes back, applied or not, clears both. While a send is
outstanding the task is counted as `awaiting_refining`. Once it has been
outstanding for 12 hours it is sent again, up to 3 sends of the same content;
after that the task is held and named like any other held task.

The refiner's proposal is applied here (`refine.py`), and only to the content
it was made for:

- The name becomes `<id> · <title>`. A task without an id takes the next
  id in the category of the repositories it names (see Task ids).
- The template block is filled from the proposal, keeping the task's own
  value for any part the proposal left out, and its PR line. The
  proposal's body follows, then the task's original text under
  `Before refining:`, added the first time only.
- The `review` tag comes off.
- A proposed executor goes into the `Executor:` line (and on as a tag),
  unless the task already has one.
- With questions, they are posted as one comment starting
  `Refining questions:` and the task moves to Refining. **Answer in a
  comment:** the answers become part of the task's content, so the next
  sweep sends it to be refined again, answers included.
- Without, it moves to Ready if it now passes, no questions comment on it
  is left unanswered (the sweep's own check), and `REFINE_AUTO_READY` is
  on; to Refining otherwise. A task that still has problems gets one
  comment starting `Refining left this task not ready:` listing them, and
  the run report names them.
- The task is read again after the move: the run report names the column
  it is in, and a move that did not happen is an issue, not a move to Ready.

A refined task is not sent again until someone changes it, so a task
waiting on you costs nothing.

A task that is not ready, has no refining questions out, is not waiting
only on blockers, and is not sent because it is unchanged since it was last
refined is held with nobody asked: nothing happens to it until a person
changes it. Each sweep counts these (`held_without_questions`). The sweep
that first finds a task held names it, with its link, as a notice (`task
newly held with nobody asked`): it is seen rather than silent, but a
standing backlog does not turn every sweep into a WARN. A task that stays
held is counted, not named again, until it changes. The sweep does nothing
to it: it is not moved, sent or commented on.

### Splits

A proposal with children (from a refiner with splitting on) divides its
task, and `split.py` applies it:

- Each child is created as a leaf in the template, with an id numbered
  under its parent's (`DTP-00012-01`; a parent with no id first takes one in
  the category of what its children name), its executor tag, and Blocked by naming the earlier children it waits
  on by id, then any task or date the proposal gave it. It is recorded as
  refined, so the sweep moves it to Ready if it passes rather than sending
  it to be refined again.
- The task becomes their compound task: Done when "`<children>` are done",
  Blocked by every child, Where the children's repositories, Constraints
  "A compound task: no work of its own.", Effort its largest child's. It
  waits in Blocked (`BLOCKED_SECTION`) until they are done.
- **Dry run first.** Unless `REFINE_SPLIT_DRY_RUN=false`, nothing is
  created: the children are posted on the task as one comment starting
  `Proposed split (not created` and named in the run report.
- **A cap.** A split with more children than `REFINE_SPLIT_MAX_CHILDREN`
  (default 25) is reported the same way and not applied.
- **Waits are named.** A child whose title, Done when or body says it
  waits ("waits on", "wait on", "after the … child", in any case) but whose
  proposal names no earlier child and no existing task or date for it to be
  blocked by makes the split inconsistent: created, it would reach Ready
  ahead of what it waits for. Such a split is reported the same way, naming
  each child and what it says, with an issue in the run report, and not
  applied. The check reads the proposal only.
- **A reported split waits on you**, as refining questions do. **Answer in
  a comment** — approve it, or correct it — and the next sweep sends the
  task to be refined again with your answer; with dry run off and the split
  under the cap, that refining creates it. Until then the task is held and
  costs nothing.
- **Questions first.** A proposal with children and questions is not
  split: its questions are posted as one `Refining questions:` comment,
  with the proposed children listed under them (and any child that says it
  waits but names no blocker), and the task moves to Refining as it reads.
  **Answer in a comment**, and the next sweep sends it to be refined again
  with your answers; that refining may then split it.
- **Once.** Each child's external id is its parent, the content the split
  was made for, and its position, so a redelivered proposal creates no
  second set, even one cut short partway.

The shape check (`REFINE_TASK_SHAPES`) and the refiner's splitting
(`REFINER_SPLIT` in task-refiner-cog) are turned on together with this.

## Agent dispatch

An untagged task in Ready is meant for an agent: a headless Claude Code run in
GitHub Actions, in the repository the task names, that opens a pull
request into `dev`. The fleet's automerge takes it into `dev` once every
check on it passes, like any other change, and the promote pull request is
where a person reviews it: the reviewer's findings there hold the promote
until each is resolved (.github's README, "The pull request reviewer"). `dispatch.py` picks the
tasks and `github.py` starts the runs; the workflow itself is the agent
caller in each target repository, from the shared `.github` repository.

Dispatch is triggered by the sweep, not by Asana webhooks: Asana
delivers a webhook at most once and recommends polling beside it, and this
cog has no public endpoint for the webhook handshake, so the sweep is the
one trigger.

After refining, the sweep takes Ready tasks in board order that:

- are not the template task nor from an unswept source (`sources.py`);
- are `agent` tasks (their `Executor:` line, or with no line, no executor
  tag);
- have an Effort `AGENT_EFFORTS` allows (comma-separated; unset means `S`
  only): larger tasks are left for a person;
- name exactly one repository in Where, and that repository has the agent
  caller (`AGENT_WORKFLOW`) with the agent GitHub App installed. The
  repositories with a caller are the ones the agent may change;
- target a repository with no run in flight, and none dispatched to it this
  sweep;
- fit the month: the month's spend, with each run in flight counted at
  `AGENT_TASK_CAP_USD`, plus one more run, stays within
  `AGENT_MONTHLY_CAP_USD`.

Each dispatch records the run in api-kaianolevine-com
(`/v1/tasks/agent-runs`), whose record is the lock on the repository, moves
the task to In progress, then starts the caller with a token for that one
repository that can only start workflows. The run starts on `dev`, or on
the repository's default branch when it has no `dev` (`.github`, which has
only `main`), and its pull request is based on that branch. A run is never retried: one that
fails, hits its budget, cannot be started, or never reports (after
`AGENT_RUN_TIMEOUT_MINUTES`) leaves its task in In progress with a comment,
and nothing dispatches from In progress.

The run's result comes back through the API, and `results.py` applies it. A
run that succeeded puts its pull request on the task's PR line, moves the
task to Review, and posts its `Handed off:` comment: the pull request,
the cost, then the agent's answer to each Done when item, numbered, one list
item per item in the task's order, each with its evidence, which is what the
Review check reads. A run that gave no answers gets the comment without the
list, and the Review check rejects it until a new `Handed off:` answers
each item. One that needs refining goes back to Refining (below). **Applying a result never marks a
task done:** automerge takes the pull request into `dev` once its checks
pass, and the task closes when a `Landed:` comment, which the sweep posts once the pull request is
merged and CI is green on the branch it merged into (`dev`, or `main` for
`.github`), confirms it (Review).

The trigger is the sweep, not Asana webhooks. Asana delivers webhook
events at most once and recommends polling as a fallback, and this cog has
no public endpoint for the webhook handshake, so a poll is needed either
way; an hour's wait does not matter for this work.

`AGENT_DRY_RUN=true` reports what would be dispatched, and the most each
could cost, without writing anything.

### Back to refining

Implementation that finds a task unclear or undetermined sends it back to
refining rather than guessing, including partway through. It is not a
retry: the task reaches Ready again only through refining.

- **An agent run** changes nothing and ends as `needs_refining` with its
  questions. `results.py` moves the task from In progress to Refining, posts
  the questions as one comment starting `Refining questions:`, and records
  the task as having questions. It is not dispatched or refined again until
  you answer in a comment; the next refining reads your answers. The task
  counts once as sent back from Ready.
- **A cowork session** that finds a task unclear midway does the same by
  hand: move the task to Refining, post the questions as one comment
  starting `Refining questions:` (numbered, one per line), and add a
  comment saying what is already done and where (repository, branch, files,
  whether anything is committed). The next sweep reads the task as waiting
  on your answers.

The other way round, a cowork session that refines a task by hand records
it, so its open questions are cleared and the sweep does not send it to
the paid refiner:

```bash
doppler run --config prd -- uv run python -m task_manager_cog.refined 1219828105613597
```

It lints each task as the sweep does and writes its refining record with
the task's current content as refined; it never writes the board.
`--awaiting-owner` records each task as waiting on its owner instead, as if
its refining had asked questions: it is held, and the comments after its
last `Refining questions:` comment or reported split are read as answers.
`--dry-run` prints what it would record. A gid that is not an open task
is refused.

## Task ids

A task's id says what it is for: a category prefix and a five-digit number
from that prefix's own sequence, `<PREFIX>-<NNNNN>` (`DTP-00012`). The
category comes from the repositories the task's Where names, through the map
in `src/task_manager_cog/categories.yaml`: when they are all in one category,
that one; when they span categories, none is in the map, or there is no
Where, `UNK`. Adding a repository or a category is a change to that file.

A task filed under a compound task, or created by a split, is numbered under
its parent whatever its own repository: `<parent id>-<YY>` (`DTP-00012-01`,
`VN-3-01`). An id never changes once minted, and this cog is the only one
that mints them.

A task typed with `/task`, or a voice note, that names no repository is
created with its title and no id, since nothing yet says which category it
belongs to. A sweep with refining on runs straight after it, under the same
`REFINE_DISPATCH`, limit and caps as any sweep, and the refining that settles
its Where gives it its id. Until one does (its questions are still open, say)
it stays without one, so `UNK` is only for a refined task whose Where fits no
single category. The API is told of the task when it is made and again when it
has its id.

Ids minted before this scheme keep their form everywhere: `MINI-1112`,
`VN-3`, `INF-2`, `ROT-4`, `DEEJ-7`. A new number in an old prefix follows on
from them (after `MINI-1132` comes `MINI-01133`). `VN` and `DEEJ` are no
longer minted; `INF` gave way to `INFRA`.

Where a task came from is no longer in its id. compose.py writes it as the
template's last line, `Source: <source>`, and nothing changes it afterwards;
api-kaianolevine-com keeps a record of every request (`/v1/tasks/requests`),
told here which id each became.

## Sources

| Source            | Id                            | Minted here | Swept |
|-------------------|-------------------------------|-------------|-------|
| `manual`          | by category                   | yes         | yes   |
| `voicenote`       | by category, at refining when it names no repository | yes | yes |
| `discord`         | by category, at refining when it names no repository | yes | yes |
| `github-issue`    | `<repo>#<n>`                  | no          | yes   |
| `secret-rotation` | `ROT-<NNNNN>`                 | yes         | no    |
| `infra-apply`     | `INFRA-<NNNNN>`               | yes         | no    |
| `codebase-review` | by category                   | yes         | yes   |

A request may name a `parent_id`: the task is created as that task's subtask
on the board and numbered under it. A parent that is not on the board is
reported in the run report, and the task is filed at the top level instead.

The sweep leaves a task to a person by its `Source:` line, not its prefix: a
secret's rotation or an infra apply step is never refined or dispatched,
while infra code filed by hand (also `INFRA-`) is refined and dispatched like
any other. A task filed before the `Source:` line is judged by its prefix,
`ROT` or `INF`, as before.

A `discord` task is one the owner typed with `/task` in his Discord channel,
filed as typed: refining writes its title and fills its template like any
other task's.

A `manual` task is one filed by hand from a working session, through
common-python-utils' `file-task` command as the `claude-session` machine.
Its key is `manual.<key>`, so filing it again creates nothing new, and who
works it comes from the draft's labels into its `Executor:` line.

An `infra-apply` task is a step the infra apply job found that only a person
can finish, such as confirming an SNS subscription email. It is filed with the
`person` label, so it waits for a person: the sweep neither refines it nor
dispatches it to an agent.

A `codebase-review` task holds what one review of a repository, or of the
whole ecosystem, found. The reviewer files it with the whole template filled
in and the `cowork` label, so the owner goes through it in a working session
and no agent picks it up.

`src/task_manager_cog/sources.py` is the table; the request contract in
common-python-utils (`mini_app_polis.api.contract.TaskCreateRequest`) is the
shape a source sends.

## Layout

```
src/task_manager_cog/
  worker.py     Lambda entrypoint: read the message, create the task once
  compose.py    draft → title, body and tags
  ids.py        reading ids in use, minting the next, naming the task
  minted.py     telling the API which task a request became, and its id
  categories.py which category a task's id takes, from categories.yaml
  sources.py    the sources, their fixed prefixes, and which are swept
  board.py      the Asana project, and the only Asana calls
  sweep.py      the sweep: lint the board, move what is ready
  split.py      applying a split: the children, then the compound task
  refined.py    recording tasks refined by hand in a working session
  lint.py       the definition of ready
  registry.py   the fleet's repositories, from ecosystem.yaml
  records.py    refining records: fingerprints, verdicts, sent back from Ready
  refine.py      applying a refiner's proposal to the board
  dispatch.py   dispatching an agent for each Ready task it can take
  github.py     the agent GitHub App: is there a caller, start it
  results.py    applying an agent run's result to the board
  update.py     applying an update to a task: a comment, and a column
```

## Running locally (DOC-013)

**Prerequisites:** Python ≥ 3.14, [uv](https://docs.astral.sh/uv/), and the
[Doppler CLI](https://docs.doppler.com/docs/install-cli). Secrets come from
this repo's own Doppler `dev` config; nothing reads a `.env` file, and local runs
never use `prd`. `.env.example` lists the names read.

```bash
git clone git@github.com:mini-app-polis/task-manager-cog.git
cd task-manager-cog
doppler setup                              # reads doppler.yaml: mini-app-polis-ecosystem / dev
uv sync --all-extras
uv run pre-commit install
uv run pre-commit run --all-files
```

**Run one message** through the worker, as the queue would deliver it. Outside
production board writes are off, so this logs the task it would have created
and touches nothing:

```bash
cat > /tmp/task-message.json <<'JSON'
{"type": "task.create", "version": 1, "payload": {"source": "voicenote", "external_id": "voicenote.local-test", "draft": {"title": "Local test", "labels": ["test"]}}}
JSON
doppler run -- uv run python -c 'import sys; from task_manager_cog.worker import process_message; process_message(open(sys.argv[1]).read(), run_id="local")' /tmp/task-message.json
```

Setting `ASANA_ENABLED=true` in your shell makes that run create the task on
the real board.

**See every task's verdict** without moving anything. The board exists
only in production, so this reads it with the `prd` config, and never
writes:

```bash
doppler run --config prd -- uv run python -m task_manager_cog.sweep
```

## Running tests

Two layers, run in one pytest invocation: `tests/unit/` and
`tests/integration/`. The integration suite invokes `lambda_handler` end to
end on SQS events, with Asana, the ecosystem registry and
api-kaianolevine-com stubbed at the HTTP boundary by respx, so it needs
nothing provisioned. It covers redelivery (the same message twice makes one
task) and a bad record in a batch (named in `batchItemFailures` while the
rest completes).

```bash
uv run pytest                              # with coverage, as CI runs it
uv run ruff check . && uv run ruff format --check .
uv run mypy src/
```

## Deployment

CI is the canonical pipeline from `mini-app-polis/.github`
(`.github/workflows/ci.yml`): every commit is tested and built into one
Lambda zip, and on `main` that zip is released, deployed to the function in
the `production` environment and verified. There is no development function,
so a commit on `dev` is tested and built, and its deploy and verify stages
skip development and say so. A failed stage is recovered by re-running it in
the same run ("Re-run failed jobs"), which deploys the same zip. The function, queue, dead-letter queue, alarms and the half-hourly
schedule are declared in `mini-app-polis/infra`, which also supplies the
repository variables `AWS_DEPLOY_ROLE_ARN`, `AWS_REGION` and
`AWS_FUNCTION_NAME`. The schedule puts
`{"type": "task.sweep", "version": 1}` on the queue.

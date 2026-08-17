# Decision: clock-driven Populi re-login is disarmed

**Date:** 2026-08-17
**Requested by:** Travis ("kill it forever")
**Status:** IN FORCE. Re-arming requires the precondition in §4.

## 1. What was happening

Populi was emailing the account holder a "your account was used to log in via
Chrome on Linux" notice roughly four times a day, plus once shortly after every
reboot. The suspicion was an unauthorised session. It was not. It was ours.

`apostles-worker-1` (`python -m app.sync.worker`) runs `_process_student_populi()`
on its 15 minute cycle. Once the `POPULI_RESYNC_HOURS` gate (default 6) elapsed,
it drove the `pac-chromium` headless browser over CDP, filled the Populi login
form with `POPULI_USERNAME` / `POPULI_PASSWORD` from `.env`, and crawled every
current course.

Evidence, worker log 2026-08-17:

```
11:00:19Z INFO:__main__:Populi re-sync for tdayton25@gme.populiweb.com
11:00:24Z [populi sync-all] discovered 3 current courses (3 written)
11:02:10Z Populi re-sync complete: 3 courses, 36 files, gaps_remaining=2
11:02:10Z Cycle complete: 0 students in 111s. Sleeping 900s
```

The Populi notice for that run reported `Aug 17, 2026 4:00am (UTC-07:00)`, which
is 11:00 UTC. Exact match. `pac-chromium` logs show it rendering Populi's PDF
viewer at 11:01:46Z in the same run.

## 2. Why every single cycle triggered a fresh notice

`run_populi_sync_all()` (`app/populi/sync_all_graph.py`) calls
`await context.clear_cookies()` on a brand new browser context before the
`login` node runs. No session is ever persisted or reused, so Populi correctly
classified every re-sync as a first-time sign-in from an unrecognised device and
sent the security email. The cadence was the symptom; the throwaway cookie jar
was the cause.

One login per cycle, not one per course: the graph logs in once and fans out
over all current courses on the same context.

## 3. What changed

`app/sync/worker.py`:

* New flag `POPULI_AUTO_RESYNC`, default `"0"`. Fail closed.
* `_process_student_populi()` returns immediately when the flag is off.
* `sync_loop()` skips the whole all-students Populi pass when the flag is off,
  so the Mongo sweep does not run either.
* `.env` carries an explicit `POPULI_AUTO_RESYNC=0` with a comment, so the
  disarmed state is visible where the credentials are, not only in code.

The same patch is applied to the two sibling copies of this worker so the
behaviour cannot come back by starting a different stack:
`/mnt/projects/dev/NYU-Student-Accelerator` (worker service defined in compose,
`.env` holds the same Populi credentials) and `/mnt/projects/dev/gamify-populi`
(no Populi credentials in `.env`, so it was already fail closed, patched anyway).

Verified after rebuild and container recreate: `POPULI_AUTO_RESYNC=False` inside
`apostles-worker-1`, and the following cycle completed in 0s with no
`Populi re-sync` line, against 111s with a login before the change.

## 4. What is NOT affected, and what re-arming requires

Still live: the sync that runs when a student actually logs in through the
portal (`app/api/portal.py` to `post_auth_graph`), and the on-demand
`POST /api/sync/extract-content`. Those are logins the student made, so the
Populi notice they generate is correct and expected.

Lost: mid-week drift heal. A professor publishing a new lesson now reaches a
student at that student's next portal login rather than within 6 hours.

Do not re-arm by flipping `POPULI_AUTO_RESYNC=1` on its own. The precondition is
session reuse: persist the Populi cookie jar as a `PortalSession` (the node type
already exists and `app/sync/grade_sync.py:39` reads it), and skip both
`clear_cookies()` and the `login` node while a stored session is still valid.
Only then does a clock-driven heal stop generating a security email per pass.

## 5. Related security note

`POPULI_PASSWORD` sits in plaintext in `.env` and is readable from
`docker inspect apostles-worker-1`. Any process that can reach the Docker socket
can read the account holder's Populi password. Moving it to `pass` or a Docker
secret is open, not done here.

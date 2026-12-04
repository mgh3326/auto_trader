# at-p4-evaluation-watch (unregistered copy)

Runs `scripts/p4_evaluation_watch.py` every 5 minutes on pi (hk 8361). The
state file lives in `/root/at-run/p4_evaluation_watch` (mounted at `/app/tmp`) so
the episode de-dup survives the disposable container.

This directory is a copy. It is not registered in the Dagu coordinator, and
nothing in this repository schedules it. Registration is a design-session step
after this change is merged.

The gate `P4_EVALUATION_WATCH_ALERT_ENABLED=true` is set on the `docker run`
line. Without it the script exits 0 without reading the database or sending
anything. Remove the `-e` flag to keep the watch silent.

## Known limitation

A manual `manage-only` pilot run writes the same income snapshot as a full run,
so the watch counts that slot as evaluated even though entry decisions were
skipped (operator decision, ESC 746511 answer B). Scheduled runs are `run-once`.
A fix needs a pilot-side marker, which this watch does not add (no P4 change).

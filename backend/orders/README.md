# Orders: maintenance reopening

While `maintenance_mode` is on, checkout and payment verification are refused,
and a signed payment capture is recorded without being applied. Once the flag
is cleared, the scheduled `drain_recorded_captures` command replays those
recorded captures automatically: it is installed into the live beat schedule
at startup and uses the same idempotent handler as a live delivery.

The operator's manual reopening step is:

```bash
python manage.py replay_maintenance_captures
```

Use `--dry-run` to list the event ids first. The command is a thin wrapper over
the same replay core as the scheduled drain, so it is idempotent and safe to
repeat: already-applied or refused rows are skipped, and a malformed row is
logged and left recorded without blocking the rest of the backlog.

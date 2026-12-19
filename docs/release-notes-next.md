# Next release

## Jobs

- A finished job keeps its last log lines when another write happens at the
  same moment, including the job's own heartbeat. They were saved in one
  attempt that gave up at once if the database was busy, so a job's activity
  could show none of its logs. They now wait up to half a second for the
  database; the job's completion, saved right after, already waited for it.

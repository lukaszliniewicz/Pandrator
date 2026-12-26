"""Job kinds that the worker lanes and the session fence treat specially.

The sets, and the rule for which queued job the main lane takes first, live in
this leaf module so the worker loop, the fence in ``JobQueue``, the enqueuers
and the work projection read one definition. ``job_handler_domains``
re-exports them as the domain registration's public names.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta

# Jobs a person waits on briefly. Each worker process also runs a lane that
# claims only these, so an export never queues behind a long generation in
# another project. A subtitle-evidence request belongs here because it is a
# few seconds of re-transcription that is useless once the answer is stale: it
# must not wait behind the render it is meant to support. A timing repair
# preview is an estimate wanted before deciding on a repair: it reads a
# finished run and writes nothing, so it must not queue behind other
# projects' speech jobs. Like the other non-beside kinds it keeps its session
# key and still waits for its own project's unfinished work, which keeps what
# it reads (active revision, takes, repair jobs) from changing under it. The
# lane runs one job at a time, so a long book's preview, about a minute per
# 480 blocks, delays exports in that process meanwhile. Preparing a speech plan
# with final-unit optimisation is here so that preparing other languages does
# not wait for a voice run; a long book's preparation delays exports in the
# same way. It claims the card when its language model runs on this machine.
# PANDRATOR_DELIVERY_LANE=0 turns the lane off.
DELIVERY_LANE_JOB_KINDS = frozenset({
    "export.create",
    "export.variant",
    "export.comparison",
    "output.mix_preview",
    "session.bundle.export",
    "project.exports.bundle",
    "subtitle.evidence",
    "generation.repair-preview",
    "speech.prepare",
})

# Kinds that may run beside a different job in their own session. The session
# fence in ``JobQueue._next_claimable_job_id`` keeps every other queued job
# behind a running one in its session; these jobs only wait for another job of
# the same set, and their own resource keys still have to be free. Evidence is
# read-only beside a render: it registers its own audio clip and transcript
# (never a singleton session role) and reads the subtitle revision and media it
# was pinned to, so a running render cannot invalidate its input.
SESSION_BESIDE_JOB_KINDS = frozenset({"subtitle.evidence"})

# The main lane takes quick jobs (``Job.quick``) before others: narration
# segmentation, and a run of at most this many passages named one by one.
QUICK_PASSAGE_LIMIT = 25
# A job that has waited this long is not overtaken any more.
QUICK_OVERTAKE_LIMIT = timedelta(minutes=15)


def is_quick_selection(named_segment_ids: Collection[str] | None) -> bool:
    return 0 < len(named_segment_ids or ()) <= QUICK_PASSAGE_LIMIT


def main_claim_rank(
    *, quick: bool, created_at: datetime, behind_own_session: bool, now: datetime
) -> int:
    """Where a queued job stands before age is compared; lower goes first.

    ``JobQueue._next_claimable_job_id`` spells the same rule in SQL.
    ``behind_own_session`` says that older work of its session is unfinished,
    which a quick job never overtakes.
    """
    if created_at <= now - QUICK_OVERTAKE_LIMIT:
        return 0
    return 1 if quick and not behind_own_session else 2

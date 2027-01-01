"""Job kinds that the worker lanes and the session fence treat specially.

The sets and limits live in this leaf module so the worker loop, the claim
order and fence in ``JobQueue``, the enqueuers and the work projection read
one definition. ``job_handler_domains``
re-exports them as the domain registration's public names.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import timedelta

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
# A waveform and a short audio preview are read from one finished audio file and
# written as new files, a few seconds each, while a person waits on a sound or a
# segment. Like the other non-beside kinds they keep their session key, so they
# still wait for their own project's unfinished work, but they must not queue
# behind another project's voice run. video.preview stays out: it can take many
# minutes. PANDRATOR_DELIVERY_LANE=0 turns the lane off.
DELIVERY_LANE_JOB_KINDS = frozenset(
    {
        "export.create",
        "export.variant",
        "export.comparison",
        "output.mix_preview",
        "session.bundle.export",
        "project.exports.bundle",
        "subtitle.evidence",
        "generation.repair-preview",
        "speech.prepare",
        "audio.waveform",
        "audio.preview",
    }
)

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

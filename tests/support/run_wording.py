"""The pass over a run's words, with a run of its own as the program has it."""

from sqlalchemy import func, select

from pandrator.web.cast import plan_blocks
from pandrator.web.db.models import GenerationRun


def optimize_in_run(
    handlers, session_id, segment_ids, texts, settings, cancel_event, progress, **options
):
    """Ask for the words of these passages as a run over their plan revision does."""
    with handlers.database.immediate_session() as session:
        block = plan_blocks.block_by_id(session, segment_ids[0])
        earlier = session.scalar(
            select(func.max(GenerationRun.sequence_number)).where(
                GenerationRun.session_id == session_id
            )
        )
        run = GenerationRun(
            session_id=session_id,
            plan_revision_id=block.plan_revision_id,
            sequence_number=(earlier or 0) + 1,
        )
        session.add(run)
        session.flush()
        run_id = run.id
    return handlers._optimize_generation_texts(
        session_id,
        segment_ids,
        texts,
        settings,
        cancel_event,
        progress,
        generation_run_id=run_id,
        **options,
    )

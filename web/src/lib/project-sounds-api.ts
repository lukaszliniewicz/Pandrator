import { apiJson, ApiMutationAttempt } from './api';

export type SoundAnchor = {
  kind:
    | 'before_segment'
    | 'after_segment'
    | 'source_time'
    | 'after_word'
    | 'next_pause';
  segment_id?: string;
  time_seconds?: number;
  quote?: string;
  occurrence?: number;
  start?: number;
  end?: number;
};
export type SoundPlayback = {
  mode: 'insert' | 'overlay';
  offset_ms: number;
  gain_db: number;
  trim_start_seconds: number;
  trim_end_seconds?: number;
  fade_in_ms: number;
  fade_out_ms: number;
};
export type ProjectSoundCue = {
  logical_id: string;
  variant_id: string;
  anchor: SoundAnchor & {
    resolution?: { status?: string; reason?: string; shift_ms?: number };
  };
  playback: SoundPlayback;
  included: boolean;
  placement_status: 'ready' | 'needs_placement';
  sound: {
    name: string;
    artifact_id: string | null;
    duration_seconds: number | null;
    status: string;
  };
};
export type ProjectSoundPlan = {
  session_id: string;
  revision: number;
  plan_id: string | null;
  speech_plan_revision_id: string | null;
  cues: { items: ProjectSoundCue[]; next_cursor: string | null };
};
export function publicSoundAnchor(anchor: SoundAnchor): SoundAnchor {
  if (anchor.kind === 'source_time')
    return { kind: anchor.kind, time_seconds: anchor.time_seconds ?? 0 };
  if (anchor.kind === 'before_segment' || anchor.kind === 'after_segment')
    return { kind: anchor.kind, segment_id: anchor.segment_id };
  return {
    kind: anchor.kind,
    segment_id: anchor.segment_id,
    quote: anchor.quote,
    occurrence: anchor.occurrence,
    ...(anchor.start !== undefined
      ? { start: anchor.start, end: anchor.end }
      : {})
  };
}
const base = (id: string) => `/sessions/${encodeURIComponent(id)}/sound-plan`;
export function projectSounds(
  id: string,
  cursor?: string,
  segmentIds?: string[]
) {
  const query = new URLSearchParams({ limit: segmentIds ? '100' : '40' });
  if (cursor) query.set('cursor', cursor);
  segmentIds?.forEach((segmentId) => query.append('segment_id', segmentId));
  return apiJson<ProjectSoundPlan>(`${base(id)}?${query}`);
}
export function changeProjectSound(
  id: string,
  revision: number,
  cue: {
    variant_id: string;
    /** Left out, a sound keeps its place and what is known of it. */
    anchor?: SoundAnchor;
    playback: SoundPlayback;
    included: boolean;
  },
  logicalId?: string,
  attempt = new ApiMutationAttempt()
) {
  const path = `${base(id)}/cues${logicalId ? `/${encodeURIComponent(logicalId)}` : ''}`;
  const body = { expected_revision: revision, ...cue };
  return apiJson<{ revision: number; cue: ProjectSoundCue }>(path, {
    method: logicalId ? 'PATCH' : 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...attempt.headersFor(path, body)
    },
    body: JSON.stringify(body)
  });
}
export function removeProjectSound(
  id: string,
  revision: number,
  logicalId: string
) {
  const path = `${base(id)}/cues/${encodeURIComponent(logicalId)}`;
  return apiJson<{ revision: number }>(path, {
    method: 'DELETE',
    headers: {
      ...new ApiMutationAttempt().headersFor(path, { revision }),
      'If-Match': String(revision)
    }
  });
}
/** Bring back the sounds as they were in an earlier version of the plan. */
export function restoreProjectSounds(
  id: string,
  revision: number,
  planId: string
) {
  const path = `${base(id)}/restore`;
  const body = { expected_revision: revision, source_plan_id: planId };
  return apiJson<{ revision: number }>(path, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...new ApiMutationAttempt().headersFor(path, body)
    },
    body: JSON.stringify(body)
  });
}
export const soundPlacementLabel = (anchor: SoundAnchor) => {
  if (anchor.kind === 'source_time')
    return `At ${(anchor.time_seconds ?? 0).toFixed(2)} s`;
  if (anchor.kind === 'after_word') return `After “${anchor.quote}”`;
  if (anchor.kind === 'next_pause') return `Next pause after “${anchor.quote}”`;
  return anchor.kind === 'before_segment' ? 'Before segment' : 'After segment';
};
const PLACE_REASONS: Record<string, string> = {
  anchor_segment_unavailable: 'Its passage is not in this speech plan.',
  missing_active_take: 'Its passage has no recording yet.',
  active_take_unavailable: 'The recording of its passage cannot be used.',
  ambiguous_active_take: 'Its passage has more than one chosen recording.',
  spoken_transcript_unavailable:
    'The recording does not say which words were spoken.',
  spoken_transcript_mismatch:
    'The words of its passage have changed since they were recorded.',
  spoken_quote_mismatch: 'These words are not spoken in the recording.',
  quote_word_boundary_ambiguous:
    'The end of these words could not be found in the recording.',
  empty_analysis_crop:
    'The end of these words could not be found in the recording.',
  no_safe_quiet_gap:
    'There is no quiet moment after these words. Play the sound over the speech, or choose another place.'
};
/** Why a sound has no place in the recording, and what helps. */
export function missingPlaceText(cue: ProjectSoundCue): string {
  const reason = cue.anchor.resolution?.reason ?? '';
  if (PLACE_REASONS[reason]) return PLACE_REASONS[reason];
  return ['after_word', 'next_pause'].includes(cue.anchor.kind)
    ? 'Its words have not been found in the recording yet.'
    : 'Its passage was changed or is gone. Choose its place again.';
}
export type SoundMixStatus = {
  base_artifact_id?: string | null;
  artifact_id: string | null;
  job_id: string | null;
  status: string;
  sound_plan_revision: number | null;
  /** Why the last try to mix these sounds failed. */
  error?: string | null;
  /** The earlier mix is still there, and a later try to replace it failed. */
  last_error?: string | null;
  /** Sounds that were cut and faded out where the recording ends. */
  shortened_cue_ids?: string[];
};
/** What a person reads about the mix; empty while there is nothing to say. */
export function soundMixText(mix: SoundMixStatus): string {
  const why = mix.error ? ` ${mix.error}` : '';
  if (mix.last_error && ['ready', 'stale'].includes(mix.status))
    return `The sounds could not be mixed again. ${mix.last_error} The earlier mix is still there.`;
  switch (mix.status) {
    case 'inactive':
      return '';
    case 'queued':
    case 'retrying':
      return 'The sounds are waiting to be mixed into the recording.';
    case 'running':
      return 'The sounds are being mixed into the recording.';
    case 'cancel_requested':
      return 'Stopping the mix.';
    case 'ready':
    case 'completed':
    case 'succeeded':
      return mix.shortened_cue_ids?.length
        ? 'Some music or sounds are longer than the recording. They fade out where it ends.'
        : '';
    case 'stale':
      return 'The recording or the sounds have changed since they were mixed. Mix them again.';
    case 'failed':
      return `The sounds could not be mixed into the recording.${why}`;
    default:
      return why
        ? `The recording has no sounds in it yet.${why}`
        : 'The sounds are not in the recording yet.';
  }
}
export const projectSoundMix = (id: string, baseArtifactId?: string) =>
  apiJson<SoundMixStatus>(
    `${base(id)}/mix${baseArtifactId ? `?${new URLSearchParams({ base_artifact_id: baseArtifactId })}` : ''}`
  );
export function runProjectSounds(
  id: string,
  revision: number,
  action: 'render' | 'resolve',
  baseArtifactId?: string,
  attempt = new ApiMutationAttempt()
) {
  const path = `${base(id)}/${action}`;
  const body = {
    expected_revision: revision,
    ...(action === 'render' ? { base_artifact_id: baseArtifactId } : {})
  };
  return apiJson<{
    job_id: string | null;
    status: string;
    artifact_id?: string | null;
  }>(path, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...attempt.headersFor(path, body)
    },
    body: JSON.stringify(body)
  });
}

import { expect, test } from '@playwright/test';
import {
  adoptUpdatedSegment,
  adoptUpdatedSegments,
  isStaleLoad,
  isSuccessorInPlace,
  type SegmentPageState
} from '../src/lib/generation-segment-adoption';
import type { GenerationSegment } from '../src/lib/api-models';

function row(
  id: string,
  ordinal: number,
  extra: Partial<GenerationSegment> = {}
): GenerationSegment {
  return {
    id,
    ordinal,
    revision: 1,
    text: `Sentence ${ordinal + 1}.`,
    status: 'completed',
    node_kind: 'paragraph',
    paragraph_break_after: false,
    source_segment_ids: [ordinal],
    optimized_text: null,
    speech_plan: {},
    optimization_status: 'not_requested',
    optimization_reviewed: false,
    marked: false,
    removed: false,
    takes: [],
    ...extra
  } as GenerationSegment;
}

function take(id: string, status = 'completed') {
  return {
    id,
    generation_segment_id: 'seg-a',
    artifact_id: 'art-1',
    status,
    is_active: true,
    revision: 1,
    created_at: '2026-09-15T00:00:00Z'
  } as GenerationSegment['takes'][number];
}

function page(): SegmentPageState {
  return {
    items: [
      { ...row('seg-a', 0), takes: [take('take-old-1')] },
      row('seg-b', 1)
    ],
    plan_revision_id: 'r1'
  };
}

test('edit-copy adoption swaps rows, adopts the pin, and clears old take IDs', () => {
  const next = adoptUpdatedSegment(page(), 'seg-a', {
    ...row('copy-seg-a', 0),
    plan_revision_id: 'r2',
    previous_segment_id: 'seg-a',
    revision: 1,
    optimized_text: 'Spoken one.',
    status: 'stale'
  });
  expect(next.plan_revision_id).toBe('r2');
  expect(next.items.map((item) => item.id)).toEqual(['copy-seg-a', 'seg-b']);
  const adopted = next.items[0];
  expect(adopted.optimized_text).toBe('Spoken one.');
  expect(adopted.status).toBe('stale');
  // A new segment ID must never inherit the old row's take IDs.
  expect(adopted.takes).toEqual([]);
});

test('a successor block in the pinned revision replaces its row and nothing else', () => {
  const before = page();
  before.items[0] = { ...before.items[0], take_count: 3, marked: true };
  const updated = {
    ...row('seg-a-successor', 0),
    plan_revision_id: 'r1',
    previous_segment_id: 'seg-a',
    revision: 2,
    optimized_text: 'Spoken one.',
    status: 'stale',
    marked: true
  };
  expect(isSuccessorInPlace('r1', 'seg-a', updated)).toBe(true);
  const next = adoptUpdatedSegment(before, 'seg-a', updated);
  expect(next.plan_revision_id).toBe('r1');
  expect(next.items.map((item) => item.id)).toEqual([
    'seg-a-successor',
    'seg-b'
  ]);
  expect(next.items[1]).toBe(before.items[1]);
  const adopted = next.items[0];
  expect(adopted.optimized_text).toBe('Spoken one.');
  expect(adopted.status).toBe('stale');
  // What the response does not describe stays on the row until it is read
  // again; the takes do not, because their IDs belong to the old block.
  expect(adopted.take_count).toBe(3);
  expect(adopted.takes).toEqual([]);
});

test('only a new ID in the pinned revision counts as a successor in place', () => {
  const successor = { ...row('seg-a-successor', 0), plan_revision_id: 'r1' };
  expect(isSuccessorInPlace('r1', 'seg-a', successor)).toBe(true);
  // An edit copy: the whole plan moved to a new revision.
  expect(isSuccessorInPlace('r0', 'seg-a', successor)).toBe(false);
  // An ordinary edit keeps the ID.
  expect(isSuccessorInPlace('r1', 'seg-a-successor', successor)).toBe(false);
  // No pin, nothing to compare with: take the careful path.
  expect(isSuccessorInPlace(null, 'seg-a', successor)).toBe(false);
  expect(
    isSuccessorInPlace('r1', 'seg-a', {
      ...successor,
      plan_revision_id: undefined
    })
  ).toBe(false);
});

test('same-ID edits preserve takes and mark them stale', () => {
  const next = adoptUpdatedSegment(page(), 'seg-b', {
    ...row('seg-b', 1),
    plan_revision_id: 'r1',
    revision: 2,
    optimized_text: 'Spoken two.',
    status: 'stale'
  });
  expect(next.plan_revision_id).toBe('r1');
  expect(next.items.map((item) => item.id)).toEqual(['seg-a', 'seg-b']);
  // Takes are preserved here because the segment ID did not change; the
  // follow-up reload still refreshes the authoritative cloned takes.
  expect(next.items[0].takes.map((item) => item.id)).toEqual(['take-old-1']);
});

for (const mode of ['single', 'batch'] as const) {
  test(`${mode} adoption clears an inherited voice immediately and keeps a returned saved choice`, () => {
    const initial = page();
    const saved = {
      binding: { voice_id: 'deleted-library-voice' },
      display_name: 'Saved recording',
      adapter: 'audio_cpp',
      model: 'saved-model'
    };
    initial.items[0].retained_voice = saved;
    const cleared = row('seg-a', 0, {
      revision: 2,
      voice_id: null,
      voice: null
    });
    const next =
      mode === 'single'
        ? adoptUpdatedSegment(initial, 'seg-a', cleared)
        : adoptUpdatedSegments(initial, [cleared]);
    expect(next.items[0].retained_voice).toBeUndefined();
    expect(initial.items[0].retained_voice).toEqual(saved);
    expect(next.items[0].takes.map((item) => item.id)).toEqual(['take-old-1']);

    const selected = row('seg-a', 0, { revision: 3, retained_voice: saved });
    const restored =
      mode === 'single'
        ? adoptUpdatedSegment(next, 'seg-a', selected)
        : adoptUpdatedSegments(next, [selected]);
    expect(restored.items[0].retained_voice).toEqual(saved);
  });
}

test('batch adoption remaps previous_segment_id and adopts one pin', () => {
  const next = adoptUpdatedSegments(page(), [
    {
      ...row('copy-seg-a', 0),
      plan_revision_id: 'r2',
      previous_segment_id: 'seg-a',
      revision: 1,
      optimized_text: 'Spoken one.',
      status: 'stale'
    }
  ]);
  expect(next.plan_revision_id).toBe('r2');
  expect(next.items.map((item) => item.id)).toEqual(['copy-seg-a', 'seg-b']);
  expect(next.items[0].takes).toEqual([]);
});

test('batch adoption takes successors in the pinned revision beside ordinary edits', () => {
  const next = adoptUpdatedSegments(page(), [
    {
      ...row('seg-a-successor', 0),
      plan_revision_id: 'r1',
      previous_segment_id: 'seg-a',
      status: 'stale'
    },
    { ...row('seg-b', 1), plan_revision_id: 'r1', revision: 2, marked: true }
  ]);
  expect(next.plan_revision_id).toBe('r1');
  expect(next.items.map((item) => item.id)).toEqual([
    'seg-a-successor',
    'seg-b'
  ]);
  expect(next.items[0].takes).toEqual([]);
  expect(next.items[1].marked).toBe(true);
});

test('batch adoption never duplicates a remapped copy ID', () => {
  const next = adoptUpdatedSegments(page(), [
    {
      ...row('copy-seg-a', 0),
      plan_revision_id: 'r2',
      previous_segment_id: 'seg-a',
      revision: 1,
      optimized_text: 'Spoken one.',
      status: 'stale'
    }
  ]);
  const ids = next.items.map((item) => item.id);
  expect(ids).toEqual(['copy-seg-a', 'seg-b']);
  expect(new Set(ids).size).toBe(ids.length);
});

test('batch copies with mixed or missing pins are rejected', () => {
  const mixed = [
    {
      ...row('copy-seg-a', 0),
      plan_revision_id: 'r2',
      previous_segment_id: 'seg-a'
    },
    {
      ...row('copy-seg-b', 1),
      plan_revision_id: 'r3',
      previous_segment_id: 'seg-b'
    }
  ];
  expect(() => adoptUpdatedSegments(page(), mixed)).toThrow(
    /Something went wrong/
  );
  const missing = [{ ...row('copy-seg-a', 0), previous_segment_id: 'seg-a' }];
  expect(() => adoptUpdatedSegments(page(), missing)).toThrow(
    /Something went wrong/
  );
});

test('a delayed older load response is discarded after adoption', () => {
  // Load started at epoch 0; the edit-copy save is adopted at epoch 1.
  const adopted = adoptUpdatedSegment(page(), 'seg-a', {
    ...row('copy-seg-a', 0),
    plan_revision_id: 'r2',
    previous_segment_id: 'seg-a',
    revision: 1,
    optimized_text: 'Spoken one.',
    status: 'stale'
  });
  expect(isStaleLoad(0, 1)).toBe(true);
  expect(isStaleLoad(1, 1)).toBe(false);
  // The store therefore keeps the adopted R2 state: a late R1 page must not
  // reintroduce the stale pin, the old IDs, or the old take IDs.
  const latePage: SegmentPageState = page();
  const kept = isStaleLoad(0, 1) ? adopted : latePage;
  expect(kept.plan_revision_id).toBe('r2');
  expect(kept.items.map((item) => item.id)).toEqual(['copy-seg-a', 'seg-b']);
  expect(kept.items[0].takes).toEqual([]);
});

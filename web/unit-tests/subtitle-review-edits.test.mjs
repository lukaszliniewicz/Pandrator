import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { fileURLToPath, URL } from 'node:url';
import { build, transformSync } from 'esbuild';
import { compileModule } from 'svelte/compiler';

const bundle = await build({
  stdin: {
    contents: `export * from './subtitle-review-drafts';
      export * from './subtitle-review-edits.svelte';
      export { setBrowserIdentity } from './browser-identity';
      export { flushSync } from 'svelte';
      export { effect_root, user_effect } from 'svelte/internal/client';`,
    resolveDir: fileURLToPath(new URL('../src/lib', import.meta.url))
  },
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser',
  plugins: [
    {
      name: 'runes',
      setup(builder) {
        builder.onLoad({ filter: /\.svelte\.ts$/ }, ({ path }) => ({
          contents: compileModule(
            transformSync(readFileSync(path, 'utf8'), { loader: 'ts' }).code,
            { filename: path, generate: 'client' }
          ).js.code
        }));
      }
    }
  ]
});
const review = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

const CUES = 2000;

function largeReview() {
  const segments = Array.from({ length: CUES }, (_, ordinal) => ({
    id: `cue-${ordinal}`,
    ordinal,
    start_ms: ordinal * 1000,
    end_ms: ordinal * 1000 + 900,
    text: `Cue ${ordinal}`
  }));
  return review.cloneReview({
    session_id: 'session',
    primary_artifact_id: 'captions',
    columns: [{ artifact_id: 'captions', document_id: 'doc', segments }],
    rows: segments.map((segment) => ({
      start_ms: segment.start_ms,
      end_ms: segment.end_ms,
      changed: false,
      cells: { captions: [segment] }
    }))
  });
}

test('a burst of typing copies the edited cue only, and undo, unsaved state and the draft stay exact', (t) => {
  const edits = new review.SubtitleReviewEdits();
  const payload = largeReview();
  edits.baseline = review.reviewContent(payload);
  edits.payload = payload;
  let shown;
  const close = review.effect_root(() => {
    review.user_effect(() => {
      shown = edits.dirty;
      if (edits.dirty)
        review.holdReviewDraft('draft', () => ({
          payload: edits.payload,
          baseline: edits.baseline,
          editableArtifactId: 'captions'
        }));
      else review.forgetReviewDraft('draft');
    });
  });
  review.flushSync();
  const cue = () => edits.payload.columns[0].segments[7];
  function type(character) {
    edits.checkpoint();
    cue().text += character;
    review.flushSync();
  }

  const typed = 'twenty-one key presses';
  const stringify = t.mock.method(JSON, 'stringify');
  for (const character of typed) type(character);
  const sizes = stringify.mock.calls.map((call) => call.result.length);
  stringify.mock.restore();
  t.diagnostic(
    `${typed.length} key presses: ${sizes.length} serializations, the largest of ${Math.max(...sizes)} characters`
  );
  assert.ok(sizes.length <= typed.length * 2, `${sizes.length} serializations`);
  assert.ok(Math.max(...sizes) < 1000);
  assert.equal(shown, true);

  // Undo steps back one key press at a time, and keeps the last twenty.
  edits.undo();
  assert.equal(cue().text, 'Cue 7twenty-one key presse');
  assert.equal(edits.payload.rows[7].cells.captions[0].text, cue().text);
  while (edits.undo());
  assert.equal(cue().text, 'Cue 7tw');

  // Typing the saved wording back is not an unsaved change.
  cue().text = 'Cue 7';
  review.flushSync();
  assert.equal(shown, false);
  assert.equal(review.readReviewDraft('draft'), undefined);

  // A cue added by a split is followed too, and is undone with its row.
  edits.checkpoint();
  const halves = ['left', 'right'].map((draft_id) => ({
    ...cue(),
    id: undefined,
    draft_id,
    text: draft_id
  }));
  edits.payload.columns[0].segments.splice(7, 1, ...halves);
  edits.payload.rows[7].cells.captions.splice(0, 1, ...halves);
  type('!');
  type('?');
  assert.equal(shown, true);
  edits.undo();
  assert.equal(cue().text, 'left!');
  edits.undo();
  assert.equal(edits.payload.rows[7].cells.captions.length, 2);
  edits.undo();
  assert.equal(edits.payload.columns[0].segments.length, CUES);
  assert.equal(edits.payload.rows[7].cells.captions[0].id, 'cue-7');

  // The draft holds the edit made just before closing, and nothing later.
  type('!');
  type('?');
  review.settleReviewDraft('draft');
  close();
  cue().text = 'After closing';
  const draft = review.readReviewDraft('draft');
  assert.equal(draft.payload.columns[0].segments[7].text, 'Cue 7!?');
  assert.ok(
    !review.sameReviewContent(
      review.reviewContent(draft.payload),
      draft.baseline
    )
  );

  // An editor that closes after a newer one took its key leaves that draft live.
  const older = () => draft;
  review.holdReviewDraft('draft', older);
  const live = review.readReviewDraft('draft');
  review.holdReviewDraft('draft', () => live);
  review.settleReviewDraft('draft', older);
  review.forgetReviewDraft('draft', older);
  live.payload.columns[0].segments[7].text = 'Still open';
  assert.equal(
    review.readReviewDraft('draft').payload.columns[0].segments[7].text,
    'Still open'
  );

  // Another account never gets a draft, even from an editor still open.
  review.holdReviewDraft('draft', () => draft);
  review.setBrowserIdentity('instance', 'another-user', 1);
  review.settleReviewDraft('draft');
  assert.equal(review.readReviewDraft('draft'), undefined);
});

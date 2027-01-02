import { Buffer } from 'node:buffer';
import { expect, test, type Page, type Route } from '@playwright/test';
import { tinyVideo } from './helpers/tiny-video';

const LINK_ID = '11111111-1111-4111-8111-111111111111';
const PROJECT_ID = '22222222-2222-4222-8222-222222222222';
const ARTIFACT_ID = '33333333-3333-4333-8333-333333333333';
const TARGET_HASH = 'a'.repeat(64);

type SubmissionSummary = {
  submission_id: string;
  status: 'pending' | 'accepted' | 'rejected';
  revision: number;
  change_count: number;
  created_at: string;
  reviewer_label: string | null;
  reviewed_at: string | null;
  rejection_note: string | null;
};

type SubmissionDetail = {
  submission: SubmissionSummary;
  changes: {
    segment_id: string;
    ordinal: number | null;
    start_ms: number | null;
    end_ms: number | null;
    before: string | null;
    after: string;
  }[];
  total: number;
  offset: number;
  limit: number;
  source_unavailable: boolean;
};

function payloadSignature(
  changes: { segment_id: string; text: string }[],
  reviewerLabel: string,
  expectedSourceHash = TARGET_HASH
) {
  const ordered = [...changes].sort((left, right) =>
    left.segment_id < right.segment_id
      ? -1
      : left.segment_id > right.segment_id
        ? 1
        : 0
  );
  return JSON.stringify({
    expected_source_hash: expectedSourceHash,
    changes: ordered,
    reviewer_label: reviewerLabel.trim() || null
  });
}

async function openReview(
  page: Page,
  options: {
    preview?: Record<string, unknown>;
    submissions?: SubmissionSummary[];
    details?: Record<string, SubmissionDetail>;
    logoutStatus?: number;
    storageThrows?: boolean;
  } = {}
) {
  const preview = {
    link_id: LINK_ID,
    project_id: PROJECT_ID,
    label: 'Polish reviewer',
    mode: 'review_translation',
    target_artifact_id: ARTIFACT_ID,
    target_hash: TARGET_HASH,
    document_revision: 1,
    target_is_head: true,
    head_revision: 1,
    total: 1,
    offset: 0,
    limit: 50,
    items: [
      {
        id: 'segment-1',
        ordinal: 0,
        start_ms: 0,
        end_ms: 2000,
        text: 'Original passage.'
      }
    ],
    ...options.preview
  };
  const submissions = [...(options.submissions ?? [])];
  const details = new Map(Object.entries(options.details ?? {}));
  const posts: { headers: Record<string, string>; body: unknown }[] = [];
  await page.addInitScript(
    ({ linkId, projectId }) => {
      sessionStorage.setItem(
        'pandrator-project-link-context',
        JSON.stringify({
          id: linkId,
          csrf: 'csrf-token',
          mode: 'review_translation',
          projectId,
          rootSessionId: projectId,
          label: 'Polish reviewer'
        })
      );
    },
    { linkId: LINK_ID, projectId: PROJECT_ID }
  );
  if (options.storageThrows) {
    await page.addInitScript(() => {
      Object.defineProperty(window, 'localStorage', {
        configurable: true,
        get() {
          throw new DOMException('Storage access is denied.', 'SecurityError');
        }
      });
    });
  }
  const submissionsRoute = new RegExp(
    `/api/v1/public-links/${LINK_ID}/submissions(?:/[^/?]+)?(?:\\?.*)?$`
  );
  await page.route(submissionsRoute, async (route: Route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (request.method() === 'POST') {
      const body = request.postDataJSON() as {
        changes: { segment_id: string; text: string }[];
        reviewer_label: string | null;
      };
      posts.push({
        headers: request.headers(),
        body
      });
      const summary: SubmissionSummary = {
        submission_id: '44444444-4444-4444-8444-444444444444',
        status: 'pending',
        revision: 1,
        change_count: body.changes.length,
        created_at: '2026-12-14T12:00:00Z',
        reviewer_label: body.reviewer_label,
        reviewed_at: null,
        rejection_note: null
      };
      submissions.unshift(summary);
      details.set(summary.submission_id, {
        submission: summary,
        changes: body.changes.map((change, index) => ({
          segment_id: change.segment_id,
          ordinal: index,
          start_ms: 0,
          end_ms: 2000,
          before: 'Original passage.',
          after: change.text
        })),
        total: body.changes.length,
        offset: 0,
        limit: 50,
        source_unavailable: false
      });
      await route.fulfill({ json: summary });
      return;
    }
    const match = /\/submissions\/([^/?]+)/.exec(url.pathname);
    if (match) {
      const detail = details.get(match[1]);
      if (!detail) {
        await route.fulfill({
          status: 404,
          json: { error: { code: 'submission_not_found', message: '' } }
        });
        return;
      }
      await route.fulfill({ json: detail });
      return;
    }
    await route.fulfill({
      json: { items: submissions.slice(0, 1), offset: 0, limit: 1 }
    });
  });
  await page.route(
    new RegExp(`/api/v1/public-links/${LINK_ID}/review(?:\\?.*)?$`),
    (route) => route.fulfill({ json: preview })
  );
  await page.route(
    new RegExp(`/api/v1/public-links/${LINK_ID}/logout$`),
    (route) => {
      if ((options.logoutStatus ?? 204) === 204) {
        return route.fulfill({ status: 204 });
      }
      return route.fulfill({
        status: options.logoutStatus,
        json: {
          error: {
            code: 'logout_failed',
            message: 'Logout failed.',
            details: null,
            request_id: 'logout-test'
          }
        }
      });
    }
  );
  await page.route('**/api/v1/auth/status', (route) =>
    route.fulfill({
      json: {
        authenticated: false,
        csrf_token: null,
        instance_id: 'review-test',
        installation: {
          collaboration_enabled: false,
          revision: 0
        },
        public_links: { enabled: false, configured: false },
        initialized: false,
        remote_access: false,
        security_warning: ''
      }
    })
  );
  await page.goto(`/share/${LINK_ID}/review`);
  await expect(
    page.getByRole('heading', { name: 'Review subtitle translation' })
  ).toBeVisible();
  return { preview, submissions, details, posts };
}

test('keeps a review draft across reload, loads a file only when it matches and clears it after submitting', async ({
  page
}) => {
  const fixture = await openReview(page);
  const passage = page.getByLabel('Translation passage 1');
  await expect(passage).toHaveValue('Original passage.');
  await passage.fill('Corrected passage.');
  const draft = await expect
    .poll(async () =>
      page.evaluate(
        (linkId) =>
          localStorage.getItem(
            `pandrator-review-draft:${linkId}:${'33333333-3333-4333-8333-333333333333'}`
          ),
        LINK_ID
      )
    )
    .toBeTruthy()
    .then(() =>
      page.evaluate(
        (linkId) =>
          JSON.parse(
            localStorage.getItem(
              `pandrator-review-draft:${linkId}:${'33333333-3333-4333-8333-333333333333'}`
            )!
          ) as {
            submission_key: string;
            changes: { segment_id: string; text: string }[];
          },
        LINK_ID
      )
    );
  expect(draft.changes).toEqual([
    { segment_id: 'segment-1', text: 'Corrected passage.' }
  ]);
  expect(draft.submission_key).toBeTruthy();

  await page.reload();
  await expect(
    page.getByText('Unsent corrections were restored.', { exact: true })
  ).toBeVisible();
  await expect(passage).toHaveValue('Corrected passage.');
  const restored = await page.evaluate(
    (linkId) =>
      JSON.parse(
        localStorage.getItem(
          `pandrator-review-draft:${linkId}:${'33333333-3333-4333-8333-333333333333'}`
        )!
      ) as { submission_key: string; submission_signature: string },
    LINK_ID
  );
  expect(restored.submission_key).toBe(draft.submission_key);
  expect(restored.submission_signature).toBe(
    payloadSignature(
      [{ segment_id: 'segment-1', text: 'Corrected passage.' }],
      ''
    )
  );

  await passage.fill('Changed payload.');
  const rotated = await expect
    .poll(async () =>
      page.evaluate(
        (linkId) =>
          (
            JSON.parse(
              localStorage.getItem(
                `pandrator-review-draft:${linkId}:${'33333333-3333-4333-8333-333333333333'}`
              )!
            ) as { submission_key: string }
          ).submission_key,
        LINK_ID
      )
    )
    .not.toBe(draft.submission_key)
    .then(() =>
      page.evaluate(
        (linkId) =>
          (
            JSON.parse(
              localStorage.getItem(
                `pandrator-review-draft:${linkId}:${'33333333-3333-4333-8333-333333333333'}`
              )!
            ) as { submission_key: string }
          ).submission_key,
        LINK_ID
      )
    );
  expect(rotated).not.toBe(draft.submission_key);

  const fileInput = page.locator('input[type="file"]');
  const fileKey = '88888888-8888-4888-8888-888888888888';
  const fileChanges = [{ segment_id: 'segment-1', text: 'From the file.' }];
  const draftFile = (overrides: Record<string, unknown>) =>
    Buffer.from(
      JSON.stringify({
        link_id: LINK_ID,
        target_artifact_id: ARTIFACT_ID,
        expected_source_hash: TARGET_HASH,
        reviewer_label: 'File reviewer',
        submission_key: fileKey,
        submission_signature: payloadSignature(fileChanges, 'File reviewer'),
        changes: fileChanges,
        ...overrides
      })
    );
  await fileInput.setInputFiles({
    name: 'other-link.json',
    mimeType: 'application/json',
    buffer: draftFile({ link_id: '55555555-5555-4555-8555-555555555555' })
  });
  await expect(page.getByRole('alert').first()).toContainText(
    'made for another review link'
  );
  await expect(passage).toHaveValue('Changed payload.');

  await fileInput.setInputFiles({
    name: 'other-target.json',
    mimeType: 'application/json',
    buffer: draftFile({
      target_artifact_id: '66666666-6666-4666-8666-666666666666'
    })
  });
  await expect(page.getByRole('alert').first()).toContainText(
    'made for another translation target'
  );
  await expect(passage).toHaveValue('Changed payload.');

  await fileInput.setInputFiles({
    name: 'partly-invalid.json',
    mimeType: 'application/json',
    buffer: draftFile({
      changes: [
        { segment_id: 'segment-1', text: 'Must not apply.' },
        { segment_id: '', text: 'broken' }
      ]
    })
  });
  await expect(page.getByRole('alert').first()).toContainText(
    'not a valid translation review draft'
  );
  await expect(passage).toHaveValue('Changed payload.');

  await fileInput.setInputFiles({
    name: 'valid.json',
    mimeType: 'application/json',
    buffer: draftFile({})
  });
  await page.getByRole('button', { name: 'Use the file' }).click();
  await expect(
    page.getByText('Corrections loaded from the file.', { exact: true })
  ).toBeVisible();
  await expect(passage).toHaveValue('From the file.');

  const [download] = await Promise.all([
    page.waitForEvent('download'),
    page.getByRole('button', { name: 'Download unsaved draft' }).click()
  ]);
  const downloadPath = await download.path();
  expect(downloadPath).toBeTruthy();
  const downloaded = JSON.parse(
    await (await import('node:fs/promises')).readFile(downloadPath!, 'utf8')
  ) as Record<string, unknown>;
  expect(downloaded).toMatchObject({
    link_id: LINK_ID,
    target_artifact_id: ARTIFACT_ID,
    expected_source_hash: TARGET_HASH,
    submission_key: fileKey,
    submission_signature: payloadSignature(fileChanges, 'File reviewer'),
    changes: [{ segment_id: 'segment-1', text: 'From the file.' }]
  });

  await page.getByRole('button', { name: /Submit corrections/ }).click();
  await expect(
    page.getByRole('heading', { name: 'Review submitted' })
  ).toBeVisible();
  await expect(
    page.getByRole('region', { name: 'Your latest submission' })
  ).toContainText('From the file.');
  expect(fixture.posts).toHaveLength(1);
  expect(fixture.posts[0].headers['idempotency-key']).toBe(fileKey);
  await expect
    .poll(() =>
      page.evaluate(
        (linkId) =>
          localStorage.getItem(
            `pandrator-review-draft:${linkId}:${'33333333-3333-4333-8333-333333333333'}`
          ),
        LINK_ID
      )
    )
    .toBeNull();
});

test('gives a restored draft a new submission key when its stored key does not match', async ({
  page
}) => {
  await openReview(page);
  const oldKey = '99999999-9999-4999-8999-999999999999';
  await page.evaluate(
    ({ linkId, artifactId, oldKey }) => {
      localStorage.setItem(
        `pandrator-review-draft:${linkId}:${artifactId}`,
        JSON.stringify({
          link_id: linkId,
          target_artifact_id: artifactId,
          expected_source_hash: 'a'.repeat(64),
          reviewer_label: 'Reviewer',
          changes: [{ segment_id: 'segment-1', text: 'Restored changed.' }],
          submission_key: oldKey,
          submission_signature: 'stale-signature'
        })
      );
    },
    { linkId: LINK_ID, artifactId: ARTIFACT_ID, oldKey }
  );
  await page.reload();
  await expect(
    page.getByText('Unsent corrections were restored.', { exact: true })
  ).toBeVisible();
  await expect(page.getByLabel('Translation passage 1')).toHaveValue(
    'Restored changed.'
  );
  const restored = await page.evaluate(
    ({ linkId, artifactId }) =>
      JSON.parse(
        localStorage.getItem(`pandrator-review-draft:${linkId}:${artifactId}`)!
      ) as { submission_key: string; submission_signature: string },
    { linkId: LINK_ID, artifactId: ARTIFACT_ID }
  );
  expect(restored.submission_key).not.toBe(oldKey);
  expect(restored.submission_signature).toBe(
    payloadSignature(
      [{ segment_id: 'segment-1', text: 'Restored changed.' }],
      'Reviewer'
    )
  );
});

test('blocks submission while a corrections file is still being read', async ({
  page
}) => {
  const fixture = await openReview(page);
  const passage = page.getByLabel('Translation passage 1');
  await passage.fill('Submitted before import.');
  await page.evaluate(() => {
    const original = File.prototype.text;
    (window as unknown as { __releaseImport?: () => void }).__releaseImport =
      undefined;
    File.prototype.text = function () {
      return new Promise<string>((resolve, reject) => {
        (window as unknown as { __releaseImport: () => void }).__releaseImport =
          () => original.call(this).then(resolve, reject);
      });
    };
  });
  const fileKey = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
  const fileChanges = [{ segment_id: 'segment-1', text: 'Imported later.' }];
  await page.locator('input[type="file"]').setInputFiles({
    name: 'slow.json',
    mimeType: 'application/json',
    buffer: Buffer.from(
      JSON.stringify({
        link_id: LINK_ID,
        target_artifact_id: ARTIFACT_ID,
        expected_source_hash: TARGET_HASH,
        reviewer_label: 'Reviewer',
        submission_key: fileKey,
        submission_signature: payloadSignature(fileChanges, 'Reviewer'),
        changes: fileChanges
      })
    )
  });
  await expect
    .poll(() =>
      page.evaluate(
        () =>
          typeof (window as unknown as { __releaseImport?: () => void })
            .__releaseImport === 'function'
      )
    )
    .toBe(true);
  const submit = page.getByRole('button', {
    name: /Submit corrections|Loading corrections/
  });
  await expect(submit).toBeDisabled();
  await expect(passage).toHaveValue('Submitted before import.');
  expect(fixture.posts).toHaveLength(0);
  await page.evaluate(() =>
    (window as unknown as { __releaseImport: () => void }).__releaseImport()
  );
  await expect(passage).toHaveValue('Submitted before import.');
  await page.getByRole('button', { name: 'Use the file' }).click();
  await expect(passage).toHaveValue('Imported later.');
  await expect(
    page.getByRole('button', { name: /Submit corrections/ })
  ).toBeEnabled();
  await page.getByRole('button', { name: /Submit corrections/ }).click();
  await expect(
    page.getByRole('heading', { name: 'Review submitted' })
  ).toBeVisible();
  expect(fixture.posts).toHaveLength(1);
  expect(fixture.posts[0].body).toMatchObject({
    changes: fileChanges
  });
});

test('discarding changes clears the stored draft before leaving', async ({
  page
}) => {
  await openReview(page);
  const passage = page.getByLabel('Translation passage 1');
  await passage.fill('Discarded correction.');
  const storageKey = `pandrator-review-draft:${LINK_ID}:${ARTIFACT_ID}`;
  await expect
    .poll(() => page.evaluate((key) => localStorage.getItem(key), storageKey))
    .toBeTruthy();
  await page.getByRole('button', { name: 'Leave review' }).click();
  await expect(page.getByRole('alertdialog')).toBeVisible();
  await page.getByRole('button', { name: 'Discard changes' }).click();
  await expect
    .poll(() => page.evaluate((key) => localStorage.getItem(key), storageKey))
    .toBeNull();
});

test('discarding changes invalidates a pending file import', async ({
  page
}) => {
  await openReview(page, { logoutStatus: 500 });
  const passage = page.getByLabel('Translation passage 1');
  await passage.fill('Discard me.');
  await page.evaluate(() => {
    const original = File.prototype.text;
    (
      window as unknown as { __releaseImport?: () => Promise<void> }
    ).__releaseImport = undefined;
    File.prototype.text = function () {
      return new Promise<string>((resolve, reject) => {
        (
          window as unknown as { __releaseImport: () => Promise<void> }
        ).__releaseImport = () => original.call(this).then(resolve, reject);
      });
    };
  });
  const fileKey = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
  const fileChanges = [{ segment_id: 'segment-1', text: 'Late import.' }];
  await page.locator('input[type="file"]').setInputFiles({
    name: 'late.json',
    mimeType: 'application/json',
    buffer: Buffer.from(
      JSON.stringify({
        link_id: LINK_ID,
        target_artifact_id: ARTIFACT_ID,
        expected_source_hash: TARGET_HASH,
        reviewer_label: 'Reviewer',
        submission_key: fileKey,
        submission_signature: payloadSignature(fileChanges, 'Reviewer'),
        changes: fileChanges
      })
    )
  });
  await expect
    .poll(() =>
      page.evaluate(
        () =>
          typeof (
            window as unknown as { __releaseImport?: () => Promise<void> }
          ).__releaseImport === 'function'
      )
    )
    .toBe(true);
  await page.getByRole('button', { name: 'Leave review' }).click();
  await expect(page.getByRole('alertdialog')).toBeVisible();
  await page.getByRole('button', { name: 'Discard changes' }).click();
  await expect(page.getByRole('alertdialog')).toBeHidden();
  const storageKey = `pandrator-review-draft:${LINK_ID}:${ARTIFACT_ID}`;
  await expect
    .poll(() => page.evaluate((key) => localStorage.getItem(key), storageKey))
    .toBeNull();
  await page.evaluate(async () => {
    await (
      window as unknown as { __releaseImport: () => Promise<void> }
    ).__releaseImport();
    await new Promise((resolve) => setTimeout(resolve, 50));
  });
  await expect(passage).toHaveValue('Original passage.');
  expect(
    await page.evaluate((key) => localStorage.getItem(key), storageKey)
  ).toBeNull();
});

test('storage access denial does not interrupt loading or discarding', async ({
  page
}) => {
  await openReview(page, { storageThrows: true, logoutStatus: 500 });
  const passage = page.getByLabel('Translation passage 1');
  await expect(passage).toHaveValue('Original passage.');
  await passage.fill('Still editable.');
  await expect(
    page.getByRole('button', { name: /Submit corrections \(1\)/ })
  ).toBeVisible();
  await page.getByRole('button', { name: 'Leave review' }).click();
  await expect(page.getByRole('alertdialog')).toBeVisible();
  await page.getByRole('button', { name: 'Discard changes' }).click();
  await expect(page.getByRole('alertdialog')).toBeHidden();
  await expect(passage).toHaveValue('Original passage.');
});

test('keeps the rejection note while paging one submission and clears it for another', async ({
  page
}) => {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(
    page.getByRole('button', { name: 'Sign out', exact: true })
  ).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const headers = { 'X-CSRF-Token': auth.csrf_token };
  const settingsResponse = await page.request.get(
    '/api/v1/admin/public-sharing'
  );
  const settings = await settingsResponse.json();
  if (!settings.enabled) {
    const origin = await page.evaluate(() => location.origin);
    const configured = await page.request.put('/api/v1/admin/public-sharing', {
      headers,
      data: {
        enabled: true,
        public_origin: origin,
        expected_revision: settings.revision
      }
    });
    expect(configured.ok(), await configured.text()).toBeTruthy();
  }
  const created = await page.request.post('/api/v1/sessions', {
    headers,
    data: {
      name: `Sharing note ${crypto.randomUUID()}`,
      workflow_kind: 'audiobook'
    }
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const session = await created.json();
  const firstId = '44444444-4444-4444-8444-444444444441';
  const secondId = '44444444-4444-4444-8444-444444444442';
  const targetId = '33333333-3333-4333-8333-333333333331';
  let selected = { revision: 2, present: 'What Ann wrote first' };
  const summary = (id: string, label: string) => ({
    submission_id: id,
    status: 'pending',
    revision: 1,
    change_count: 75,
    created_at: '2026-12-14T12:00:00Z',
    link_id: '11111111-1111-4111-8111-111111111111',
    link_label: 'Polish reviewer',
    reviewer_label: label,
    reviewer_label_verified: false,
    reviewed_at: null,
    reviewed_by_user_id: null,
    accepted_artifact_id: null,
    rejection_note: null
  });
  await page.route(
    new RegExp(
      `/api/v1/projects/${session.project_id}/link-submissions(?:\\?.*)?$`
    ),
    (route) =>
      route.fulfill({
        json: {
          items: [
            summary(firstId, 'Reviewer A'),
            summary(secondId, 'Reviewer B')
          ],
          offset: 0,
          limit: 25
        }
      })
  );
  await page.route(/\/api\/v1\/link-submissions\/[^/?]+(?:\?.*)?$/, (route) => {
    const url = new URL(route.request().url());
    const match = /\/link-submissions\/([^/?]+)/.exec(url.pathname);
    const id = match?.[1] ?? firstId;
    const offset = Number(url.searchParams.get('offset') ?? '0');
    const label = id === firstId ? 'Reviewer A' : 'Reviewer B';
    const changes = Array.from({ length: 50 }, (_, index) => ({
      segment_id: `segment-${offset + index}`,
      ordinal: offset + index,
      start_ms: 0,
      end_ms: 1000,
      before: `Before ${offset + index}`,
      after: `After ${offset + index}`,
      state: index === 1 ? 'both_changed' : 'free',
      present: index === 1 ? selected.present : `Before ${index}`
    }));
    return route.fulfill({
      json: {
        submission: summary(id, label),
        project_id: session.project_id,
        target_artifact_id: targetId,
        target_hash: TARGET_HASH,
        document_revision: 1,
        target_composition_hash: TARGET_HASH,
        selected_artifact_id: targetId,
        selected_hash: 'b'.repeat(64),
        selected_revision: selected.revision,
        undecided: ['segment-1', 'segment-51'],
        changes,
        total: 75,
        offset,
        limit: 50,
        source_unavailable: false
      }
    });
  });
  await page.goto(`/sessions/${session.id}`);
  await page.getByRole('button', { name: 'Share', exact: true }).click();
  await expect(
    page.getByRole('heading', { name: 'Share and review' })
  ).toBeVisible();
  await page.getByRole('button', { name: 'Submitted corrections' }).click();
  await page.getByRole('button', { name: 'Review changes' }).first().click();
  const note = page.getByLabel('Rejection note (optional)');
  await note.fill('Keep this note while paging.');
  const pages = page.getByRole('navigation', {
    name: 'Submitted correction pages'
  });
  await pages.getByRole('button', { name: 'Next' }).click();
  await expect(page.getByText('Passage 51', { exact: true })).toBeVisible();
  await pages.getByRole('button', { name: 'Previous' }).click();
  await expect(page.getByText('Passage 1', { exact: true })).toBeVisible();
  await expect(note).toHaveValue('Keep this note while paging.');
  await page.getByRole('button', { name: 'Back to submissions' }).click();
  await page.getByRole('button', { name: 'Review changes' }).nth(1).click();
  await expect(note).toHaveValue('');

  // Two sentences were changed by somebody else as well: each waits for a choice.
  const accept = page.getByRole('button', {
    name: 'Accept and use reviewed subtitles'
  });
  const choose = async () => {
    await expect(
      page.getByText(selected.present, { exact: true })
    ).toBeVisible();
    await expect(accept).toBeDisabled();
    await page.getByRole('radio', { name: 'Use this correction' }).check();
    await expect(accept).toBeDisabled();
    await page
      .getByRole('button', { name: 'Keep the present text for the rest' })
      .click();
  };
  await choose();
  await page.route(/\/link-submissions\/[^/]+\/accept$/, (route) => {
    if (selected.revision === 3)
      return route.fulfill({ json: summary(secondId, 'Reviewer B') });
    selected = { revision: 3, present: 'What Ann wrote then' };
    return route.fulfill({
      status: 409,
      json: {
        error: {
          code: 'submission_source_conflict',
          message: 'It has changed.'
        }
      }
    });
  });
  await accept.click();
  // Ann has changed the sentence again, so what was chosen before says nothing about it.
  await expect(page.getByText('It has changed.')).toBeVisible();
  await expect(
    page.getByRole('radio', { name: 'Use this correction' })
  ).not.toBeChecked();
  await choose();
  const sent = page.waitForRequest((request) =>
    request.url().endsWith(`/link-submissions/${secondId}/accept`)
  );
  await accept.click();
  expect((await sent).postDataJSON()).toMatchObject({
    expected_source_hash: 'b'.repeat(64),
    expected_document_revision: 3,
    take: ['segment-1'],
    keep: ['segment-51']
  });
  const finalSettings = await (
    await page.request.get('/api/v1/admin/public-sharing')
  ).json();
  if (!settings.enabled) {
    await page.request.put('/api/v1/admin/public-sharing', {
      headers,
      data: {
        enabled: false,
        public_origin: null,
        expected_revision: finalSettings.revision
      }
    });
  }
});

test('shows the stale-target warning before review and at submission and shows the latest submission on return', async ({
  page
}) => {
  const summary: SubmissionSummary = {
    submission_id: '77777777-7777-4777-8777-777777777777',
    status: 'rejected',
    revision: 2,
    change_count: 1,
    created_at: '2026-12-13T10:00:00Z',
    reviewer_label: 'Reviewer',
    reviewed_at: '2026-12-13T11:00:00Z',
    rejection_note: 'Please use the glossary.'
  };
  await openReview(page, {
    preview: { target_is_head: false, head_revision: 2 },
    submissions: [summary],
    details: {
      [summary.submission_id]: {
        submission: summary,
        changes: [
          {
            segment_id: 'segment-1',
            ordinal: 0,
            start_ms: 0,
            end_ms: 2000,
            before: 'Original passage.',
            after: 'Earlier submitted correction.'
          }
        ],
        total: 1,
        offset: 0,
        limit: 50,
        source_unavailable: false
      }
    }
  });
  const warning =
    'Somebody has changed this translation since your link was made. Send your corrections all the same: the project editor sees both texts where they differ.';
  await expect(
    page.getByRole('alert').filter({ hasText: warning })
  ).toBeVisible();
  const latest = page.getByRole('region', { name: 'Your latest submission' });
  await expect(latest).toContainText('rejected');
  await expect(latest).toContainText('Please use the glossary.');
  await expect(latest).toContainText('Earlier submitted correction.');

  await page.getByLabel('Translation passage 1').fill('Another correction.');
  await expect(
    page.getByRole('alert').filter({ hasText: warning })
  ).toBeVisible();
  await page.getByRole('button', { name: /Submit corrections/ }).click();
  await expect(
    page.getByRole('heading', { name: 'Review submitted' })
  ).toBeVisible();
  await expect(
    page.getByRole('alert').filter({ hasText: warning })
  ).toBeVisible();
});

test('a loaded file keeps what was typed elsewhere and asks about the same passage', async ({
  page
}) => {
  const passage = (number: number) => ({
    id: `segment-${number}`,
    ordinal: number - 1,
    start_ms: number * 1000,
    end_ms: number * 1000 + 900,
    text: `Original ${number}.`
  });
  await openReview(page, {
    preview: { total: 3, items: [1, 2, 3].map(passage) }
  });
  const field = (number: number) =>
    page.getByLabel(`Translation passage ${number}`, { exact: true });
  const loadFile = (changes: { segment_id: string; text: string }[]) =>
    page.locator('input[type="file"]').setInputFiles({
      name: 'corrections.json',
      mimeType: 'application/json',
      buffer: Buffer.from(
        JSON.stringify({
          link_id: LINK_ID,
          target_artifact_id: ARTIFACT_ID,
          expected_source_hash: TARGET_HASH,
          reviewer_label: '',
          submission_key: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb',
          submission_signature: payloadSignature(changes, ''),
          changes
        })
      )
    });
  await field(1).fill('Typed one.');
  await loadFile([{ segment_id: 'segment-2', text: 'File two.' }]);
  await expect(field(2)).toHaveValue('File two.');
  await expect(field(1)).toHaveValue('Typed one.');
  await loadFile([
    { segment_id: 'segment-1', text: 'File one.' },
    { segment_id: 'segment-3', text: 'File three.' }
  ]);
  const question = page.getByRole('alertdialog', {
    name: 'Which text should stay?'
  });
  await expect(question).toContainText('one passage');
  await question.getByRole('button', { name: 'Keep mine' }).click();
  await expect(field(1)).toHaveValue('Typed one.');
  await expect(field(2)).toHaveValue('File two.');
  await expect(field(3)).toHaveValue('File three.');
});

test('a new page of passages opens at its first passage and says where it is', async ({
  page
}) => {
  await openReview(page);
  await page.route(
    new RegExp(`/api/v1/public-links/${LINK_ID}/review(?:\\?.*)?$`),
    (route) => {
      const from = Number(
        new URL(route.request().url()).searchParams.get('offset') ?? 0
      );
      return route.fulfill({
        json: {
          link_id: LINK_ID,
          project_id: PROJECT_ID,
          label: 'Polish reviewer',
          mode: 'review_translation',
          target_artifact_id: ARTIFACT_ID,
          target_hash: TARGET_HASH,
          document_revision: 1,
          target_is_head: true,
          head_revision: 1,
          total: 120,
          offset: from,
          limit: 50,
          items: Array.from(
            { length: Math.min(50, 120 - from) },
            (_, index) => ({
              id: `segment-${from + index + 1}`,
              ordinal: from + index,
              start_ms: null,
              end_ms: null,
              text: `Text ${from + index + 1}.`
            })
          )
        }
      });
    }
  );
  await page.reload();
  const bar = page.getByRole('navigation', { name: 'Translation pages' });
  await expect(bar).toContainText('Passages 1 to 50 of 120');
  await page.evaluate(() => scrollTo(0, document.body.scrollHeight));
  await bar.getByRole('button', { name: 'Next' }).click();
  await expect(bar).toContainText('Passages 51 to 100 of 120');
  await expect(
    page.getByLabel('Translation passage 51', { exact: true })
  ).toBeInViewport();
});

test('the list of links says which ones still work, and why the others do not', async ({
  page
}) => {
  await page.route('**/api/v1/auth/status', async (route) => {
    const response = await route.fetch();
    const status = await response.json();
    await route.fulfill({
      response,
      json: {
        ...status,
        public_links: {
          ...status.public_links,
          configured: true,
          enabled: true
        }
      }
    });
  });
  const link = (
    label: string,
    ended: string | null,
    change: Record<string, unknown> = {}
  ) => ({
    id: crypto.randomUUID(),
    project_id: PROJECT_ID,
    label,
    mode: 'manage_project',
    created_at: '2026-12-01T10:00:00+00:00',
    expires_at: '2126-12-08T10:00:00+00:00',
    revoked_at: null,
    revision: 1,
    target_artifact_id: null,
    target_hash: null,
    target_revision_number: null,
    ended,
    ...change
  });
  await page.route('**/api/v1/projects/*/links', (route) =>
    route.fulfill({
      json: {
        items: [
          link('Working', null),
          link('Late', 'expired', { expires_at: '2026-12-02T10:00:00+00:00' }),
          link('Other password', 'password_changed'),
          link('Taken back', 'revoked', {
            revoked_at: '2026-12-02T10:00:00+00:00'
          })
        ]
      }
    })
  );
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.locator('.app-shell')).toBeVisible();
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const created = await page.request.post('/api/v1/sessions', {
    headers: {
      'X-CSRF-Token': auth.csrf_token,
      'Idempotency-Key': crypto.randomUUID()
    },
    data: {
      name: `Links ${crypto.randomUUID()}`,
      workflow_kind: 'audiobook',
      source_language: 'en'
    }
  });
  const { id } = await created.json();
  await page.goto(`/sessions/${id}`);
  await page.getByRole('button', { name: /^Share/ }).click();
  const row = (label: string) =>
    page.getByRole('listitem').filter({ hasText: label });
  await expect(row('Working')).toContainText('Expires');
  await expect(row('Late')).toContainText('Expired');
  await expect(row('Other password')).toContainText(
    'the password of the person who created it has changed'
  );
  await expect(
    row('Taken back').getByRole('button', { name: /Taken back/ })
  ).toBeDisabled();
  // This project has no translation to review.
  await expect(page.getByLabel('Link access')).toHaveValue('manage_project');
});

test('a video that cannot be played is asked for again, and the prepared copy plays', async ({
  page
}) => {
  await page.route('**/videos/**', (route) =>
    route.request().url().includes('prepared')
      ? route.fulfill({ contentType: 'video/webm', body: tinyVideo() })
      : route.fulfill({ contentType: 'video/webm', body: 'no video' })
  );
  const { preview } = await openReview(page, {
    preview: {
      video_allowed: true,
      video: { content_url: '/videos/original' }
    }
  });
  const alert = page.getByText('Your browser could not play this video.');
  await expect(alert).toBeVisible();
  // An attempt that gets no answer leaves the button for the next one.
  const again = page.getByRole('button', { name: 'Try again' });
  const unreachable = (route: Route) => route.abort();
  await page.route('**/public-links/*/review?**', unreachable);
  await again.click();
  await expect(page.getByRole('alert')).toHaveCount(2);
  await expect(again).toBeVisible();
  await page.unroute('**/public-links/*/review?**', unreachable);
  Object.assign(preview, { video: { content_url: '/videos/prepared' } });
  await again.click();
  const video = page.getByLabel('Video of this translation');
  await expect(video).toHaveAttribute('src', /prepared/);
  await expect
    .poll(() => video.evaluate((element: HTMLVideoElement) => element.duration))
    .toBeGreaterThan(0);
  // Neither message outlasts its cause.
  await expect(page.getByRole('alert')).toHaveCount(0);
});

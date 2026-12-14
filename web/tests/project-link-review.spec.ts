import { Buffer } from 'node:buffer';
import { expect, test, type Page, type Route } from '@playwright/test';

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

async function openReview(
  page: Page,
  options: {
    preview?: Record<string, unknown>;
    submissions?: SubmissionSummary[];
    details?: Record<string, SubmissionDetail>;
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

  const fileInput = page.locator('input[type="file"]');
  const draftFile = (overrides: Record<string, unknown>) =>
    Buffer.from(
      JSON.stringify({
        link_id: LINK_ID,
        target_artifact_id: ARTIFACT_ID,
        expected_source_hash: TARGET_HASH,
        reviewer_label: 'File reviewer',
        submission_key: draft.submission_key,
        changes: [{ segment_id: 'segment-1', text: 'From the file.' }],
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
  await expect(passage).toHaveValue('Corrected passage.');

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
  await expect(passage).toHaveValue('Corrected passage.');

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
  await expect(passage).toHaveValue('Corrected passage.');

  await fileInput.setInputFiles({
    name: 'valid.json',
    mimeType: 'application/json',
    buffer: draftFile({})
  });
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
  expect(fixture.posts[0].headers['idempotency-key']).toBe(
    draft.submission_key
  );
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
    'This subtitle has changed since this link was made. Your corrections may not apply.';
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

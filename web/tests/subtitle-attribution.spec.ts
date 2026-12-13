import { expect, test, type Page } from '@playwright/test';

async function setup(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const headers = { 'X-CSRF-Token': auth.csrf_token };
  const response = await page.request.post('/api/v1/sessions', {
    headers,
    data: {
      name: `Attribution review ${crypto.randomUUID()}`,
      workflow_kind: 'voiceover',
      interface_mode: 'advanced'
    }
  });
  expect(response.ok()).toBeTruthy();
  return { session: await response.json(), principal: auth.principal };
}

async function stubReview(
  page: Page,
  session: { id: string },
  attribution: unknown
) {
  const id = `captions-${session.id}`;
  const record = {
    artifact_id: id,
    role: 'transcription',
    stage: 'transcription',
    version: 1,
    revision: 2,
    revision_id: 'revision-attributed',
    document_id: 'document-attributed',
    language: 'de',
    reviewed: true,
    attribution,
    segment_count: 2,
    state: 'current',
    created_at: '2026-12-13T10:00:00Z'
  };
  const artifact = {
    id,
    session_id: session.id,
    kind: 'srt',
    role: 'transcription',
    state: 'current',
    relative_path: 'captions.srt'
  };
  await page.route(`**/api/v1/sessions/${session.id}/documents`, (route) =>
    route.fulfill({
      json: {
        items: [
          {
            id: record.document_id,
            stage: record.stage,
            language: 'de',
            active_revision_id: record.revision_id,
            created_at: record.created_at,
            revisions: [
              {
                id: record.revision_id,
                revision_number: 2,
                reviewed: true,
                attribution,
                created_at: record.created_at,
                segment_count: 2,
                duration_ms: 5000,
                content_hash: id,
                artifact
              }
            ]
          }
        ]
      }
    })
  );
  await page.route(`**/api/v1/sessions/${session.id}/workflow`, (route) =>
    route.fulfill({
      json: {
        session_id: session.id,
        workflow_kind: 'voiceover',
        workflow_preset: 'voiceover',
        revision: 1,
        sources: [],
        stages: [
          {
            number: 1,
            key: 'transcribe',
            title: 'Transcribe',
            status: 'completed',
            included: true,
            executable: true,
            selected_artifact_id: id,
            artifact
          }
        ]
      }
    })
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/subtitles/catalog`,
    (route) =>
      route.fulfill({ json: { session_id: session.id, items: [record] } })
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/subtitle-evidence?*`,
    (route) => route.fulfill({ json: { items: [] } })
  );
  const segments = [
    {
      id: 'cue-1',
      ordinal: 0,
      revision: 2,
      start_ms: 0,
      end_ms: 2000,
      text: 'Hallo aus der Quelle.',
      speaker: '',
      review_state: 'clear',
      edit_capabilities: {
        ownership: 'exact',
        text: true,
        display_timing: true,
        speaker: true,
        split: true,
        merge: true,
        delete: true
      }
    },
    {
      id: 'cue-2',
      ordinal: 1,
      revision: 2,
      start_ms: 3000,
      end_ms: 5000,
      text: 'Eine zweite Zeile.',
      speaker: '',
      review_state: 'clear',
      edit_capabilities: {
        ownership: 'exact',
        text: true,
        display_timing: true,
        speaker: true,
        split: true,
        merge: true,
        delete: true
      }
    }
  ];
  await page.route(
    `**/api/v1/sessions/${session.id}/subtitles/review?*`,
    (route) =>
      route.fulfill({
        json: {
          session_id: session.id,
          primary_artifact_id: id,
          columns: [
            {
              ...record,
              source_media_artifact_id: null,
              source_media_error: null,
              segments
            }
          ],
          rows: segments.map((segment) => ({
            root_id: segment.id,
            start_ms: segment.start_ms,
            end_ms: segment.end_ms,
            changed: false,
            cells: { [id]: [segment] }
          }))
        }
      })
  );
  return id;
}

test('subtitle review shows a person through the IARF Network', async ({
  page
}) => {
  test.setTimeout(90_000);
  const { session } = await setup(page);
  const id = await stubReview(page, session, {
    actor: { user_id: 'token-user-id', via: 'token', token_id: 'token-1' },
    on_behalf_of: {
      system: 'iarf-network',
      subject: 'wp-user:123',
      name: 'Gudrun',
      written_as: 'person',
      accepted_by: null,
      worker: null
    },
    note: 'Checked against the recording.'
  });

  await page.goto(`/sessions/${session.id}/text?review=${id}`);
  const review = page.getByRole('dialog', { name: 'Compare and refine' });
  await expect(review).toBeVisible();
  await expect(review.getByTestId('revision-attribution')).toHaveText(
    'Gudrun, through the IARF Network'
  );
});

test('subtitle review names the owner for their own bare token write', async ({
  page
}) => {
  test.setTimeout(90_000);
  const { session, principal } = await setup(page);
  const id = await stubReview(page, session, {
    actor: { user_id: principal.user_id, via: 'token', token_id: 'token-1' },
    on_behalf_of: null,
    note: ''
  });

  await page.goto(`/sessions/${session.id}/text?review=${id}`);
  const review = page.getByRole('dialog', { name: 'Compare and refine' });
  await expect(review).toBeVisible();
  await expect(review.getByTestId('revision-attribution')).toHaveText(
    principal.display_name || principal.login_name
  );
});

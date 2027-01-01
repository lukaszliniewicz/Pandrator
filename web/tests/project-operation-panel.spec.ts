import { expect, test, type Page } from '@playwright/test';

/** A project with one language, whose operations each test answers itself. */
async function openLanguages(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': auth.csrf_token },
    data: {
      name: `Export recovery ${crypto.randomUUID()}`,
      workflow_kind: 'subtitles',
      interface_mode: 'advanced'
    }
  });
  expect(created.ok()).toBeTruthy();
  const session = await created.json();
  const branch = {
    id: 'branch-1',
    session_id: 'branch-session-1',
    name: 'German',
    workflow_kind: 'subtitles',
    target_language: 'de',
    source_checkpoint_artifact_id: 'cp-1',
    source_content_hash: 'a'.repeat(64),
    status: 'idle',
    trashed_at: null,
    translation_artifact_id: 'translation-1',
    selected_translation: null,
    translation_status: 'completed',
    active_translation_run_id: null,
    created_at: '2026-12-14T09:00:00+00:00',
    holds: []
  };
  await page.route(
    `**/api/v1/sessions/${session.id}/translation-project*`,
    (route) =>
      route.fulfill({
        json: {
          project: {
            id: 'project-1',
            name: 'Languages',
            source_session_id: session.id,
            source_session_name: session.name,
            source_language: 'en',
            checkpoint_artifact_id: 'cp-1',
            checkpoint_role: 'correction',
            checkpoint_revision_id: 'rev-1',
            checkpoint_created_at: '2026-12-14T09:00:00+00:00',
            source_content_hash: 'a'.repeat(64),
            revision: 1,
            created_at: '2026-12-14T09:00:00+00:00',
            branches: [branch]
          },
          setup: null,
          setup_state: 'none',
          setup_blocked_reason: null,
          correction_checkpoint_artifact_id: 'cp-1',
          source_checkpoint_artifact_id: 'cp-1'
        }
      })
  );
  await page.route(
    '**/api/v1/translation-projects/project-1/operations',
    (route) => route.fulfill({ json: { items: [] } })
  );
  return { session, branch };
}

test('the newest work that runs is open, and the earlier ones open on a click', async ({
  page
}) => {
  const { session, branch } = await openLanguages(page);
  const operation = (id: string, action: string, status: string) => ({
    id,
    project_id: 'project-1',
    action,
    export_kind: 'subtitles',
    status,
    preview_digest: 'b'.repeat(64),
    expired: false,
    expires_at: '2026-12-14T09:30:00+00:00',
    child_job_count: 1,
    eligible_count: 1,
    children: [
      {
        branch_id: branch.id,
        session_id: branch.session_id,
        target_language: 'de',
        state: status,
        eligible: true
      }
    ]
  });
  const line = (id: string, action: string, status: string, ended = true) => ({
    id,
    action,
    status,
    created_at: '2026-12-14T09:00:00+00:00',
    expires_at: '2026-12-14T09:30:00+00:00',
    finished_at: ended ? new Date().toISOString() : null,
    eligible_count: 3,
    skipped_count: 0,
    existing_count: 0,
    completed_count: 0,
    failed_count: 0
  });
  let items = [
    line('look', 'export', 'preview', false),
    line('now', 'generate', 'running', false),
    line('before', 'translate', 'running', false),
    line('partly', 'translate', 'partial'),
    line('stopped', 'refresh_outputs', 'canceled'),
    line('done', 'export', 'completed')
  ];
  let listing: 'answer' | 'refuse' = 'answer';
  const list = '**/api/v1/translation-projects/project-1/operations';
  await page.route(list, (route) =>
    listing === 'answer'
      ? route.fulfill({ json: { items } })
      : route.fulfill({
          status: 503,
          json: {
            error: { code: 'unavailable', message: 'Pandrator is updating.' }
          }
        })
  );
  let running = operation('now', 'generate', 'running');
  await page.route('**/api/v1/translation-project-operations/now', (route) =>
    route.fulfill({ json: running })
  );
  await page.route('**/api/v1/translation-project-operations/done', (route) =>
    route.fulfill({ json: operation('done', 'export', 'completed') })
  );

  await page.goto(`/sessions/${session.id}/languages`);
  await expect(
    page.getByRole('heading', { name: 'Speech: running' })
  ).toBeVisible();
  const earlier = page
    .getByRole('listitem')
    .getByRole('button', { name: / languages · / });
  await expect(earlier).toHaveText([
    'Export 3 languages · not started yet',
    'Translate 3 languages · running',
    /^Translate 3 languages · partly finished \d\d[:.]\d\d/,
    /^Renew the outputs of 3 languages · cancelled \d\d[:.]\d\d/,
    /^Export 3 languages · finished \d\d[:.]\d\d/
  ]);

  // The one that was open takes its place in the list.
  await earlier.last().click();
  await expect(
    page.getByRole('heading', { name: 'Export: done' })
  ).toBeFocused();
  await expect(
    page.getByRole('heading', { name: 'Collect outputs' })
  ).toBeVisible();
  await expect(earlier.nth(1)).toHaveText(
    'Generate speech in 3 languages · running'
  );
  await expect(earlier).toHaveCount(5);

  // After the restart nothing runs any more, and nothing is open.
  running = operation('now', 'generate', 'completed');
  items = items.map((item) =>
    item.finished_at || item.status === 'preview'
      ? item
      : { ...item, status: 'completed', finished_at: '2026-12-14T09:10:00Z' }
  );
  await page.reload();
  await expect(earlier).toHaveCount(6);
  await expect(earlier.nth(1)).toHaveText(/ · finished .*Dec.*\d\d[:.]\d\d/);
  await expect(
    page.getByRole('heading', { name: /^(Speech|Export):/ })
  ).toHaveCount(0);

  // A reading that failed says so, and is no empty list.
  listing = 'refuse';
  await page.getByRole('button', { name: 'Refresh' }).click();
  await expect(page.getByText('Pandrator is updating.')).toBeVisible();
  await expect(earlier).toHaveCount(6);
  listing = 'answer';
  await page.getByRole('button', { name: 'Refresh' }).click();
  await expect(page.getByText('Pandrator is updating.')).toHaveCount(0);
});

test('a ZIP is prepared again after a failure and a stop, and can be deleted', async ({
  page
}) => {
  const { session, branch } = await openLanguages(page);
  const child = {
    branch_id: branch.id,
    session_id: branch.session_id,
    target_language: 'de',
    state: 'completed',
    eligible: false
  };
  const operation = {
    id: 'operation-zip',
    project_id: 'project-1',
    action: 'export',
    export_kind: 'subtitles',
    status: 'completed',
    preview_digest: 'b'.repeat(64),
    expired: false,
    expires_at: '2026-12-14T09:30:00+00:00',
    child_job_count: 1,
    eligible_count: 0,
    children: [child]
  };
  const api = '**/api/v1';
  const digest = 'c'.repeat(64);
  await page.route(
    `${api}/translation-projects/project-1/operations/preview`,
    (route) => route.fulfill({ status: 201, json: operation })
  );
  const operationUrl = `${api}/translation-project-operations/${operation.id}`;
  await page.route(`${operationUrl}/exports/manifest`, (route) =>
    route.fulfill({
      json: {
        manifest_digest: digest,
        manifest: { complete: true, manifest_digest: digest, languages: [] }
      }
    })
  );
  const zip = {
    artifact_id: 'zip-1',
    created_at: '2026-12-30T12:00:00+00:00',
    size_bytes: 3 * 1024 ** 2
  };
  let zips: (typeof zip)[] = [];
  let job = { id: 'job-0', status: 'queued', error_message: '' };
  const asked: string[] = [];
  let lost = 0;
  await page.route(`${operationUrl}/exports/bundle`, async (route) => {
    asked.push(route.request().headers()['idempotency-key']);
    if (job.status === 'succeeded' && lost++ === 0) return route.abort();
    if (job.status === 'succeeded') {
      zips = [zip];
      return route.fulfill({
        json: {
          status: 'ready',
          job_id: job.id,
          manifest_digest: digest,
          artifact_id: zip.artifact_id,
          content_url: '/api/v1/artifacts/zip-1/content'
        }
      });
    }
    job = { id: `job-${asked.length}`, status: 'queued', error_message: '' };
    await route.fulfill({
      status: 202,
      json: { status: 'queued', job_id: job.id, manifest_digest: digest }
    });
  });
  await page.route(`${api}/jobs/job-*`, (route) =>
    route.fulfill({ json: job })
  );
  await page.route(`${api}/jobs/job-*/cancel`, (route) => {
    job.status = 'canceled';
    return route.fulfill({ json: job });
  });
  await page.route(
    `${api}/translation-projects/project-1/exports**`,
    (route) => {
      if (route.request().method() === 'DELETE') zips = [];
      return route.fulfill({ json: { items: zips } });
    }
  );
  await page.route(
    `${api}/translation-projects/project-1/exports/zip-1`,
    (route) => {
      zips = [];
      return route.fulfill({ json: { items: zips } });
    }
  );

  await page.goto(`/sessions/${session.id}/languages`);
  await page.getByLabel('Select German').check();
  await page.getByRole('button', { name: 'Export selected' }).click();
  await page.getByRole('button', { name: 'Refresh export manifest' }).click();
  const prepare = page.getByRole('button', { name: 'Prepare ZIP' });
  await prepare.click();
  await expect(prepare).toBeDisabled();
  job.status = 'failed';
  job.error_message = 'The disk is full.';
  await expect(
    page.getByText('The ZIP could not be made. The disk is full.')
  ).toBeVisible();

  await prepare.click();
  await page.getByRole('button', { name: 'Cancel ZIP preparation' }).click();
  await expect(prepare).toBeEnabled();

  await prepare.click();
  await expect(prepare).toBeDisabled();
  job.status = 'succeeded';
  await expect(page.getByRole('link', { name: 'Download ZIP' })).toBeVisible();
  // One question for each press, and when it was ready one that was lost on
  // its way and one that arrived: the rest went to the job.
  expect(asked).toHaveLength(5);
  expect(new Set(asked).size).toBe(5);

  await expect(page.getByText('3.0 MB')).toBeVisible();
  page.once('dialog', (dialog) => dialog.accept());
  await page.getByRole('button', { name: /^Delete the ZIP of/ }).click();
  await expect(page.getByText('ZIPs of this project')).toHaveCount(0);
  await expect(page.getByRole('link', { name: 'Download ZIP' })).toHaveCount(0);
  await expect(prepare).toBeEnabled();
});

test('speech for a language is generated where it is missing, or again as asked', async ({
  page
}) => {
  const { session, branch } = await openLanguages(page);
  const asked: Array<Record<string, unknown>> = [];
  await page.route(
    '**/api/v1/translation-projects/project-1/operations/preview',
    (route) => {
      const body = route.request().postDataJSON();
      asked.push(body);
      const all = body.mode === 'all';
      return route.fulfill({
        status: 201,
        json: {
          id: `operation-${asked.length}`,
          project_id: 'project-1',
          action: 'generate',
          export_kind: 'subtitles',
          status: 'preview',
          preview_digest: 'c'.repeat(64),
          expired: false,
          expires_at: new Date(Date.now() + 600_000).toISOString(),
          child_job_count: 1,
          eligible_count: 1,
          children: [
            {
              branch_id: branch.id,
              session_id: branch.session_id,
              target_language: 'de',
              state: 'pending',
              eligible: true,
              preview: {
                mode: body.mode,
                blocks_total: 5000,
                blocks_to_generate: all ? 5000 : 12
              }
            }
          ]
        }
      });
    }
  );
  await page.goto(`/sessions/${session.id}/languages`);
  await page.getByLabel('Select German').check();
  const generate = page.getByRole('button', { name: 'Generate selected' });
  await generate.click();
  await expect(
    page.getByRole('heading', { name: 'Speech: not started yet' })
  ).toBeVisible();
  await expect(
    page.getByText(
      /12 of 5.000 speech blocks are spoken; the others have a recording\./
    )
  ).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Generate speech in one language' })
  ).toBeEnabled();

  await page
    .getByRole('combobox', { name: 'Speech' })
    .selectOption({ label: 'Everything again' });
  await generate.click();
  await expect(
    page.getByText(/5.000 speech blocks are spoken\./)
  ).toBeVisible();
  expect(asked.map((body) => body.mode)).toEqual(['missing', 'all']);
});

test('a voice taken over for another language is asked about once', async ({
  page
}) => {
  const { session, branch } = await openLanguages(page);
  const state = { status: 'ready' };
  const route = {
    service: 'kokoro',
    model: 'kokoro-82m',
    voice: 'af_heart',
    to_confirm: true
  };
  Object.assign(branch, {
    workflow_kind: 'voiceover',
    readiness: {
      translation: state,
      review: state,
      voice: { ...state, coverage_unverified: true },
      speech_plan: state,
      generation: state,
      exports: { configured: state, subtitles: state },
      tts_route: route
    }
  });
  let kept: unknown = null;
  await page.route(
    `**/api/v1/sessions/${branch.session_id}/settings/tts`,
    async (request) => {
      if (request.request().method() === 'PATCH') {
        kept = request.request().postDataJSON();
        route.to_confirm = false;
      }
      await request.fulfill({
        json: { section: 'tts', revision: 3, value: {}, effective: {} }
      });
    }
  );
  await page.goto(`/sessions/${session.id}/languages`);
  const question = page.getByRole('group', { name: 'Voice for German' });
  await expect(question).toContainText(
    'The voice af_heart was taken over from your defaults. Pandrator does not know whether it speaks German.'
  );
  await expect(
    question.getByRole('link', { name: 'Choose a voice' })
  ).toHaveAttribute('href', /branch-session-1\/voice/);
  await question.getByRole('button', { name: 'Keep this one' }).click();
  await expect(question).toHaveCount(0);
  expect(kept).toEqual({
    value: { service: 'kokoro', model: 'kokoro-82m', voice: 'af_heart' }
  });
});

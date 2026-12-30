import { Buffer } from 'node:buffer';
import { expect, test, type Page, type Request } from '@playwright/test';
import { mockExportJobs } from './fixtures/export-jobs';

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const closeTour = page.getByRole('button', { name: 'Close tour' });
  if (await closeTour.isVisible()) await closeTour.click();
}

async function createSession(page: Page, workflowKind: string) {
  const authStatus = await page.request.get('/api/v1/auth/status');
  const csrfToken = (await authStatus.json()).csrf_token;
  const headers = { 'X-CSRF-Token': csrfToken };
  const response = await page.request.post('/api/v1/sessions', {
    headers,
    data: {
      interface_mode: 'advanced',
      name: `Output regression ${crypto.randomUUID()}`,
      workflow_kind: workflowKind
    }
  });
  expect(response.ok()).toBeTruthy();
  return { session: await response.json(), headers };
}

async function attachExportSubtitles(
  page: Page,
  sessionId: string,
  headers: Record<string, string>,
  videoAssetId: string
) {
  const session = await (
    await page.request.get(`/api/v1/sessions/${sessionId}`)
  ).json();
  const media = await page.request.post(
    `/api/v1/sessions/${sessionId}/sources`,
    {
      headers: {
        ...headers,
        'If-Match': `"${session.revision}"`,
        'Idempotency-Key': crypto.randomUUID()
      },
      data: { source_asset_id: videoAssetId, role: 'media' }
    }
  );
  expect(media.ok(), await media.text()).toBeTruthy();
  const subtitles = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: sessionId,
      purpose: 'source',
      file: {
        name: 'captions.srt',
        mimeType: 'application/x-subrip',
        buffer: Buffer.from(
          '1\n00:00:01,000 --> 00:00:03,000\nA caption for export.\n'
        )
      }
    }
  });
  expect(subtitles.ok(), await subtitles.text()).toBeTruthy();
  const settings = await (
    await page.request.get(`/api/v1/sessions/${sessionId}/settings/output`)
  ).json();
  expect(settings.context.subtitle_tracks.length).toBeGreaterThan(0);
}

test('voiceover minimum block gap defaults to 100 ms and saves custom values and zero', async ({
  page
}) => {
  await signIn(page);
  const { session } = await createSession(page, 'voiceover');
  await page.goto(`/sessions/${session.id}/output`);
  const gap = page.getByRole('spinbutton', {
    name: 'Minimum block gap (ms)',
    exact: true
  });
  await expect(gap).toHaveValue('100');

  for (const value of ['250', '0']) {
    await gap.fill(value);
    await page.getByRole('button', { name: 'Save settings' }).click();
    await expect(
      page.getByText('Output settings saved for this project.')
    ).toBeVisible();
    const response = await page.request.get(
      `/api/v1/sessions/${session.id}/settings/audio`
    );
    expect(response.ok()).toBeTruthy();
    const saved = await response.json();
    expect(saved.override.synchronization_min_block_gap_ms).toBe(Number(value));
    expect(saved.effective.synchronization_min_block_gap_ms).toBe(
      Number(value)
    );
    await page.reload();
    await expect(gap).toHaveValue(value);
    await expect(
      page.getByRole('spinbutton', {
        name: 'Sentence gap within a block (ms)',
        exact: true
      })
    ).toHaveValue('100');
  }
});

test('output settings appear only with the summary above them', async ({
  page
}) => {
  await signIn(page);
  const { session } = await createSession(page, 'voiceover');
  // Let the settings panel finish loading well before the page's own reads.
  await page.route('**/api/v1/jobs?*', async (route) => {
    await new Promise((resolve) => setTimeout(resolve, 1_500));
    await route.continue();
  });
  await page.goto(`/sessions/${session.id}/output`);
  const save = page.getByRole('button', { name: 'Save settings' });
  await expect(save).toBeVisible();
  // Nothing may be inserted above a form the user can already reach.
  expect(
    await page.getByRole('region', { name: 'Export contents' }).isVisible()
  ).toBe(true);
  await expect(
    page.getByRole('heading', { name: 'Voiceover output', exact: true })
  ).toBeVisible();
});

for (const kind of ['export.create', 'export.variant']) {
  test(`output retains ${kind} status and progress after reload`, async ({
    page
  }) => {
    await signIn(page);
    const { session } = await createSession(page, 'voiceover');
    await mockExportJobs(page, session.id, () => [
      {
        id: '12345678-running-export-job',
        kind,
        session_id: session.id,
        status: 'running',
        progress: 0.42,
        progress_detail: 'Prepared subtitle track 1 of 2',
        created_at: new Date().toISOString()
      }
    ]);
    await page.goto(`/sessions/${session.id}/output`);
    await expect(page.getByText('Export activity')).toBeVisible();
    await expect(page.getByText('Running export')).toBeVisible();
    await expect(
      page.getByRole('progressbar', { name: 'Export 12345678 progress' })
    ).toHaveAttribute('aria-valuenow', '42');
    await page.reload();
    // A cold Windows browser may still be loading the page's modules.
    await expect(page.getByText('Running export')).toBeVisible({
      timeout: 20_000
    });
    await expect(
      page.getByText('Prepared subtitle track 1 of 2')
    ).toBeVisible();
    await expect(
      page.getByRole('progressbar', { name: 'Export 12345678 progress' })
    ).toHaveAttribute('aria-valuenow', '42');
  });
}

test('completed subtitle exports can be removed from Output', async ({
  page
}) => {
  await signIn(page);
  const { session, headers } = await createSession(page, 'subtitles');
  const uploaded = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: session.id,
      purpose: 'source',
      file: {
        name: 'source.srt',
        mimeType: 'application/x-subrip',
        buffer: Buffer.from('1\n00:00:00,000 --> 00:00:01,000\nHello\n')
      }
    }
  });
  expect(uploaded.ok()).toBeTruthy();

  await page.goto(`/sessions/${session.id}/output`);
  await page.getByRole('button', { name: 'Create subtitle export' }).click();
  await expect(page.getByText('Completed export')).toBeVisible({
    timeout: 20_000
  });
  const settingsUsed = page.getByText('Settings used').first();
  await expect(settingsUsed).toBeVisible();
  await settingsUsed.click();
  await expect(page.getByText('Export Mode').first()).toBeVisible();
  const remove = page.getByRole('button', { name: /Remove export/ }).first();
  await expect(remove).toBeVisible();

  // Hold an old artifact snapshot across deletion, as an in-flight refresh can.
  let releaseSnapshot!: () => void;
  let snapshotCaptured!: () => void;
  const snapshotGate = new Promise<void>((resolve) => {
    releaseSnapshot = resolve;
  });
  const captured = new Promise<void>((resolve) => {
    snapshotCaptured = resolve;
  });
  // Gate only refreshes that start after the export request below. An earlier
  // periodic refresh would let Remove run while that request is in flight, and
  // its late "was submitted" message would replace "Export removed.".
  let exportRequested = false;
  await page.route('**/api/v1/artifacts?**', async (route) => {
    const url = new URL(route.request().url());
    if (
      !exportRequested ||
      url.searchParams.get('session_id') !== session.id ||
      url.searchParams.get('limit') !== '300'
    ) {
      await route.fallback();
      return;
    }
    expect(url.searchParams.get('output_only')).toBe('true');
    const response = await route.fetch();
    snapshotCaptured();
    await snapshotGate;
    await route.fulfill({ response });
  });
  await page.route(
    `**/api/v1/sessions/${session.id}/stages/export/run`,
    (route) => {
      exportRequested = true;
      return route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          id: 'refresh-test-job',
          kind: 'export.create',
          session_id: session.id,
          status: 'queued',
          progress: 0,
          created_at: new Date().toISOString()
        })
      });
    }
  );
  const createExport = page.getByRole('button', {
    name: 'Create subtitle export'
  });
  try {
    await createExport.click();
    await captured;
    // The first export left its own "was submitted" message; wait for this one.
    await expect(page.getByText(/Export refresh- was submitted/)).toBeVisible();
    page.once('dialog', (dialog) => dialog.accept());
    await remove.click();
    await expect(page.getByText('Export removed.')).toBeVisible();
    await expect(
      page.getByRole('button', { name: /Remove export/ })
    ).toHaveCount(0);
  } finally {
    releaseSnapshot();
  }
  await expect(createExport).toBeEnabled();
  await expect(page.getByRole('button', { name: /Remove export/ })).toHaveCount(
    0
  );
});

test('an M4B stored without a type is listed as audio and has a player', async ({
  page
}) => {
  await signIn(page);
  const { session } = await createSession(page, 'audiobook');
  await page.route('**/api/v1/artifacts?**', async (route) => {
    const query = new URL(route.request().url()).searchParams;
    if (query.get('output_only') !== 'true') return route.fallback();
    await route.fulfill({
      json: {
        items: [
          {
            id: 'old-m4b',
            session_id: session.id,
            kind: 'm4b',
            role: 'export',
            state: 'current',
            relative_path: `sessions/${session.id}/The Late Train.m4b`,
            mime_type: null,
            size_bytes: 2_000_000,
            metadata_json: {},
            created_at: new Date().toISOString()
          }
        ]
      }
    });
  });
  await page.goto(`/sessions/${session.id}/output`);
  const group = page
    .getByRole('heading', {
      name: 'Completed audio and video exports',
      exact: true
    })
    .locator('xpath=..');
  await group
    .getByRole('button', { name: /The Late Train/ })
    .first()
    .click();
  const preview = page.getByRole('dialog');
  await expect(preview.locator('audio')).toHaveAttribute(
    'src',
    /\/artifacts\/old-m4b\/content/
  );
  await expect(preview).not.toContainText('Preview not available');
  await page.unrouteAll({ behavior: 'ignoreErrors' });
});

test('Create export saves the visible burned-subtitle selection before submitting', async ({
  page
}) => {
  await signIn(page);
  const { session, headers } = await createSession(page, 'voiceover');
  const uploaded = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: session.id,
      purpose: 'source',
      file: {
        name: 'source-video.mp4',
        mimeType: 'video/mp4',
        buffer: Buffer.from('media fixture')
      }
    }
  });
  expect(uploaded.ok()).toBeTruthy();
  await attachExportSubtitles(
    page,
    session.id,
    headers,
    (await uploaded.json()).source_asset_id
  );

  const requests: string[] = [];
  let exportPayload: Record<string, unknown> | null = null;
  let assemblyCalls = 0;
  await page.route(
    `**/api/v1/sessions/${session.id}/output-assemblies`,
    async (route) => {
      assemblyCalls += 1;
      await route.fulfill({
        status: 202,
        contentType: 'application/json',
        body: JSON.stringify({ id: 'unexpected-assembly', status: 'queued' })
      });
    }
  );
  page.on('request', (request) => {
    if (
      request.method() === 'PATCH' &&
      request.url().endsWith(`/sessions/${session.id}/settings/output`)
    )
      requests.push('save');
  });
  await page.route(
    `**/api/v1/sessions/${session.id}/stages/export/run`,
    async (route) => {
      requests.push('export');
      exportPayload = route.request().postDataJSON() as Record<string, unknown>;
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          id: 'burned-export-job',
          kind: 'export.create',
          session_id: session.id,
          status: 'queued',
          progress: 0,
          created_at: new Date().toISOString()
        })
      });
    }
  );

  await page.goto(`/sessions/${session.id}/output`);
  await page.getByLabel('Audio result').selectOption('preserve');
  await page
    .locator('label')
    .filter({ hasText: /^Subtitles/ })
    .locator('select')
    .selectOption('burned');
  await page.getByText('Advanced video encoding').click();
  await page.getByLabel('Output resolution').selectOption('720p');
  await page.getByRole('button', { name: 'Create export' }).click();
  await expect(page.getByText(/Export burned-e was submitted/)).toBeVisible();

  expect(requests).toEqual(['save', 'export']);
  expect(assemblyCalls).toBe(0);
  const saved = await page.request.get(
    `/api/v1/sessions/${session.id}/settings/output`
  );
  const savedSettings = await saved.json();
  expect(savedSettings.override.subtitle_mode).toBe('burned');
  expect(savedSettings.override.burn_video_resolution).toBe('720p');
  expect(exportPayload).toEqual({
    output: {
      subtitle_text_source: 'current',
      export_mode: 'media',
      audio_mode: 'preserve'
    }
  });
});

test('advanced video encoding can be enabled without subtitles', async ({
  page
}) => {
  await signIn(page);
  const { session, headers } = await createSession(page, 'voiceover');
  const uploaded = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: session.id,
      purpose: 'source',
      file: {
        name: 'source-video.mp4',
        mimeType: 'video/mp4',
        buffer: Buffer.from('media fixture')
      }
    }
  });
  expect(uploaded.ok()).toBeTruthy();
  let advancedAssemblyCalls = 0;
  let advancedExportCalls = 0;
  await page.route(
    `**/api/v1/sessions/${session.id}/output-assemblies`,
    async (route) => {
      advancedAssemblyCalls += 1;
      await route.fulfill({
        status: 202,
        contentType: 'application/json',
        body: JSON.stringify({ id: 'unexpected-assembly', status: 'queued' })
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/stages/export/run`,
    async (route) => {
      advancedExportCalls += 1;
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          id: 'advanced-video-export-job',
          kind: 'export.create',
          session_id: session.id,
          status: 'queued',
          progress: 0,
          created_at: new Date().toISOString()
        })
      });
    }
  );

  await page.goto(`/sessions/${session.id}/output`);
  await page.getByLabel('Audio result').selectOption('preserve');
  await page.getByText('Advanced video encoding').click();
  await expect(page.getByLabel('Output resolution')).toBeDisabled();
  await page.getByLabel('Transcode the video stream').check();
  await page.getByLabel('Output resolution').selectOption('1080p');
  await page.getByRole('button', { name: 'Create export' }).click();
  await expect(page.getByText(/Export advanced was submitted/)).toBeVisible();

  const saved = await page.request.get(
    `/api/v1/sessions/${session.id}/settings/output`
  );
  const savedSettings = await saved.json();
  expect(savedSettings.override.video_transcode).toBe(true);
  expect(savedSettings.override.subtitle_mode).toBeUndefined();
  expect(savedSettings.override.burn_video_resolution).toBe('1080p');
  expect(advancedAssemblyCalls).toBe(0);
  expect(advancedExportCalls).toBe(1);
});

test('Create export keeps the selected audio version when saved effective defaults are omitted', async ({
  page
}) => {
  await signIn(page);
  const { session, headers } = await createSession(page, 'voiceover');
  const uploaded = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: session.id,
      purpose: 'source',
      file: {
        name: 'source-video.mp4',
        mimeType: 'video/mp4',
        buffer: Buffer.from('media fixture')
      }
    }
  });
  expect(uploaded.ok()).toBeTruthy();

  await page.route(
    `**/api/v1/sessions/${session.id}/generation-runs*`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          items: [
            {
              id: 'internal-regeneration-task',
              output_generation_run_id: 'selected-completed-run',
              status: 'completed',
              label: 'Run 1: Selected voice'
            },
            {
              id: 'selected-completed-run',
              status: 'completed',
              label: 'Run 1: Selected voice',
              assembly: {
                id: 'selected-assembly',
                status: 'completed',
                settings_hash: 'current-settings'
              }
            }
          ]
        })
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/settings/output`,
    async (route) => {
      if (route.request().method() !== 'PATCH') {
        await route.fallback();
        return;
      }
      const submitted = route.request().postDataJSON() as {
        value: Record<string, unknown>;
      };
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          revision: 2,
          effective: {},
          override: submitted.value
        })
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/settings/resolve`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ value: {}, settings_hash: 'current-settings' })
      });
    }
  );
  let exportPayload: Record<string, unknown> | null = null;
  let selectedAssemblyCalls = 0;
  let selectedExportCalls = 0;
  await page.route(
    `**/api/v1/sessions/${session.id}/output-assemblies`,
    async (route) => {
      selectedAssemblyCalls += 1;
      await route.fulfill({
        status: 202,
        contentType: 'application/json',
        body: JSON.stringify({ id: 'unexpected-assembly', status: 'queued' })
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/stages/export/run`,
    async (route) => {
      selectedExportCalls += 1;
      exportPayload = route.request().postDataJSON() as Record<string, unknown>;
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          id: 'selected-version-export-job',
          kind: 'export.create',
          session_id: session.id,
          status: 'queued',
          progress: 0,
          created_at: new Date().toISOString()
        })
      });
    }
  );

  await page.goto(`/sessions/${session.id}/output`);
  await expect(
    page.getByRole('combobox', { name: 'Audio version', exact: true })
  ).toBeVisible({
    timeout: 20_000
  });
  await expect(
    page
      .getByRole('combobox', { name: 'Audio version', exact: true })
      .locator('option')
  ).toHaveCount(2);
  await expect(
    page.getByRole('combobox', { name: 'Audio version', exact: true })
  ).toHaveValue('selected-completed-run');
  await page.getByLabel('Audio result').selectOption('mixed');
  await page.getByRole('button', { name: 'Create export' }).click();
  await expect(page.getByText(/Export selected was submitted/)).toBeVisible();

  expect(exportPayload).toEqual({
    output: {
      subtitle_text_source: 'current',
      export_mode: 'media',
      audio_mode: 'mixed',
      video_tail_extension_policy: 'ask'
    },
    generation_run_id: 'selected-completed-run',
    audio_version_side: 'after'
  });
  expect(selectedAssemblyCalls).toBe(0);
  expect(selectedExportCalls).toBe(1);
});

test('the recordings chosen now are exported unless a run is picked', async ({
  page
}) => {
  await signIn(page);
  const { session } = await createSession(page, 'audiobook');
  const answers = (path: string, body: () => unknown) =>
    page.route(`**/api/v1/sessions/${session.id}/${path}`, (route) =>
      route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify(body())
      })
    );
  await answers('generation-runs*', () => ({
    items: [
      {
        id: 'run-two',
        sequence_number: 2,
        status: 'completed',
        label: 'Run 2: One passage again'
      }
    ]
  }));
  let missing = 0;
  let unread = 0;
  let failing = false;
  await page.route(
    `**/api/v1/sessions/${session.id}/export-audio`,
    async (route) => {
      if (failing) {
        unread += 1;
        await route.fulfill({
          status: 503,
          json: { error: { code: 'busy', message: 'Try again in a moment.' } }
        });
      } else
        await route.fulfill({
          json: {
            status: 'none',
            version: null,
            candidates: [],
            current_recordings: { passages: 12, without_recording: missing }
          }
        });
    }
  );
  const submitted: Record<string, unknown>[] = [];
  await page.route(
    `**/api/v1/sessions/${session.id}/stages/export/run`,
    async (route) => {
      submitted.push(route.request().postDataJSON() as Record<string, unknown>);
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          id: `export-${submitted.length}`,
          kind: 'export.variant',
          session_id: session.id,
          status: 'completed',
          progress: 1,
          created_at: new Date().toISOString()
        })
      });
    }
  );

  await page.goto(`/sessions/${session.id}/output`);
  const version = page.getByRole('combobox', {
    name: 'Audio version',
    exact: true
  });
  await expect(version).toHaveValue('current', { timeout: 20_000 });
  await expect(version.locator('option')).toHaveText([
    'Your current recordings',
    'Run 2: One passage again'
  ]);
  await page.getByRole('button', { name: 'Create export' }).click();
  await expect.poll(() => submitted.length).toBe(1);
  expect(submitted[0]).toMatchObject({ current_recordings: true });
  expect(submitted[0]).not.toHaveProperty('generation_run_id');

  // The page reads again after an export. If that fails, the choice stays.
  failing = true;
  await page.getByRole('button', { name: 'Create export' }).click();
  await expect.poll(() => submitted.length).toBe(2);
  await expect.poll(() => unread).toBeGreaterThan(0);
  await expect(version).toHaveValue('current');
  await page.getByRole('button', { name: 'Create export' }).click();
  await expect.poll(() => submitted.length).toBe(3);
  expect(submitted[2]).toMatchObject({ current_recordings: true });
  failing = false;
  await page.reload();
  await expect(version).toHaveValue('current', { timeout: 20_000 });

  await version.selectOption('run-two');
  await expect(
    page.getByText('Recordings you chose by hand afterwards are left out.')
  ).toBeVisible();
  await page.getByRole('button', { name: 'Create export' }).click();
  await expect.poll(() => submitted.length).toBe(4);
  expect(submitted[3]).toMatchObject({ generation_run_id: 'run-two' });
  expect(submitted[3]).not.toHaveProperty('current_recordings');

  // An unfinished book: the newest run comes first, and what is missing is named.
  missing = 3;
  await page.reload();
  await expect(version).toHaveValue('run-two', { timeout: 20_000 });
  await expect(version.locator('option').first()).toHaveText(
    'Your current recordings · 3 missing'
  );
  await expect(version.locator('option').first()).toHaveAttribute('disabled');
});

test('with no audio version selected the page names the version an export would use', async ({
  page
}) => {
  await signIn(page);
  const { session } = await createSession(page, 'audiobook');
  await page.route(
    `**/api/v1/sessions/${session.id}/generation-runs*`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          items: [
            {
              id: 'run-three',
              sequence_number: 3,
              status: 'completed',
              label: 'Run 3: Regenerated chapter'
            }
          ]
        })
      });
    }
  );
  const candidate = (overrides: Record<string, unknown>) => ({
    assembly_id: 'assembly',
    artifact_id: 'artifact',
    generation_run_id: 'run-three',
    run_sequence_number: 3,
    plan_revision_id: 'revision-two',
    plan_revision_number: 2,
    active_revision: true,
    assembled_at: '2026-11-21T10:09:00+00:00',
    ...overrides
  });
  type Reply =
    | { status: 'named' | 'ambiguous' | 'none'; [key: string]: unknown }
    | 'failure';
  let reply: Reply = {
    status: 'ambiguous',
    version: null,
    candidates: [
      candidate({}),
      candidate({
        generation_run_id: 'run-two',
        run_sequence_number: 2,
        plan_revision_number: 1,
        active_revision: false,
        assembled_at: '2026-11-20T08:00:00+00:00'
      })
    ]
  };
  await page.route(
    `**/api/v1/sessions/${session.id}/export-audio`,
    async (route) => {
      if (reply === 'failure') {
        await route.fulfill({ status: 500, body: 'failed' });
        return;
      }
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify(reply)
      });
    }
  );

  await page.goto(`/sessions/${session.id}/output`);
  const versionSelect = page.getByRole('combobox', {
    name: 'Audio version',
    exact: true
  });
  await expect(versionSelect).toHaveValue('run-three', { timeout: 20_000 });
  // A chosen run is the version; the page has nothing more to name.
  await expect(page.getByTestId('export-audio-version')).toHaveCount(0);
  await versionSelect.selectOption('');
  const note = page.getByTestId('export-audio-version');
  await expect(note).toContainText('Select a run under Audio version');
  await expect(note.getByRole('listitem')).toHaveCount(2);
  await expect(note).toContainText('Run 3: Regenerated chapter');
  await expect(note).toContainText('plan revision 2 (active)');
  await expect(note).toContainText('plan revision 1');

  reply = {
    status: 'named',
    version: candidate({}),
    candidates: []
  };
  await page.reload();
  await versionSelect.selectOption('');
  await expect(page.getByTestId('export-audio-version')).toContainText(
    'This export will use'
  );
  await expect(page.getByTestId('export-audio-version')).toContainText(
    'Run 3: Regenerated chapter · assembled'
  );

  reply = { status: 'none', version: null, candidates: [] };
  await page.reload();
  await versionSelect.selectOption('');
  await expect(page.getByTestId('export-audio-version')).toContainText(
    'Assemble the current recordings in Generation'
  );

  // A failed read shows nothing and never blocks the export.
  reply = 'failure';
  await page.reload();
  await versionSelect.selectOption('');
  await expect(page.getByTestId('export-audio-version')).toHaveCount(0);
  await expect(
    page.getByRole('button', { name: 'Create export' })
  ).toBeEnabled();
});

test('run-less candidates are marked in the assemblies list and removing one renames the version', async ({
  page
}) => {
  await signIn(page);
  const { session } = await createSession(page, 'audiobook');
  await page.route(
    `**/api/v1/sessions/${session.id}/generation-runs*`,
    (route) =>
      route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ items: [] })
      })
  );
  const assembly = (id: string, createdAt: string) => ({
    id,
    session_id: session.id,
    kind: 'audio',
    role: 'assembled_audio',
    state: 'current',
    relative_path: `sessions/${session.id}/${id}.wav`,
    mime_type: 'audio/wav',
    size_bytes: 1024,
    created_at: createdAt
  });
  let listed = [
    assembly('artifact-new', '2026-11-21T10:09:00'),
    assembly('artifact-old', '2026-11-20T08:00:00')
  ];
  await page.route('**/api/v1/artifacts?**', async (route) => {
    const url = new URL(route.request().url());
    if (url.searchParams.get('session_id') !== session.id) {
      await route.fallback();
      return;
    }
    await route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({ items: listed })
    });
  });
  const runLess = (artifactId: string, assembledAt: string) => ({
    assembly_id: `assembly-${artifactId}`,
    artifact_id: artifactId,
    generation_run_id: null,
    run_sequence_number: null,
    plan_revision_id: 'revision-two',
    plan_revision_number: 2,
    active_revision: true,
    // Stored without an offset, as SQLite returns it: the time is UTC.
    assembled_at: assembledAt
  });
  let reply: Record<string, unknown> = {
    status: 'ambiguous',
    version: null,
    candidates: [
      runLess('artifact-new', '2026-11-21T10:09:00'),
      runLess('artifact-old', '2026-11-20T08:00:00')
    ]
  };
  await page.route(`**/api/v1/sessions/${session.id}/export-audio`, (route) =>
    route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify(reply)
    })
  );
  let removed = '';
  await page.route(
    `**/api/v1/sessions/${session.id}/outputs/*`,
    async (route) => {
      if (route.request().method() !== 'DELETE') {
        await route.fallback();
        return;
      }
      removed = new URL(route.request().url()).pathname.split('/').at(-1) ?? '';
      listed = listed.filter((item) => item.id !== removed);
      reply = {
        status: 'named',
        version: runLess('artifact-old', '2026-11-20T08:00:00'),
        candidates: []
      };
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ deleted: true })
      });
    }
  );

  await page.goto(`/sessions/${session.id}/output`);
  const note = page.getByTestId('export-audio-version');
  // No run can be selected, so the page asks only for a removal.
  await expect(note).toContainText('To export, remove the assemblies', {
    timeout: 20_000
  });
  await expect(note).not.toContainText('Select a run');
  const utcAsLocal = new Date(
    Date.parse('2026-11-21T10:09:00Z')
  ).toLocaleString();
  await expect(note).toContainText(`assembled ${utcAsLocal}`);
  const marks = page.getByTestId('export-audio-candidate');
  await expect(marks).toHaveCount(2);
  await expect(marks.first()).toContainText(
    `Export candidate: Assembled without a run · assembled ${utcAsLocal}`
  );

  page.once('dialog', (dialog) => dialog.accept());
  await page
    .getByRole('button', { name: /^Remove assembly / })
    .first()
    .click();
  await expect(page.getByText('Assembly removed.')).toBeVisible();
  expect(removed).toBe('artifact-new');
  // The page reads the version again without a reload.
  await expect(note).toContainText('This export will use');
  await expect(marks).toHaveCount(0);
});

test('a version read held from an earlier removal does not replace a later one', async ({
  page
}) => {
  await signIn(page);
  const { session } = await createSession(page, 'audiobook');
  await page.route(
    `**/api/v1/sessions/${session.id}/generation-runs*`,
    (route) =>
      route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ items: [] })
      })
  );
  const times: Record<string, string> = {
    'artifact-a': '2026-11-21T10:09:00',
    'artifact-b': '2026-11-21T09:00:00',
    'artifact-c': '2026-11-20T08:00:00'
  };
  let listed = Object.entries(times).map(([id, createdAt]) => ({
    id,
    session_id: session.id,
    kind: 'audio',
    role: 'assembled_audio',
    state: 'current',
    relative_path: `sessions/${session.id}/${id}.wav`,
    mime_type: 'audio/wav',
    size_bytes: 1024,
    created_at: createdAt
  }));
  await page.route('**/api/v1/artifacts?**', async (route) => {
    const url = new URL(route.request().url());
    if (url.searchParams.get('session_id') !== session.id) {
      await route.fallback();
      return;
    }
    await route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({ items: listed })
    });
  });
  const runLess = (artifactId: string) => ({
    assembly_id: `assembly-${artifactId}`,
    artifact_id: artifactId,
    generation_run_id: null,
    run_sequence_number: null,
    plan_revision_id: 'revision-two',
    plan_revision_number: 2,
    active_revision: true,
    assembled_at: times[artifactId]
  });
  const ambiguous = (...ids: string[]) => ({
    status: 'ambiguous',
    version: null,
    candidates: ids.map(runLess)
  });
  const removed: string[] = [];
  let releaseHeld = () => {};
  const held = new Promise<void>((resolve) => {
    releaseHeld = resolve;
  });
  let heldRequest: Request | null = null;
  let heldFinished = false;
  // The page has the held answer once the browser finishes its request.
  page.on('requestfinished', (request) => {
    if (request === heldRequest) heldFinished = true;
  });
  await page.route(
    `**/api/v1/sessions/${session.id}/export-audio`,
    async (route) => {
      const reply = (body: unknown) =>
        route.fulfill({
          contentType: 'application/json',
          body: JSON.stringify(body)
        });
      if (removed.length === 0) {
        await reply(ambiguous('artifact-a', 'artifact-b', 'artifact-c'));
      } else if (removed.length === 1) {
        // The read after the first removal answers last, with what was
        // true before the second removal.
        heldRequest = route.request();
        await held;
        await reply(ambiguous('artifact-b', 'artifact-c'));
      } else {
        await reply({
          status: 'named',
          version: runLess('artifact-c'),
          candidates: []
        });
        releaseHeld();
      }
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/outputs/*`,
    async (route) => {
      if (route.request().method() !== 'DELETE') {
        await route.fallback();
        return;
      }
      const id =
        new URL(route.request().url()).pathname.split('/').at(-1) ?? '';
      removed.push(id);
      listed = listed.filter((item) => item.id !== id);
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ deleted: true })
      });
    }
  );

  await page.goto(`/sessions/${session.id}/output`);
  const note = page.getByTestId('export-audio-version');
  const marks = page.getByTestId('export-audio-candidate');
  await expect(marks).toHaveCount(3, { timeout: 20_000 });
  page.on('dialog', (dialog) => dialog.accept());
  const removeButtons = page.getByRole('button', { name: /^Remove assembly / });
  // Newest first: artifact-a, then artifact-b once artifact-a's row is gone.
  await removeButtons.first().click();
  await expect.poll(() => removed).toEqual(['artifact-a']);
  await expect(removeButtons).toHaveCount(2);
  await removeButtons.first().click();
  await expect.poll(() => removed).toEqual(['artifact-a', 'artifact-b']);
  await expect(note).toContainText('This export will use');
  await expect.poll(() => heldFinished).toBe(true);
  // Let the page parse and apply that answer before checking it was ignored.
  await page.evaluate(
    () =>
      new Promise<void>((resolve) =>
        requestAnimationFrame(() => setTimeout(resolve, 50))
      )
  );
  // The earlier read's answer arrived last and is ignored.
  await expect(note).toContainText('This export will use');
  await expect(marks).toHaveCount(0);
});

test('removing an export keeps the version read of an earlier assembly removal', async ({
  page
}) => {
  await signIn(page);
  const { session } = await createSession(page, 'audiobook');
  await page.route(
    `**/api/v1/sessions/${session.id}/generation-runs*`,
    (route) =>
      route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ items: [] })
      })
  );
  const times: Record<string, string> = {
    'artifact-a': '2026-11-21T10:09:00',
    'artifact-b': '2026-11-20T08:00:00'
  };
  const output = (id: string, role: string, createdAt: string) => ({
    id,
    session_id: session.id,
    kind: role === 'export' ? 'export' : 'audio',
    role,
    state: 'current',
    relative_path: `sessions/${session.id}/${id}.${role === 'export' ? 'm4b' : 'wav'}`,
    mime_type: role === 'export' ? 'audio/mp4' : 'audio/wav',
    size_bytes: 1024,
    created_at: createdAt
  });
  let listed = [
    ...Object.entries(times).map(([id, createdAt]) =>
      output(id, 'assembled_audio', createdAt)
    ),
    output('export-x', 'export', '2026-11-21T11:00:00')
  ];
  await page.route('**/api/v1/artifacts?**', async (route) => {
    const url = new URL(route.request().url());
    if (url.searchParams.get('session_id') !== session.id) {
      await route.fallback();
      return;
    }
    await route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({ items: listed })
    });
  });
  const runLess = (artifactId: string) => ({
    assembly_id: `assembly-${artifactId}`,
    artifact_id: artifactId,
    generation_run_id: null,
    run_sequence_number: null,
    plan_revision_id: 'revision-two',
    plan_revision_number: 2,
    active_revision: true,
    assembled_at: times[artifactId]
  });
  const removed: string[] = [];
  let releaseHeld = () => {};
  const held = new Promise<void>((resolve) => {
    releaseHeld = resolve;
  });
  let heldDelivered = false;
  await page.route(
    `**/api/v1/sessions/${session.id}/export-audio`,
    async (route) => {
      const reply = (body: unknown) =>
        route.fulfill({
          contentType: 'application/json',
          body: JSON.stringify(body)
        });
      if (!removed.includes('artifact-a')) {
        await reply({
          status: 'ambiguous',
          version: null,
          candidates: ['artifact-a', 'artifact-b'].map(runLess)
        });
        return;
      }
      // The read after the assembly removal answers only once an export
      // has been removed meanwhile.
      await held;
      await reply({
        status: 'named',
        version: runLess('artifact-b'),
        candidates: []
      });
      heldDelivered = true;
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/outputs/*`,
    async (route) => {
      if (route.request().method() !== 'DELETE') {
        await route.fallback();
        return;
      }
      const id =
        new URL(route.request().url()).pathname.split('/').at(-1) ?? '';
      removed.push(id);
      listed = listed.filter((item) => item.id !== id);
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ deleted: true })
      });
    }
  );

  await page.goto(`/sessions/${session.id}/output`);
  const note = page.getByTestId('export-audio-version');
  const marks = page.getByTestId('export-audio-candidate');
  await expect(marks).toHaveCount(2, { timeout: 20_000 });
  page.on('dialog', (dialog) => dialog.accept());
  await page
    .getByRole('button', { name: /^Remove assembly / })
    .first()
    .click();
  await expect.poll(() => removed).toEqual(['artifact-a']);
  await page.getByRole('button', { name: /^Remove export / }).click();
  await expect(page.getByText('Export removed.')).toBeVisible();
  releaseHeld();
  await expect.poll(() => heldDelivered).toBe(true);
  await expect(note).toContainText('This export will use');
  await expect(marks).toHaveCount(0);
});

test('a slow version read does not hold the page back', async ({ page }) => {
  await signIn(page);
  const { session } = await createSession(page, 'audiobook');
  await page.route(
    `**/api/v1/sessions/${session.id}/generation-runs*`,
    (route) =>
      route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ items: [] })
      })
  );
  await page.route('**/api/v1/artifacts?**', async (route) => {
    const url = new URL(route.request().url());
    if (url.searchParams.get('session_id') !== session.id) {
      await route.fallback();
      return;
    }
    await route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({
        items: [
          {
            id: 'artifact-a',
            session_id: session.id,
            kind: 'audio',
            role: 'assembled_audio',
            state: 'current',
            relative_path: `sessions/${session.id}/artifact-a.wav`,
            mime_type: 'audio/wav',
            size_bytes: 1024,
            created_at: '2026-11-21T10:09:00'
          }
        ]
      })
    });
  });
  let releaseHeld = () => {};
  const held = new Promise<void>((resolve) => {
    releaseHeld = resolve;
  });
  await page.route(
    `**/api/v1/sessions/${session.id}/export-audio`,
    async (route) => {
      await held;
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          status: 'named',
          version: {
            assembly_id: 'assembly-a',
            artifact_id: 'artifact-a',
            generation_run_id: null,
            run_sequence_number: null,
            plan_revision_id: 'revision-two',
            plan_revision_number: 2,
            active_revision: true,
            assembled_at: '2026-11-21T10:09:00'
          },
          candidates: []
        })
      });
    }
  );

  try {
    await page.goto(`/sessions/${session.id}/output`);
    // The outputs render while the version read is still unanswered.
    await expect(
      page.getByRole('button', { name: /^Remove assembly / })
    ).toBeVisible({ timeout: 20_000 });
    await expect(page.getByTestId('export-audio-version')).toHaveCount(0);
    releaseHeld();
    await expect(page.getByTestId('export-audio-version')).toContainText(
      'This export will use'
    );
  } finally {
    releaseHeld();
  }
});

test('soundtrack mix preview uses the selected version and current unsaved controls', async ({
  page
}) => {
  await signIn(page);
  const { session, headers } = await createSession(page, 'voiceover');
  const uploaded = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: session.id,
      purpose: 'source',
      file: {
        name: 'source-video.mp4',
        mimeType: 'video/mp4',
        buffer: Buffer.from('media fixture')
      }
    }
  });
  expect(uploaded.ok()).toBeTruthy();

  await page.route(
    `**/api/v1/sessions/${session.id}/generation-runs*`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          items: [
            {
              id: 'preview-completed-run',
              status: 'completed',
              label: 'Run 1: Preview voice',
              assembly: {
                id: 'preview-completed-assembly',
                status: 'completed'
              }
            }
          ]
        })
      });
    }
  );
  const previewArtifact = {
    id: 'ducking-preview-artifact',
    session_id: session.id,
    kind: 'audio',
    role: 'mix_preview',
    relative_path: `sessions/${session.storage_key}/previews/soundtrack-mix-preview.wav`,
    mime_type: 'audio/wav',
    size_bytes: 4096,
    content_hash: 'preview-settings-hash',
    state: 'current',
    metadata_json: {},
    created_at: new Date().toISOString()
  };
  let previewPayload: Record<string, unknown> | null = null;
  await page.route(
    `**/api/v1/sessions/${session.id}/output-mix-preview`,
    async (route) => {
      previewPayload = route.request().postDataJSON() as Record<
        string,
        unknown
      >;
      await route.fulfill({
        status: 202,
        contentType: 'application/json',
        body: JSON.stringify({
          id: 'ducking-preview-job',
          kind: 'output.mix_preview',
          session_id: session.id,
          status: 'queued',
          progress: 0,
          created_at: new Date().toISOString()
        })
      });
    }
  );
  await page.route('**/api/v1/jobs/ducking-preview-job', async (route) => {
    await route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({
        id: 'ducking-preview-job',
        kind: 'output.mix_preview',
        session_id: session.id,
        status: 'succeeded',
        progress: 1,
        result_json: {
          artifact_id: previewArtifact.id,
          artifact: previewArtifact,
          start_seconds: 4.3,
          duration_seconds: 12,
          automatic_start: true
        },
        created_at: new Date().toISOString()
      })
    });
  });

  await page.goto(`/sessions/${session.id}/output`);
  await expect(
    page.getByRole('combobox', { name: 'Audio version', exact: true })
  ).toHaveValue('preview-completed-run');
  await page
    .locator('select:has(option[value="very_strong"])')
    .selectOption('very_strong');
  await page.getByLabel('Source level (dB)').fill('-3');
  await page.getByLabel('Voiceover level (dB)').fill('1.5');
  await page.getByRole('button', { name: 'Preview 12 seconds' }).click();

  await expect(
    page.getByRole('heading', { name: 'soundtrack-mix-preview.wav' })
  ).toBeVisible();
  await expect(page.locator('audio')).toHaveAttribute(
    'src',
    `/api/v1/artifacts/${previewArtifact.id}/content?v=preview-settings-hash`
  );
  expect(previewPayload).toMatchObject({
    generation_run_id: 'preview-completed-run',
    start_seconds: null,
    duration_seconds: 12,
    mix_source_gain_db: -3,
    mix_voice_gain_db: 1.5,
    mix_ducking: 'very_strong'
  });
});

test('Create export sends an explicit voiceover-only contract when no source is attached', async ({
  page
}) => {
  await signIn(page);
  const { session } = await createSession(page, 'voiceover');

  await page.route(
    `**/api/v1/sessions/${session.id}/generation-runs*`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          items: [
            {
              id: 'voiceover-only-run',
              status: 'completed',
              label: 'Run 1: Voiceover only',
              assembly: {
                id: 'voiceover-only-assembly',
                status: 'completed',
                settings_hash: 'voiceover-only-settings'
              }
            }
          ]
        })
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/settings/output`,
    async (route) => {
      if (route.request().method() !== 'PATCH') {
        await route.fallback();
        return;
      }
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ revision: 1, effective: {}, override: {} })
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/settings/resolve`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          value: {},
          settings_hash: 'voiceover-only-settings'
        })
      });
    }
  );
  let exportPayload: Record<string, unknown> | null = null;
  let voiceoverAssemblyCalls = 0;
  let voiceoverExportCalls = 0;
  await page.route(
    `**/api/v1/sessions/${session.id}/output-assemblies`,
    async (route) => {
      voiceoverAssemblyCalls += 1;
      await route.fulfill({
        status: 202,
        contentType: 'application/json',
        body: JSON.stringify({ id: 'unexpected-assembly', status: 'queued' })
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/stages/export/run`,
    async (route) => {
      voiceoverExportCalls += 1;
      exportPayload = route.request().postDataJSON() as Record<string, unknown>;
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          id: 'voiceover-only-export-job',
          kind: 'export.create',
          session_id: session.id,
          status: 'queued',
          progress: 0,
          created_at: new Date().toISOString()
        })
      });
    }
  );

  await page.goto(`/sessions/${session.id}/output`);
  await expect(page.getByText('This source has no soundtrack')).toBeVisible();
  await expect(
    page.getByRole('combobox', { name: 'Audio version' })
  ).toHaveValue('voiceover-only-run');
  await page.getByRole('button', { name: 'Create export' }).click();
  await expect(page.getByText(/Export voiceove was submitted/)).toBeVisible();

  expect(exportPayload).toEqual({
    output: {
      subtitle_text_source: 'current',
      export_mode: 'media',
      audio_mode: 'dubbing_only'
    },
    generation_run_id: 'voiceover-only-run',
    audio_version_side: 'after'
  });
  expect(voiceoverAssemblyCalls).toBe(0);
  expect(voiceoverExportCalls).toBe(1);
});

test('Create export submits ONE durable export request with the pinned run', async ({
  page
}) => {
  await signIn(page);
  const { session, headers } = await createSession(page, 'voiceover');
  const uploaded = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: session.id,
      purpose: 'source',
      file: {
        name: 'source-video.mp4',
        mimeType: 'video/mp4',
        buffer: Buffer.from('media fixture')
      }
    }
  });
  expect(uploaded.ok()).toBeTruthy();

  let assemblyCalls = 0;
  let exportCalls = 0;
  let exportPayload: Record<string, unknown> | null = null;
  await page.route(
    `**/api/v1/sessions/${session.id}/generation-runs*`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          items: [
            {
              id: 'completed-run',
              status: 'completed',
              label: 'Run 1: Test voice',
              assembly: {
                id: 'stale-assembly',
                status: 'completed',
                settings_hash: 'stale'
              }
            }
          ]
        })
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/output-assemblies`,
    async (route) => {
      assemblyCalls += 1;
      await route.fulfill({
        status: 202,
        contentType: 'application/json',
        body: JSON.stringify({ id: 'unexpected-assembly', status: 'queued' })
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/stages/export/run`,
    async (route) => {
      exportCalls += 1;
      exportPayload = route.request().postDataJSON() as Record<string, unknown>;
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          id: 'single-export-job',
          kind: 'export.variant',
          session_id: session.id,
          status: 'queued',
          progress: 0,
          created_at: new Date().toISOString()
        })
      });
    }
  );

  await page.goto(`/sessions/${session.id}/output`);
  await expect(
    page.getByRole('combobox', { name: 'Audio version', exact: true })
  ).toHaveValue('completed-run');
  await page.getByLabel('Audio result').selectOption('mixed');
  await page.getByLabel('Maximum speed-up').fill('1.25');
  await page.getByRole('button', { name: 'Create export' }).click();
  await expect(page.getByText(/Export single-e was submitted/)).toBeVisible({
    timeout: 10_000
  });

  // The export stage owns assembly server-side: exactly one export POST and
  // zero separate frontend assembly requests, with the pinned run attached.
  expect(exportCalls).toBe(1);
  expect(assemblyCalls).toBe(0);
  expect(exportPayload).toEqual({
    output: {
      subtitle_text_source: 'current',
      export_mode: 'media',
      audio_mode: 'mixed',
      video_tail_extension_policy: 'ask'
    },
    generation_run_id: 'completed-run',
    audio_version_side: 'after'
  });
});

test('Navigation after an accepted export job does not resubmit the export', async ({
  page
}) => {
  await signIn(page);
  const { session, headers } = await createSession(page, 'voiceover');
  const uploaded = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: session.id,
      purpose: 'source',
      file: {
        name: 'source-video.mp4',
        mimeType: 'video/mp4',
        buffer: Buffer.from('media fixture')
      }
    }
  });
  expect(uploaded.ok()).toBeTruthy();

  let assemblyCalls = 0;
  let exportCalls = 0;
  await page.route(
    `**/api/v1/sessions/${session.id}/generation-runs*`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          items: [
            {
              id: 'completed-run',
              status: 'completed',
              label: 'Run 1: Test voice',
              assembly: {
                id: 'finished-assembly',
                status: 'completed',
                settings_hash: 'current-settings'
              }
            }
          ]
        })
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/output-assemblies`,
    async (route) => {
      assemblyCalls += 1;
      await route.fulfill({
        status: 202,
        contentType: 'application/json',
        body: JSON.stringify({ id: 'finished-assembly', status: 'queued' })
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/stages/export/run`,
    async (route) => {
      exportCalls += 1;
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          id: 'durable-export-job',
          kind: 'export.create',
          session_id: session.id,
          status: 'queued',
          progress: 0,
          created_at: new Date().toISOString()
        })
      });
    }
  );

  await page.goto(`/sessions/${session.id}/output`);
  await expect(
    page.getByRole('combobox', { name: 'Audio version', exact: true })
  ).toHaveValue('completed-run');
  await page.getByLabel('Audio result').selectOption('mixed');
  await page.getByRole('button', { name: 'Create export' }).click();
  await expect(page.getByText(/Export durable- was submitted/)).toBeVisible({
    timeout: 10_000
  });
  expect(exportCalls).toBe(1);

  // Leaving the page after the job was accepted must not repeat the request:
  // the durable server job continues on its own (mock contract here; the real
  // durable behavior is covered backend-side).
  await page.goto('/');
  await page.goto(`/sessions/${session.id}/output`);
  await expect(
    page.getByRole('button', { name: 'Create export' })
  ).toBeVisible();
  expect(exportCalls).toBe(1);
  expect(assemblyCalls).toBe(0);
});

test('Create export rejects mixed media when generated audio is unavailable', async ({
  page
}) => {
  await signIn(page);
  const { session, headers } = await createSession(page, 'voiceover');
  const uploaded = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: session.id,
      purpose: 'source',
      file: {
        name: 'source-video.mp4',
        mimeType: 'video/mp4',
        buffer: Buffer.from('media fixture')
      }
    }
  });
  expect(uploaded.ok()).toBeTruthy();
  await attachExportSubtitles(
    page,
    session.id,
    headers,
    (await uploaded.json()).source_asset_id
  );

  let exportCalls = 0;
  let assemblyCalls = 0;
  await page.route(
    `**/api/v1/sessions/${session.id}/generation-runs*`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ items: [] })
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/output-assemblies`,
    async (route) => {
      assemblyCalls += 1;
      await route.fulfill({
        status: 202,
        contentType: 'application/json',
        body: JSON.stringify({ id: 'unexpected-assembly', status: 'queued' })
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/stages/export/run`,
    async (route) => {
      exportCalls += 1;
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          id: 'guard-export-job',
          kind: 'export.create',
          session_id: session.id,
          status: 'queued',
          progress: 0,
          created_at: new Date().toISOString()
        })
      });
    }
  );

  await page.goto(`/sessions/${session.id}/output`);
  await page.getByLabel('Audio result').selectOption('mixed');
  await page.getByRole('button', { name: 'Create export' }).click();
  await expect(
    page.getByText(
      'Assemble the current recordings in Generation before exporting.'
    )
  ).toBeVisible({ timeout: 10_000 });

  expect(exportCalls).toBe(0);
  expect(assemblyCalls).toBe(0);
});

test('Create export accepts legacy audio when nothing was assembled', async ({
  page
}) => {
  await signIn(page);
  const { session, headers } = await createSession(page, 'voiceover');
  const uploaded = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: session.id,
      purpose: 'source',
      file: {
        name: 'source-video.mp4',
        mimeType: 'video/mp4',
        buffer: Buffer.from('media fixture')
      }
    }
  });
  expect(uploaded.ok()).toBeTruthy();
  await attachExportSubtitles(
    page,
    session.id,
    headers,
    (await uploaded.json()).source_asset_id
  );

  let exportCalls = 0;
  await page.route(
    `**/api/v1/sessions/${session.id}/generation-runs*`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ items: [] })
      });
    }
  );
  // The export falls back to current dubbing audio from before assemblies.
  await page.route('**/api/v1/artifacts?*', async (route) => {
    const url = new URL(route.request().url());
    const response = await route.fetch();
    const payload = await response.json();
    if (
      url.searchParams.get('output_only') === 'true' &&
      !url.searchParams.get('role')
    )
      payload.items = [
        {
          id: 'legacy-dubbing-audio',
          session_id: session.id,
          kind: 'audio',
          role: 'dubbing_audio',
          state: 'current',
          path: 'legacy-dubbing.wav',
          mime_type: 'audio/wav',
          created_at: new Date().toISOString(),
          updated_at: new Date().toISOString()
        },
        ...(payload.items ?? [])
      ];
    await route.fulfill({ response, json: payload });
  });
  await page.route(
    `**/api/v1/sessions/${session.id}/stages/export/run`,
    async (route) => {
      exportCalls += 1;
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          id: 'legacy-export-job',
          kind: 'export.create',
          session_id: session.id,
          status: 'queued',
          progress: 0,
          created_at: new Date().toISOString()
        })
      });
    }
  );

  await page.goto(`/sessions/${session.id}/output`);
  await page.getByLabel('Audio result').selectOption('mixed');
  await page.getByRole('button', { name: 'Create export' }).click();
  await expect(page.getByText(/Export legacy-e was submitted/)).toBeVisible({
    timeout: 10_000
  });
  await expect(
    page.getByText(
      'Assemble the current recordings in Generation before exporting.',
      // The page's version note says more; this is the guard's refusal.
      { exact: true }
    )
  ).toHaveCount(0);
  expect(exportCalls).toBe(1);
  // The reload after submitting may still be reading through the mock.
  await page.unrouteAll({ behavior: 'ignoreErrors' });
});

test('a cover stays visible in a project with hundreds of recordings', async ({
  page
}) => {
  await signIn(page);
  const { session } = await createSession(page, 'audiobook');
  // Newer recordings fill every page of the list that does not ask for covers.
  await page.route('**/api/v1/artifacts?*', async (route) => {
    const url = new URL(route.request().url());
    if (url.searchParams.get('role') === 'cover') return route.fallback();
    await route.fulfill({ json: { items: [], total: 501 } });
  });
  await page.goto(`/sessions/${session.id}/output`);
  await page.locator('input[type="file"][accept*="image"]').setInputFiles({
    name: 'ferry.png',
    mimeType: 'image/png',
    buffer: Buffer.from(
      'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGNoAAAAggCBd81ytgAAAABJRU5ErkJggg==',
      'base64'
    )
  });
  const cover = page.getByRole('img', { name: 'ferry.png' });
  await expect(cover).toBeVisible();
  await page.reload();
  await expect(cover).toBeVisible();
});

test('video output replaces the frozen-tail limit with a per-export choice', async ({
  page
}) => {
  await signIn(page);
  const { session, headers } = await createSession(page, 'voiceover');
  const uploaded = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: session.id,
      purpose: 'source',
      file: {
        name: 'source-video.mp4',
        mimeType: 'video/mp4',
        buffer: Buffer.from('media fixture')
      }
    }
  });
  expect(uploaded.ok()).toBeTruthy();

  await page.route(
    `**/api/v1/sessions/${session.id}/generation-runs*`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          items: [
            {
              id: 'completed-run',
              status: 'completed',
              label: 'Run 1: Test voice',
              assembly: {
                id: 'finished-assembly',
                status: 'completed',
                settings_hash: 'tail-settings'
              }
            }
          ]
        })
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/settings/resolve`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ value: {}, settings_hash: 'tail-settings' })
      });
    }
  );
  let tailAssemblyCalls = 0;
  let tailExportCalls = 0;
  await page.route(
    `**/api/v1/sessions/${session.id}/output-assemblies`,
    async (route) => {
      tailAssemblyCalls += 1;
      await route.fulfill({
        status: 202,
        contentType: 'application/json',
        body: JSON.stringify({ id: 'unexpected-assembly', status: 'queued' })
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/stages/export/run`,
    async (route) => {
      tailExportCalls += 1;
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          id: 'tail-export-job',
          kind: 'export.create',
          session_id: session.id,
          status: 'queued',
          progress: 0,
          created_at: new Date().toISOString()
        })
      });
    }
  );

  await page.goto(`/sessions/${session.id}/output`);
  await page.getByLabel('Audio result').selectOption('mixed');
  await page.getByText('Advanced video encoding').click();
  await expect(page.getByLabel('Frozen-tail limit (ms)')).toHaveCount(0);
  await expect(
    page.getByText('If speech runs past the video, you can stop the export')
  ).toBeVisible();
  await page.getByRole('button', { name: 'Create export' }).click();
  await expect(page.getByText(/Export tail-exp was submitted/)).toBeVisible({
    timeout: 10_000
  });

  const saved = await page.request.get(
    `/api/v1/sessions/${session.id}/settings/output`
  );
  const savedSettings = await saved.json();
  expect(savedSettings.override.video_tail_extension_max_ms).toBeUndefined();
  expect(tailAssemblyCalls).toBe(0);
  expect(tailExportCalls).toBe(1);
});

test('Run 8 displays merged groups and preserves original/final audio choices', async ({
  page
}) => {
  await signIn(page);
  const { session } = await createSession(page, 'voiceover');
  const versions = Array.from({ length: 19 }, (_, index) => ({
    generation_run_id: `group-${index + 1}`,
    plan_revision_id: `plan-${index + 1}`,
    sequence_number: index + 2,
    status: 'completed',
    reason: 'passage_regroup',
    repair_status: index < 9 ? 'applied' : 'not_applied',
    repair_reason: index < 9 ? null : 'duration_misfit'
  }));
  await page.route(
    `**/api/v1/sessions/${session.id}/generation-runs*`,
    (route) =>
      route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          items: [
            {
              id: 'run-8',
              session_id: session.id,
              plan_revision_id: 'original-plan',
              status: 'completed',
              progress: 1,
              operation: 'generate',
              sequence_number: 1,
              label: 'Run 8: German Voiceover',
              second_pass: 'regroup',
              timing_repair: {
                kind: 'regroup',
                result_generation_run_id: 'group-9',
                result_plan_revision_id: 'plan-9',
                result_sequence_number: 10,
                applied_count: 9,
                attempt_count: 19,
                status: 'completed',
                versions
              }
            },
            {
              id: 'group-9',
              session_id: session.id,
              plan_revision_id: 'plan-9',
              status: 'completed',
              progress: 1,
              operation: 'generate',
              sequence_number: 10,
              label: 'Accepted group 9',
              early_repair_parent_run_id: 'run-8'
            }
          ]
        })
      })
  );
  await page.goto(`/sessions/${session.id}/output`);
  const history = page.getByRole('region', { name: 'Passage regroup history' });
  await expect(history).toBeVisible();
  await expect(history.getByText(/9 groups merged/)).toBeVisible();
  await expect(
    history.getByText('19 groups regenerated: 9 accepted, 10 rejected.')
  ).toBeVisible();
  await expect(page.getByText(/blocks split/)).toHaveCount(0);
  await expect(
    history.getByRole('button', { name: 'Final audio', exact: true })
  ).toHaveAttribute('aria-pressed', 'true');
  await history.getByRole('button', { name: 'View original' }).click();
  await expect(
    history.getByRole('button', { name: 'View original' })
  ).toHaveAttribute('aria-pressed', 'true');
  await history.getByText(/Regroup details/).click();
  await expect(history.getByText(/Viewing: Original audio/)).toBeVisible();
  await expect(
    history.getByRole('button', { name: 'Inspect group 1 audio', exact: true })
  ).toBeVisible();
  await expect(history.getByText('Merge applied', { exact: true })).toHaveCount(
    9
  );
  await expect(
    history.getByText(/The regenerated group did not fit/)
  ).toHaveCount(10);
  await history
    .getByRole('button', { name: 'Final audio', exact: true })
    .click();
  await expect(
    history.getByRole('button', { name: 'Final audio', exact: true })
  ).toHaveAttribute('aria-pressed', 'true');
});

for (const action of ['stop', 'extend'] as const) {
  test(`video duration warning can ${action} the export and survives reload`, async ({
    page
  }) => {
    await signIn(page);
    if (action === 'stop')
      await page.setViewportSize({ width: 390, height: 844 });
    const { session } = await createSession(page, 'voiceover');
    const warning = {
      id: 'duration-warning-job',
      kind: 'export.variant',
      session_id: session.id,
      status: 'failed',
      progress: 0.76,
      created_at: new Date().toISOString(),
      error_code: 'VideoTailExtensionRequired',
      error_message:
        'Generated speech is 35.00 seconds longer than the video. Freeze the last frame and extend the video by 35.04 seconds to keep all speech. This requires reencoding the video.',
      result_json: {} as Record<string, unknown>
    };
    const continuation = {
      id: 'continued-export-job',
      kind: 'export.variant',
      session_id: session.id,
      status: 'queued',
      progress: 0,
      created_at: new Date().toISOString()
    };
    let jobs: object[] = [warning];
    let decisions = 0;
    let newExportRequests = 0;
    await mockExportJobs(page, session.id, () => jobs);
    await page.route(
      `**/api/v1/sessions/${session.id}/stages/export/run`,
      (route) => {
        newExportRequests += 1;
        return route.abort();
      }
    );
    await page.route(
      '**/api/v1/jobs/duration-warning-job/video-tail-decision',
      async (route) => {
        decisions += 1;
        expect(route.request().postDataJSON()).toEqual({ action });
        warning.result_json = {
          video_tail_decision: action,
          ...(action === 'extend'
            ? { continuation_job_id: continuation.id }
            : {})
        };
        jobs = action === 'extend' ? [continuation, warning] : [warning];
        await route.fulfill({
          status: action === 'extend' ? 202 : 200,
          contentType: 'application/json',
          body: JSON.stringify(action === 'extend' ? continuation : warning)
        });
      }
    );
    await page.goto(`/sessions/${session.id}/output`);
    const notice = page
      .getByRole('alert')
      .filter({ hasText: '35.00 seconds longer' });
    await expect(notice).toBeVisible();
    await expect(notice).toContainText('35.04 seconds');
    const stop = page.getByRole('button', { name: 'Stop export', exact: true });
    const extend = page.getByRole('button', {
      name: 'Freeze last frame and continue',
      exact: true
    });
    await expect(stop).toBeVisible();
    await expect(extend).toBeVisible();
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth - innerWidth
      )
    ).toBeLessThanOrEqual(1);
    await page.screenshot({
      path: test.info().outputPath(`pandrator-tail-${action}.png`),
      fullPage: true
    });
    await (action === 'stop' ? stop : extend).click();
    await expect(
      page.getByText(
        action === 'stop'
          ? 'Export stopped. The prepared speech is available for another export.'
          : 'Export continuing with the last frame frozen for the full extra duration.'
      )
    ).toBeVisible();
    await expect(stop).toHaveCount(0);
    await expect(extend).toHaveCount(0);
    await page.reload();
    await expect(
      page.getByText(action === 'stop' ? 'Stopped export' : 'Continued export')
    ).toBeVisible();
    await expect(stop).toHaveCount(0);
    await expect(extend).toHaveCount(0);
    expect(decisions).toBe(1);
    expect(newExportRequests).toBe(0);
  });
}

for (const target of ['media', 'subtitles']) {
  for (const textSource of ['current', 'generation_run']) {
    test(`subtitle text ${textSource} is independent of audio for ${target} exports`, async ({
      page
    }) => {
      await signIn(page);
      const { session, headers } = await createSession(page, 'voiceover');
      const uploaded = await page.request.post('/api/v1/uploads', {
        headers,
        multipart: {
          session_id: session.id,
          purpose: 'source',
          file: {
            name: 'source-video.mp4',
            mimeType: 'video/mp4',
            buffer: Buffer.from('media fixture')
          }
        }
      });
      expect(uploaded.ok()).toBeTruthy();
      await attachExportSubtitles(
        page,
        session.id,
        headers,
        (await uploaded.json()).source_asset_id
      );
      await page.route(
        `**/api/v1/sessions/${session.id}/generation-runs*`,
        (route) =>
          route.fulfill({
            contentType: 'application/json',
            body: JSON.stringify({
              items: [
                {
                  id: 'old-audio-run',
                  status: 'completed',
                  label: 'Run 1: Historical audio'
                }
              ]
            })
          })
      );
      let payload: Record<string, unknown> | null = null;
      await page.route(
        `**/api/v1/sessions/${session.id}/stages/export/run`,
        (route) => {
          payload = route.request().postDataJSON();
          return route.fulfill({
            contentType: 'application/json',
            body: JSON.stringify({
              id: 'subtitle-source-export',
              kind: 'export.create',
              session_id: session.id,
              status: 'queued',
              progress: 0,
              created_at: new Date().toISOString()
            })
          });
        }
      );
      await page.goto(`/sessions/${session.id}/output`);
      await expect(
        page.getByRole('combobox', { name: 'Audio version', exact: true })
      ).toHaveValue('old-audio-run');
      await page.getByLabel('Export target').selectOption(target);
      if (target === 'media') {
        await page.getByLabel('Audio result').selectOption('mixed');
        await page
          .getByRole('combobox', { name: 'Subtitles', exact: true })
          .selectOption('burned');
      }
      await expect(
        page.getByRole('combobox', { name: 'Subtitle text', exact: true })
      ).toHaveValue('current');
      await page
        .getByRole('combobox', { name: 'Subtitle text', exact: true })
        .selectOption(textSource);
      await page
        .getByRole('button', { name: 'Create export', exact: true })
        .click();
      await expect(
        page.getByText(/Export subtitle was submitted/)
      ).toBeVisible();
      expect(payload).toMatchObject({
        output: { export_mode: target, subtitle_text_source: textSource }
      });
      if (target === 'media' || textSource === 'generation_run') {
        expect(payload).toMatchObject({ generation_run_id: 'old-audio-run' });
      } else {
        expect(payload).not.toHaveProperty('generation_run_id');
      }
      await page.reload();
      await expect(
        page.getByRole('combobox', { name: 'Subtitle text', exact: true })
      ).toHaveValue(textSource);
      if (textSource === 'generation_run') {
        await page
          .getByRole('combobox', { name: 'Audio version', exact: true })
          .selectOption('');
        if (target === 'subtitles')
          // Subtitle text alone uses no generated audio, so nothing names one.
          await expect(page.getByTestId('export-audio-version')).toHaveCount(0);
        await page
          .getByRole('button', { name: 'Create export', exact: true })
          .click();
        await expect(
          page.getByText(
            'Select an Audio version to use its historical subtitle text.'
          )
        ).toBeVisible();
      }
      await page.setViewportSize({ width: 390, height: 844 });
      expect(
        await page.evaluate(
          () => document.documentElement.scrollWidth - innerWidth
        )
      ).toBeLessThanOrEqual(1);
      await page.screenshot({
        path: test.info().outputPath('subtitle-text-mobile.png'),
        fullPage: true
      });
    });
  }
}

import { expect, test, type Page } from '@playwright/test';

async function editor(
  page: Page,
  action: 'render' | 'propose',
  failed = false,
  options: {
    timingWarnings?: boolean;
    startAction?: boolean;
    wordless?: boolean;
    /** The recording has an address, which answers 404. */
    recording?: boolean;
    /** The job already runs when the page is opened. */
    resumed?: boolean;
  } = {}
) {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(
    page.getByRole('button', { name: 'Sign in', exact: true })
  ).toBeHidden();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': auth.csrf_token },
    data: {
      interface_mode: 'advanced',
      name: `Edit completion ${Date.now()}`,
      workflow_kind: 'media_edit'
    }
  });
  expect(created.ok()).toBeTruthy();
  const session = await created.json();
  const artifact = {
    id: 'completion-video',
    role: 'source',
    kind: 'video',
    filename: 'recording.mp4',
    ...(options.recording && {
      content_url: '/api/v1/artifacts/completion-video/content'
    })
  };
  let revision = 1;
  let stateReads = 0;
  let jobReads = 0;
  let allowCompletion = false;
  const errors: string[] = [];
  page.on('pageerror', (error) => errors.push(String(error)));
  const state = () => ({
    session_id: session.id,
    workflow_kind: 'media_edit',
    readiness: { ready: true, source_media_artifact: artifact },
    plan: {
      plan_id: 'completion-plan',
      revision_id: `revision-${revision}`,
      revision,
      source_media_artifact: artifact,
      editorial_transcript_artifact: {
        ...artifact,
        id: 'completion-captions',
        kind: 'srt'
      },
      duration_ms: 60000,
      instructions: 'Remove setup chatter.',
      keep_ranges: [{ id: 'keep-1', start_ms: 10000, end_ms: 55000 }],
      cues: [
        {
          id: 'cue-1',
          start_ms: 10000,
          end_ms: 18000,
          text:
            stateReads > 1
              ? 'Refreshed public presentation.'
              : 'Welcome to the public presentation.',
          speaker: 'Presenter',
          words: [],
          timing_source: 'captions',
          timing_confidence: null,
          timing_flags: options.timingWarnings
            ? ['cue_overlap', 'word_overlap', 'word_order_conflict']
            : options.wordless
              ? ['incomplete_word_coverage']
              : []
        },
        ...(options.timingWarnings
          ? [
              {
                id: 'cue-2',
                start_ms: 17000,
                end_ms: 24000,
                text: 'The second speaker overlaps briefly.',
                speaker: 'Guest',
                words: [],
                timing_source: 'captions',
                timing_flags: ['cue_overlap', 'word_overlap']
              },
              {
                id: 'cue-3',
                start_ms: 30000,
                end_ms: 33000,
                text: 'This cue has clear timing.',
                words: [],
                timing_source: 'captions',
                timing_flags: []
              }
            ]
          : [])
      ],
      timing_diagnostics: options.timingWarnings
        ? {
            cue_overlap_events: 1,
            word_overlap_events: 1,
            word_order_conflicts: 1,
            affected_cue_count: 2
          }
        : undefined,
      evidence: {},
      operation: {},
      reviewed: false,
      content_hash: 'completion-hash',
      created_at: new Date().toISOString()
    },
    rendered:
      action === 'render' && allowCompletion && !failed
        ? {
            media: {
              ...artifact,
              id: 'rendered-video',
              filename: 'media-edit-r2.mp4',
              mime_type: 'video/mp4',
              size_bytes: 1_500_000
            },
            subtitles: {
              ...artifact,
              id: 'rendered-captions',
              kind: 'srt',
              filename: 'media-edit-r2.srt',
              content_url: '/api/v1/artifacts/rendered-captions/content'
            },
            duration_ms: 45_000
          }
        : null
  });
  await page.route(
    `**/api/v1/sessions/${session.id}/media-edit`,
    async (route) => {
      if (route.request().method() === 'PUT') revision++;
      else stateReads++;
      await route.fulfill({ json: state() });
    }
  );
  await page.route('**/api/v1/artifacts/completion-video/waveform**', (route) =>
    route.fulfill({
      json: { points: [0, 0.3, 0.7, 0.1], start_ms: 0, end_ms: 60000 }
    })
  );
  await page.route('**/api/v1/artifacts/completion-video/content', (route) =>
    route.fulfill({ status: 404 })
  );
  await page.route('**/api/v1/capabilities**', (route) =>
    route.fulfill({
      json: {
        ffmpeg: {
          available: true,
          burn_video_encoders: [
            { id: 'libx264', label: 'H.264', hardware: false, codec: 'h264' }
          ]
        }
      }
    })
  );
  await page.route('**/api/v1/providers', (route) =>
    route.fulfill({
      json: {
        items: [
          {
            id: 'test-provider',
            provider_key: 'openai',
            label: 'Test provider',
            enabled: true
          }
        ]
      }
    })
  );
  await page.route('**/api/v1/providers/test-provider/models', (route) =>
    route.fulfill({
      json: {
        items: [{ model_id: 'test-model', is_active: true, is_default: true }]
      }
    })
  );
  const job = {
    id: 'completion-job',
    kind: `media_edit.${action}`,
    progress: 0,
    created_at: new Date().toISOString()
  };
  await page.route(
    `**/api/v1/sessions/${session.id}/media-edit/${action}`,
    (route) =>
      route.fulfill({ status: 202, json: { ...job, status: 'queued' } })
  );
  await page.route('**/api/v1/jobs/completion-job', async (route) => {
    jobReads++;
    if (options.resumed && jobReads === 2)
      return route.fulfill({ status: 502, body: 'Bad gateway' });
    await route.fulfill({
      json: {
        ...job,
        status: allowCompletion
          ? failed
            ? 'failed'
            : 'succeeded'
          : jobReads === 1
            ? 'running'
            : 'cancel_requested',
        progress: allowCompletion ? 1 : 0.5,
        error_message: failed ? 'The encoder could not read the source.' : null,
        result_json: {
          media_artifact_id: 'rendered-video',
          subtitle_artifact_id: 'rendered-captions'
        }
      }
    });
  });
  if (options.resumed)
    await page.route('**/api/v1/jobs?**', async (route) => {
      const kind = new URL(route.request().url()).searchParams.get('kind');
      if (!kind?.startsWith('media_edit.')) return route.fallback();
      await route.fulfill({
        json: {
          items: kind === job.kind ? [{ ...job, status: 'running' }] : []
        }
      });
    });
  await page.goto(`/sessions/${session.id}/edit`);
  await expect(
    page.getByRole('button', { name: 'Render', exact: true })
  ).toBeVisible({ timeout: 20_000 });
  if (options.resumed) {
    await expect.poll(() => jobReads).toBeGreaterThanOrEqual(3);
    return {
      stateReads: () => stateReads,
      jobReads: () => jobReads,
      finish: () => (allowCompletion = true),
      errors
    };
  }
  if (options.startAction === false)
    return { stateReads: () => stateReads, errors };
  if (action === 'render') {
    await page.getByRole('button', { name: 'Render', exact: true }).click();
    await page
      .getByRole('button', { name: 'Start render', exact: true })
      .click();
  } else {
    await page.getByRole('button', { name: 'Process', exact: true }).click();
    await page.getByRole('button', { name: /A language model/ }).click();
    await page
      .getByRole('button', { name: 'Generate proposal', exact: true })
      .click();
  }
  await expect.poll(() => jobReads).toBeGreaterThanOrEqual(2);
  await expect(
    page.getByRole('button', { name: 'Save', exact: true })
  ).toBeDisabled();
  expect(stateReads).toBe(1);
  allowCompletion = true;
  return { stateReads: () => stateReads, errors };
}

for (const width of [1280, 390]) {
  test(`timing warnings identify and filter affected recording cues at ${width}px`, async ({
    page
  }, info) => {
    await page.setViewportSize({ width, height: 844 });
    const observed = await editor(page, 'render', false, {
      timingWarnings: true,
      startAction: false
    });
    const warnings = page.getByRole('region', {
      name: 'Timing warnings',
      exact: true
    });
    await expect(warnings).toContainText('Timing warnings in 2 cues');
    await warnings
      .getByRole('button', { name: 'Review timing warnings' })
      .click();
    const filter = page.getByLabel('Only timing warnings (2)', { exact: true });
    await expect(filter).toBeChecked();
    await expect(page.locator('.transcript .cue')).toHaveCount(2);
    await expect(
      page.getByText('Word times run backwards', { exact: true })
    ).toBeVisible();
    await page.screenshot({
      path: info.outputPath(`timing-warnings-${width}.png`)
    });
    const geometry = await page.evaluate(() => ({
      width: window.innerWidth,
      scroll: document.documentElement.scrollWidth
    }));
    expect(geometry.scroll).toBeLessThanOrEqual(geometry.width + 1);
    if (width === 390) {
      const drawer = page.getByRole('dialog', {
        name: 'Transcript & details',
        exact: true
      });
      await expect(drawer).toBeVisible();
      await page.keyboard.press('Escape');
      await expect(drawer).toBeHidden();
      const trigger = warnings.getByRole('button', {
        name: 'Review timing warnings'
      });
      await expect(trigger).toBeFocused();
      await trigger.click();
      await expect(filter).toBeChecked();
    }
    await filter.uncheck();
    await expect(page.locator('.transcript .cue')).toHaveCount(3);
    await page
      .getByRole('button', { name: /The second speaker overlaps briefly/ })
      .click();
    await expect
      .poll(() =>
        page
          .locator('video')
          .evaluate((video) => (video as HTMLVideoElement).currentTime)
      )
      .toBe(17);
    expect(observed.errors).toEqual([]);
  });
}

for (const action of ['render', 'propose'] as const) {
  test(`successful media-edit ${action} refreshes the plan and restores controls`, async ({
    page
  }, testInfo) => {
    const observed = await editor(page, action);
    const finished = page.getByRole('region', { name: 'Your video is ready' });
    await expect(
      action === 'render'
        ? finished
        : page.getByText(/The agent proposal is ready\./)
    ).toBeVisible();
    await expect.poll(observed.stateReads).toBe(2);
    await expect(
      page.getByText('Refreshed public presentation.', { exact: true })
    ).toBeVisible();
    await expect(
      page.getByRole('button', { name: 'Save', exact: true })
    ).toBeEnabled();
    await expect(page.getByRole('alert')).toHaveCount(0);
    if (action === 'render') {
      await expect(finished).toContainText(
        'recording (edited).mp4 · 0:45 · 1.4 MB'
      );
      const download = finished.getByRole('link', { name: 'Download' });
      await expect(download).toHaveAttribute(
        'href',
        '/api/v1/artifacts/rendered-video/content'
      );
      await expect(download).toHaveAttribute(
        'download',
        'recording (edited).mp4'
      );
      await expect(
        page.getByRole('link', { name: 'Subtitles', exact: true })
      ).toHaveAttribute('href', '/api/v1/artifacts/rendered-captions/content');
      const videoBox = await page.locator('video').first().boundingBox();
      const transcriptBox = await page
        .locator('[data-workspace-tools]')
        .boundingBox();
      expect(transcriptBox!.x).toBeGreaterThanOrEqual(
        videoBox!.x + videoBox!.width - 1
      );
      await page.screenshot({
        path: testInfo.outputPath('render-desktop.png'),
        fullPage: true
      });
      await page.setViewportSize({ width: 390, height: 844 });
      await expect
        .poll(() => page.evaluate(() => document.documentElement.scrollWidth))
        .toBe(390);
      const drawer = page.getByRole('dialog', {
        name: 'Transcript & details',
        exact: true
      });
      await expect(drawer).toBeVisible();
      await page.keyboard.press('Escape');
      await expect(drawer).toBeHidden();
      await expect(
        page.getByRole('button', {
          name: 'Show transcript & details',
          exact: true
        })
      ).toBeVisible();
      await page.screenshot({
        path: testInfo.outputPath('render-mobile.png'),
        fullPage: true
      });
    }
    expect(observed.errors).toEqual([]);
  });
}

test('failed media-edit render keeps its error and does not refresh the plan', async ({
  page
}) => {
  const observed = await editor(page, 'render', true);
  await expect(page.getByRole('alert')).toContainText(
    'The encoder could not read the source.'
  );
  await expect(
    page.getByRole('button', { name: 'Save', exact: true })
  ).toBeEnabled();
  expect(observed.stateReads()).toBe(1);
  await expect(
    page.getByRole('region', { name: 'Your video is ready' })
  ).toHaveCount(0);
  expect(observed.errors).toEqual([]);
});

test('a render that runs when the page is opened is followed to its end', async ({
  page
}) => {
  const observed = await editor(page, 'render', false, { resumed: true });
  // One of the requests failed on the way; the progress goes on.
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(
    page.getByRole('button', { name: 'Save', exact: true })
  ).toBeDisabled();
  observed.finish!();
  await expect(
    page.getByRole('region', { name: 'Your video is ready' })
  ).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Save', exact: true })
  ).toBeEnabled();
  expect(observed.errors).toEqual([]);
});

test('nothing is asked for after the page is left', async ({ page }) => {
  const observed = await editor(page, 'render', false, { resumed: true });
  await page.getByRole('link', { name: 'Overview', exact: true }).click();
  await expect(
    page.getByRole('button', { name: 'Render', exact: true })
  ).toBeHidden();
  const reads = observed.jobReads!();
  await page.waitForTimeout(3_000);
  expect(observed.jobReads!()).toBe(reads);
});

test('captions without word times give a quiet note and no warnings', async ({
  page
}) => {
  await editor(page, 'render', false, { wordless: true, startAction: false });
  await expect(
    page.getByText('No word times: cuts fall between captions.')
  ).toBeVisible();
  await expect(
    page.getByRole('region', { name: 'Timing warnings' })
  ).toHaveCount(0);
  await expect(page.locator('.transcript .cue')).toHaveCount(1);
  await expect(page.getByText('Caption timing overlaps')).toHaveCount(0);
});

type Range = { id?: string; start_ms: number; end_ms: number; label?: string };

/** The editor with a stand-in that stores the plan as the server does. */
async function cutEditor(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.locator('.app-shell')).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const session = await (
    await page.request.post('/api/v1/sessions', {
      headers: { 'X-CSRF-Token': auth.csrf_token },
      data: {
        interface_mode: 'advanced',
        name: `Cuts ${Date.now()}`,
        workflow_kind: 'media_edit'
      }
    })
  ).json();
  const artifact = {
    id: 'cut-video',
    role: 'source',
    kind: 'video',
    filename: 'recording.mp4',
    content_url: '/api/v1/artifacts/cut-video/content'
  };
  const whole: Range[] = [{ id: 'keep-1', start_ms: 0, end_ms: 60000 }];
  const server = {
    revision: 1,
    keep: [
      { id: 'keep-1', start_ms: 5000, end_ms: 12000 },
      { id: 'keep-2', start_ms: 20000, end_ms: 60000 }
    ] as Range[],
    otherRecording: false,
    instructions: 'Remove setup chatter.',
    run: null as { id: string; status: string } | null,
    requests: [] as { path: string; body: Record<string, unknown> }[]
  };
  const state = () => ({
    session_id: session.id,
    workflow_kind: 'media_edit',
    readiness: { ready: true, source_media_artifact: artifact },
    plan: {
      plan_id: 'cut-plan',
      revision_id: `revision-${server.revision}`,
      revision: server.revision,
      source_media_artifact: artifact,
      editorial_transcript_artifact: { ...artifact, id: 'cues', kind: 'srt' },
      duration_ms: 60000,
      instructions: server.instructions,
      keep_ranges: server.keep,
      cues: [],
      evidence: {},
      operation: {},
      reviewed: true,
      content_hash: 'hash',
      created_at: new Date().toISOString()
    }
  });
  const root = `/api/v1/sessions/${session.id}/media-edit`;
  await page.route(
    (url) => url.pathname === root || url.pathname.startsWith(`${root}/`),
    async (route) => {
      const request = route.request();
      if (request.method() !== 'GET') {
        const body = request.postDataJSON();
        server.requests.push({
          path: new URL(request.url()).pathname.slice(root.length),
          body
        });
        if (request.method() === 'PUT') {
          if (request.headers()['if-match'] !== `"${server.revision}"`)
            return route.fulfill({
              status: 409,
              json: { error: { code: 'conflict', message: 'Changed.' } }
            });
          server.keep = body.keep_ranges;
        } else if (body.keep_cuts === false || server.otherRecording)
          server.keep = whole;
        server.revision += 1;
      }
      await route.fulfill({ json: state() });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/media-edit-dispatch-runs?*`,
    (route) =>
      route.fulfill({ json: { items: server.run ? [server.run] : [] } })
  );
  await page.route('**/api/v1/media-edit-dispatch-runs/*', (route) =>
    route.fulfill({ json: server.run })
  );
  await page.route('**/api/v1/artifacts/cut-video/waveform**', (route) =>
    route.fulfill({ json: { points: [0, 0.3], start_ms: 0, end_ms: 60000 } })
  );
  await page.route('**/api/v1/artifacts/cut-video/content', (route) =>
    route.fulfill({ status: 404 })
  );
  const url = `/sessions/${session.id}/edit`;
  const cuts = page.locator('article.cut-card');
  await page.goto(url);
  await expect(cuts).toHaveCount(2);
  return { server, cuts, url };
}

const unsaved = (page: Page) =>
  page.getByText('Unsaved changes', { exact: true });
const button = (page: Page, name: string) =>
  page.getByRole('button', { name, exact: true });

test('leaving with unsaved cuts asks first, and saved cuts stay', async ({
  page
}, info) => {
  const { server, cuts, url } = await cutEditor(page);
  await expect(page.getByText('Cut 1 · Removed section')).toBeVisible();
  await expect(unsaved(page)).toHaveCount(0);
  await button(page, 'Delete cut 1').click();
  await expect(unsaved(page)).toBeVisible();

  const question = page.getByRole('alertdialog');
  await page.getByRole('link', { name: 'Alignment', exact: true }).click();
  await expect(question).toContainText('Your cuts have not been saved.');
  await question.getByRole('button', { name: 'Keep editing' }).click();
  await expect(page).toHaveURL(new RegExp(`${url}$`));
  await expect(cuts).toHaveCount(1);

  await button(page, 'Save').click();
  await expect(unsaved(page)).toHaveCount(0);
  // Nobody reviewed the changed cuts, so the request does not say so.
  expect(server.requests).toHaveLength(1);
  expect(server.requests[0].body).not.toHaveProperty('reviewed');
  await page.reload();
  await expect(cuts).toHaveCount(1);

  await button(page, 'Delete cut 1').click();
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: info.outputPath('unsaved-390.png') });
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.getByRole('link', { name: 'Alignment', exact: true }).click();
  await question.getByRole('button', { name: 'Save cuts' }).click();
  await expect(page).not.toHaveURL(new RegExp(`${url}$`));
  expect(server.keep.map((item) => [item.start_ms, item.end_ms])).toEqual([
    [0, 60000]
  ]);
});

test('Rebuild asks before it touches the cuts and keeps them on request', async ({
  page
}, info) => {
  const { server, cuts } = await cutEditor(page);
  const question = page.getByRole('alertdialog', {
    name: 'Rebuild the timeline?'
  });
  await button(page, 'Rebuild').click();
  await expect(question).toBeVisible();
  await page.screenshot({ path: info.outputPath('rebuild-light.png') });
  await question.getByRole('button', { name: 'Cancel' }).click();
  expect(server.requests).toHaveLength(0);

  // Unsaved work is saved before the rebuild, so that it is kept as well.
  await button(page, 'Delete cut 1').click();
  await button(page, 'Rebuild').click();
  await question.getByRole('button', { name: 'Keep my cuts' }).click();
  await expect(question).toHaveCount(0);
  await expect(page.getByText(/Your cuts were kept/)).toBeVisible();
  await expect(cuts).toHaveCount(1);
  expect(server.requests.map((item) => item.path)).toEqual(['', '/prepare']);
  expect(server.requests[1].body).toEqual({ force: true, keep_cuts: true });

  server.otherRecording = true;
  await button(page, 'Rebuild').click();
  await question.getByRole('button', { name: 'Keep my cuts' }).click();
  await expect(page.getByText(/recording is a different one/)).toBeVisible();
  await expect(cuts).toHaveCount(0);

  // Nothing to lose, nothing to ask.
  await button(page, 'Rebuild').click();
  await expect.poll(() => server.requests.length).toBe(4);
  await expect(question).toHaveCount(0);
});

test('Rebuild can remove the cuts', async ({ page }) => {
  const { server, cuts } = await cutEditor(page);
  await button(page, 'Rebuild').click();
  await button(page, 'Remove my cuts').click();
  await expect(cuts).toHaveCount(0);
  expect(server.requests[0].body).toEqual({ force: true, keep_cuts: false });
  await expect(unsaved(page)).toHaveCount(0);

  // Instructions that were typed and never saved are still there, and unsaved.
  server.instructions = '';
  await page.reload();
  await expect(unsaved(page)).toHaveCount(0);
  await button(page, 'Process').click();
  await page.getByLabel('Editing instructions').fill('Keep only the talk.');
  await page.keyboard.press('Escape');
  await expect(unsaved(page)).toBeVisible();
  await button(page, 'Rebuild').click();
  await button(page, 'Remove my cuts').click();
  await expect.poll(() => server.requests.length).toBe(2);
  await expect(page.getByText(/timeline was rebuilt/)).toBeVisible();
  await expect(unsaved(page)).toBeVisible();
});

test('a proposal that arrives over unsaved cuts asks before it replaces them', async ({
  page
}) => {
  const { server, cuts } = await cutEditor(page);
  const question = page.getByRole('alertdialog', {
    name: 'Replace your unsaved cuts?'
  });
  const propose = async () => {
    server.run = { id: 'run-1', status: 'running' };
    await page.reload();
    await expect(cuts.first()).toBeVisible();
    await button(page, 'Delete cut 1').click();
    await expect(unsaved(page)).toBeVisible();
    server.keep = [{ id: 'keep-1', start_ms: 30000, end_ms: 40000 }];
    server.revision += 1;
    server.run = { id: 'run-1', status: 'completed' };
    await expect(question).toBeVisible();
  };
  await propose();
  await question.getByRole('button', { name: 'Keep my cuts' }).click();
  await expect(cuts).toHaveCount(1);
  await button(page, 'Save').click();
  await expect(unsaved(page)).toHaveCount(0);
  expect(server.keep.map((item) => [item.start_ms, item.end_ms])).toEqual([
    [0, 12000],
    [20000, 60000]
  ]);

  await propose();
  await question.getByRole('button', { name: 'Use the new version' }).click();
  await expect(cuts).toHaveCount(2);
  await expect(unsaved(page)).toHaveCount(0);
});

test('a cut that overlaps another one becomes one cut with it', async ({
  page
}) => {
  const { cuts } = await cutEditor(page);
  const video = page.locator('video');
  const markers = page.locator('button.marker');
  const seek = (seconds: number) =>
    video.evaluate((node, time) => {
      Object.defineProperty(node, 'currentTime', {
        configurable: true,
        writable: true,
        value: time
      });
      node.dispatchEvent(new Event('timeupdate'));
    }, seconds);
  await seek(4);
  await markers.first().click();
  await seek(9);
  await markers.nth(1).click();
  await button(page, 'Add cut').click();
  await expect(cuts).toHaveCount(2);
  const first = cuts.first().getByRole('spinbutton');
  await expect(first.first()).toHaveValue('0');
  await expect(first.nth(1)).toHaveValue('9000');
});

test('a recording the browser cannot play gets a playable preview', async ({
  page
}) => {
  // The stand-in's recording answers 404, as good as a format nobody knows.
  let prepared = false;
  await page.route(
    '**/api/v1/artifacts/completion-video/video-preview',
    async (route) => {
      if (route.request().method() === 'GET' && !prepared)
        return route.fulfill({
          status: 409,
          json: {
            error: {
              code: 'preview_preparation_required',
              message: 'A preview has to be prepared.',
              details: { can_prepare: true },
              request_id: 'test'
            }
          }
        });
      await route.fulfill({
        status: prepared ? 200 : 202,
        json: prepared
          ? {
              status: 'ready',
              content_url: '/api/v1/artifacts/completion-preview/content'
            }
          : { status: 'preparing', job_id: 'preview-job' }
      });
    }
  );
  await page.route('**/api/v1/jobs/preview-job', async (route) => {
    prepared = true;
    await route.fulfill({
      json: {
        id: 'preview-job',
        kind: 'artifact.preview',
        status: 'succeeded',
        progress: 1,
        created_at: new Date().toISOString()
      }
    });
  });
  await editor(page, 'render', false, { startAction: false, recording: true });
  await expect(
    page.getByText('Your browser cannot play this recording.')
  ).toBeVisible();
  await page
    .getByRole('button', { name: 'Prepare a playable preview' })
    .click();
  await expect(page.locator('video')).toHaveAttribute(
    'src',
    '/api/v1/artifacts/completion-preview/content'
  );
  // One preview is enough: the offer does not come back.
  await expect(
    page.getByRole('button', { name: 'Prepare a playable preview' })
  ).toHaveCount(0);
});

test('a task that waits for an assistant can be cancelled', async ({
  page
}) => {
  const { server, url } = await cutEditor(page);
  server.run = { id: 'waiting-task', status: 'ready' };
  await page.route(
    '**/api/v1/media-edit-dispatch-runs/waiting-task/terminate',
    async (route) => {
      expect(route.request().headers()['idempotency-key']).toBeTruthy();
      server.run!.status = 'cancelled';
      await route.fulfill({ json: server.run });
    }
  );
  await page.goto(url);
  await expect(page.getByText('Waiting for your assistant')).toBeVisible();
  await button(page, 'Cancel task').click();
  await expect(page.getByText('The task was cancelled')).toBeVisible();
  await expect(button(page, 'Cancel task')).toHaveCount(0);

  // It has been said, so the next visit does not say it again.
  await page.goto(url);
  await expect(button(page, 'Save')).toBeVisible();
  await expect(page.getByText('The task was cancelled')).toHaveCount(0);
});

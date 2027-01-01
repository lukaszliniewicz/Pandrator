import { expect, test, type Page } from '@playwright/test';

const row = (ordinal: number) => ({
  id: `passage-${ordinal}`,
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
  failure: null,
  takes: [
    {
      id: `take-${ordinal}`,
      artifact_id: `audio-${ordinal}`,
      status: 'completed',
      duration_ms: 1_500,
      is_active: true,
      revision: 1,
      is_current: true
    }
  ]
});

const cue = (name: string, more: object = {}) => ({
  logical_id: `cue-${name}`,
  variant_id: `variant-${name}`,
  anchor: { kind: 'after_segment', segment_id: 'passage-0' },
  playback: {
    mode: 'overlay',
    offset_ms: 0,
    gain_db: -6,
    trim_start_seconds: 0,
    fade_in_ms: 5,
    fade_out_ms: 5
  },
  included: true,
  placement_status: 'ready',
  sound: {
    name,
    artifact_id: `sound-${name}`,
    duration_seconds: 2,
    status: 'ready'
  },
  ...more
});

const openPicker = (page: Page) =>
  page.getByRole('button', { name: 'Add sound effect to segment 1' }).click();

async function project(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': auth.csrf_token },
    data: {
      interface_mode: 'advanced',
      name: `Sounds ${crypto.randomUUID()}`,
      workflow_kind: 'audiobook'
    }
  });
  const id = (await created.json()).id as string;
  const server = {
    revision: 4,
    cues: [
      cue('Rain'),
      cue('Door bell', {
        anchor: {
          kind: 'after_word',
          segment_id: 'passage-9',
          quote: 'gone',
          occurrence: 1,
          resolution: { reason: 'no_safe_quiet_gap' }
        },
        placement_status: 'needs_placement'
      })
    ],
    mix: {
      artifact_id: null as string | null,
      base_artifact_id: 'book-audio',
      job_id: null as string | null,
      status: 'idle',
      sound_plan_revision: 4,
      error: null as string | null,
      shortened_cue_ids: [] as string[]
    },
    job: { status: 'running', error_message: null as string | null },
    before: [] as ReturnType<typeof cue>[],
    changes: [] as Record<string, unknown>[],
    refuse: 0,
    searches: [] as string[]
  };
  const base = `**/api/v1/sessions/${id}`;
  await page.route(`${base}/generation-runs*`, (route) =>
    route.fulfill({ json: { items: [] } })
  );
  await page.route(`${base}/output-assemblies/latest*`, (route) =>
    route.fulfill({
      json: {
        item: {
          id: 'assembly-1',
          status: 'completed',
          artifact_id: 'book-audio',
          generation_run_id: null
        }
      }
    })
  );
  await page.route(`${base}/generation-segments?*`, (route) =>
    route.fulfill({
      json: {
        items: [row(0), row(1), row(2)],
        total: 3,
        next_cursor: null,
        plan_revision_id: 'plan-a'
      }
    })
  );
  await page.route(`${base}/sound-plan?*`, (route) =>
    route.fulfill({
      json: {
        session_id: id,
        revision: server.revision,
        plan_id: 'plan-of-sounds',
        speech_plan_revision_id: 'plan-a',
        cues: { items: server.cues, next_cursor: null }
      }
    })
  );
  await page.route(`${base}/sound-plan/mix?*`, (route) =>
    route.fulfill({ json: server.mix })
  );
  await page.route(`${base}/sound-plan/render`, (route) => {
    Object.assign(server.mix, { status: 'queued', job_id: 'mix-job' });
    server.job.status = 'queued';
    return route.fulfill({
      status: 202,
      json: { job_id: 'mix-job', status: 'queued' }
    });
  });
  await page.route(`${base}/sound-plan/cues/*`, (route) => {
    const change = route.request().postDataJSON();
    server.changes.push(change);
    if (server.refuse > 0) {
      server.refuse -= 1;
      server.revision += 1;
      return route.fulfill({
        status: 409,
        json: { error: { code: 'revision_conflict', message: 'Changed.' } }
      });
    }
    server.revision += 1;
    if (route.request().method() === 'DELETE') {
      server.before = server.cues;
      server.cues = server.cues.filter(
        (item) => !route.request().url().endsWith(item.logical_id)
      );
      return route.fulfill({ json: { revision: server.revision } });
    }
    server.cues[1] = cue('Door bell', { anchor: change.anchor });
    return route.fulfill({ json: { cue: server.cues[1] } });
  });
  await page.route(`${base}/sound-plan/restore`, (route) => {
    const change = route.request().postDataJSON();
    server.changes.push(change);
    if (change.expected_revision !== server.revision)
      return route.fulfill({
        status: 409,
        json: { error: { code: 'revision_conflict', message: 'Changed.' } }
      });
    server.revision += 1;
    server.cues = server.before;
    return route.fulfill({ json: { revision: server.revision } });
  });
  await page.route('**/api/v1/jobs/mix-job', (route) =>
    route.fulfill({
      json: { id: 'mix-job', kind: 'sound.mix', session_id: id, ...server.job }
    })
  );
  await page.route('**/api/v1/sounds?*', (route) => {
    const query = new URL(route.request().url()).searchParams;
    server.searches.push(query.get('cursor') ?? 'first');
    const from = query.get('cursor') ? 40 : 0;
    return route.fulfill({
      json: {
        items: Array.from({ length: from ? 3 : 40 }, (_, index) => ({
          id: `item-${from + index}`,
          name: `Sound ${from + index + 1}`,
          preferred_variant: null
        })),
        next_cursor: from ? null : 'page-2'
      }
    });
  });
  return { id, server };
}

const panel = (page: Page) =>
  page.getByRole('dialog', { name: 'Project sounds & music' });
const open = (page: Page) =>
  page.getByRole('button', { name: 'Project sounds and music' }).click();

test('the sounds of a passage move none of its buttons when they arrive', async ({
  page
}) => {
  const { id } = await project(page);
  let arrive = () => {};
  const held = new Promise<void>((resolve) => (arrive = resolve));
  await page.route(`**/api/v1/sessions/${id}/sound-plan?*`, async (route) => {
    await held;
    return route.fallback();
  });
  await page.goto(`/sessions/${id}/generation`);
  const row = page.locator('tr[data-segment-id="passage-0"]');
  const button = page.getByRole('button', {
    name: 'Add sound effect to segment 1'
  });
  await expect(button).toBeVisible();
  const [before, height] = [
    await button.boundingBox(),
    await row.boundingBox()
  ];

  arrive();
  const rain = row.getByRole('button', { name: 'Rain' });
  await expect(rain).toBeVisible();
  expect(await button.boundingBox()).toEqual(before);
  expect((await row.boundingBox())?.height).toBe(height?.height);

  await rain.click();
  await expect(row.getByRole('button', { name: 'Edit cue' })).toBeVisible();
  expect(await button.boundingBox()).toEqual(before);
});

test('a mix is followed to its end, also after the page was opened again, and says why it failed', async ({
  page
}) => {
  const { id, server } = await project(page);
  await page.goto(`/sessions/${id}/generation`);
  await open(page);
  await expect(panel(page)).toContainText(
    'The sounds are not in the recording yet.'
  );
  await panel(page)
    .getByRole('button', { name: 'Mix the sounds into the recording' })
    .click();
  await expect(panel(page)).toContainText('waiting to be mixed');

  server.mix.status = 'running';
  server.job.status = 'running';
  await page.reload();
  await open(page);
  await expect(panel(page)).toContainText(
    'The sounds are being mixed into the recording.'
  );
  await expect(panel(page).getByRole('button', { name: 'Stop' })).toBeVisible();
  Object.assign(server.mix, {
    status: 'failed',
    error: 'The sound “Rain” cannot be read.'
  });
  server.job = {
    status: 'failed',
    error_message: 'The sound “Rain” cannot be read.'
  };
  await expect(panel(page)).toContainText(
    'The sounds could not be mixed into the recording. The sound “Rain” cannot be read.'
  );
  await page.screenshot({
    path: test.info().outputPath('sounds.png'),
    fullPage: true
  });
  await page.keyboard.press('Escape');
  await expect(
    page.getByText('The sound “Rain” cannot be read.')
  ).toBeVisible();

  // An earlier mix that is still there does not hide that the new one failed.
  Object.assign(server.mix, {
    status: 'ready',
    artifact_id: 'earlier-mix',
    error: null,
    last_error: 'The disk is full.'
  });
  await page.reload();
  await expect(page.getByText('The disk is full.')).toBeVisible();
});

test('a sound without a place gets a new one in the list', async ({ page }) => {
  const { id, server } = await project(page);
  await page.goto(`/sessions/${id}/generation`);
  await open(page);
  await expect(panel(page)).toContainText(
    'There is no quiet moment after these words.'
  );
  await expect(
    panel(page).getByRole('button', { name: 'Place again' })
  ).toHaveCount(1);
  await panel(page).getByRole('button', { name: 'Place again' }).click();
  await expect(panel(page)).toHaveCount(0);
  const bar = page.getByText('Choose the new place of “Door bell”');
  await expect(bar).toBeVisible();
  await page.screenshot({
    path: test.info().outputPath('place-again.png'),
    fullPage: true
  });
  await page
    .getByRole('button', { name: 'Add sound effect to segment 3' })
    .click();
  await expect(bar).toHaveCount(0);
  const picker = page.getByRole('dialog', { name: 'Edit sound or music' });
  await expect(picker.getByLabel('Placement')).toHaveValue('after_segment');

  // Somebody else changed the sounds: the choices stay for the next press.
  server.refuse = 1;
  await picker.getByRole('button', { name: 'Save cue' }).click();
  await expect(picker.getByRole('alert')).toContainText(
    'Your choices are kept. Save them again.'
  );
  await picker.getByRole('button', { name: 'Save cue' }).click();
  await expect(picker).toHaveCount(0);
  expect(server.changes.map((item) => item.expected_revision)).toEqual([4, 5]);
  expect(server.changes[1]).toMatchObject({
    variant_id: 'variant-Door bell',
    anchor: { kind: 'after_segment', segment_id: 'passage-2' },
    playback: { gain_db: -6 }
  });
});

test('another volume does not confirm a place that is still to be checked', async ({
  page
}) => {
  const { id, server } = await project(page);
  await page.goto(`/sessions/${id}/generation`);
  await open(page);
  await panel(page).getByRole('button', { name: 'Edit Rain' }).click();
  const picker = page.getByRole('dialog', { name: 'Edit sound or music' });
  await picker.getByText('Gain, trim and fades').click();
  await picker.getByLabel('Gain (dB)').fill('-9');
  await picker.getByRole('button', { name: 'Save cue' }).click();
  await expect(picker).toHaveCount(0);
  expect(server.changes).toHaveLength(1);
  expect(server.changes[0]).toMatchObject({ playback: { gain_db: -9 } });
  expect(server.changes[0]).not.toHaveProperty('anchor');
});

test('every saved sound can be reached', async ({ page }) => {
  const { id, server } = await project(page);
  await page.goto(`/sessions/${id}/generation`);
  await openPicker(page);
  const picker = page.getByRole('dialog', { name: 'Add sound or music' });
  await expect(picker.getByRole('button', { name: 'Sound 40' })).toBeAttached();
  await picker.getByRole('button', { name: 'More sounds' }).click();
  await expect(picker.getByRole('button', { name: 'Sound 43' })).toBeAttached();
  await expect(
    picker.getByRole('button', { name: /^Sound 1 / })
  ).toBeAttached();
  await expect(picker.getByRole('button', { name: 'More sounds' })).toHaveCount(
    0
  );
  expect(server.searches).toEqual(['first', 'page-2']);
});

test('a chosen gain and the found sounds stay when more is looked for', async ({
  page
}) => {
  const { id } = await project(page);
  const asked: string[] = [];
  let refused = false;
  await page.route('**/api/v1/sounds?*', (route) => {
    const query = new URL(route.request().url()).searchParams;
    asked.push(`${query.get('query') ?? ''}|${query.get('cursor') ?? ''}`);
    if (refused)
      return route.fulfill({
        status: 503,
        json: { error: { code: 'busy', message: 'Try again in a moment.' } }
      });
    return route.fulfill({
      json: {
        items: [{ id: 'theme', name: 'Theme', preferred_variant: null }],
        next_cursor: 'page-2'
      }
    });
  });
  const music = (name: string) => ({
    id: `variant-${name}`,
    status: 'ready',
    artifact_id: `artifact-${name}`,
    item_id: 'theme',
    duration_seconds: 20,
    job_id: null,
    sample_rate: 48000,
    channels: 2,
    created_at: '2026-12-29T10:00:00Z',
    provenance: { kind: 'music' }
  });
  await page.route('**/api/v1/sounds/theme*', (route) =>
    route.fulfill({
      json: {
        id: 'theme',
        name: 'Theme',
        preferred_variant: music('one'),
        variants: { items: [music('one'), music('two')], next_cursor: null }
      }
    })
  );
  await page.goto(`/sessions/${id}/generation`);
  await openPicker(page);
  const picker = page.getByRole('dialog', { name: 'Add sound or music' });
  const theme = picker.getByRole('button', { name: 'Theme' }).first();
  await expect(theme).toBeVisible();

  // A search that fails leaves the list and what "More sounds" goes on with.
  refused = true;
  await picker.getByLabel('Search saved sounds').fill('rain');
  await picker.getByRole('button', { name: 'Search sounds' }).click();
  await expect(picker).toContainText('Try again in a moment.');
  refused = false;
  await picker.getByRole('button', { name: 'More sounds' }).click();
  await expect.poll(() => asked.at(-1)).toBe('|page-2');

  await theme.click();
  await picker.getByText('Gain, trim and fades').click();
  const gain = picker.getByLabel('Gain (dB)');
  await expect(gain).toHaveValue('-12');
  await gain.fill('0');
  await picker.getByLabel('Sound variant').selectOption('variant-two');
  await expect(gain).toHaveValue('0');

  // The sounds found before are still there.
  await picker.getByRole('button', { name: 'Back to sounds' }).click();
  await expect(theme).toBeVisible();
  await expect(picker.getByLabel('Search saved sounds')).toBeFocused();
});

test('a removed sound is put back with one press', async ({ page }) => {
  const { id, server } = await project(page);
  await page.goto(`/sessions/${id}/generation`);
  await open(page);
  await panel(page).getByRole('button', { name: 'Remove Rain' }).click();
  await expect(panel(page).getByText('“Rain” was removed.')).toBeVisible();
  await expect(
    panel(page).getByRole('button', { name: 'Remove Rain' })
  ).toHaveCount(0);

  const undo = panel(page).getByRole('button', { name: 'Undo' });
  await undo.click();
  await expect(
    panel(page).getByRole('button', { name: 'Remove Rain' })
  ).toBeVisible();
  await expect(undo).toHaveCount(0);
  expect(server.changes.at(-1)).toEqual({
    expected_revision: 5,
    source_plan_id: 'plan-of-sounds'
  });
});

test('a sound is not put back over the changes of somebody else', async ({
  page
}) => {
  const { id, server } = await project(page);
  await page.goto(`/sessions/${id}/generation`);
  await open(page);
  await panel(page).getByRole('button', { name: 'Remove Rain' }).click();
  const undo = panel(page).getByRole('button', { name: 'Undo' });
  await expect(undo).toBeVisible();
  // An assistant adds a sound, and the page has not noticed yet.
  server.revision += 1;
  server.cues = [...server.cues, cue('Thunder')];
  await undo.click();
  await expect(panel(page).getByRole('alert')).toHaveText(
    '“Rain” was not put back, because the sounds were changed in the meantime. Add it again in its passage.'
  );
  await expect(panel(page).getByText('Thunder')).toBeVisible();
});

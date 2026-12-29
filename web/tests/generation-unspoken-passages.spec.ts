import { expect, test, type Page } from '@playwright/test';

const REASON =
  'The speech service refused this text: unsupported character "☙".';

const take = (id: string, more: object = {}) => ({
  id,
  artifact_id: `audio-${id}`,
  generation_run_id: 'run-1',
  status: 'completed',
  duration_ms: 1_500,
  is_active: true,
  revision: 1,
  is_current: true,
  ...more
});
const row = (ordinal: number, more: object = {}) => ({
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
  takes: [take(`take-${ordinal}`)],
  ...more
});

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
      name: `Unspoken ${crypto.randomUUID()}`,
      workflow_kind: 'audiobook'
    }
  });
  const id = (await created.json()).id as string;
  const failed = {
    status: 'failed',
    takes: [],
    failure: { message: REASON, kind: 'refused_text', run_id: 'run-1' }
  };
  const server = {
    rows: [row(0), row(1, failed), row(2), row(3, failed)] as ReturnType<
      typeof row
    >[],
    run: {
      id: 'run-1',
      session_id: id,
      sequence_number: 1,
      label: 'Generation 1',
      status: 'partial',
      operation: 'generate',
      plan_revision_id: 'plan-a',
      progress: 1,
      pause_requested: false,
      settings_snapshot: {},
      failed_count: 2,
      failed_segment_ids: ['passage-1', 'passage-3']
    },
    started: [] as Record<string, unknown>[],
    changes: [] as Record<string, unknown>[],
    actions: [] as string[],
    summary: { changed_after_recording: 0 }
  };
  const base = `**/api/v1/sessions/${id}`;
  await page.route(`${base}/generation-runs*`, (route) =>
    route.fulfill({ json: { items: [server.run] } })
  );
  await page.route('**/api/v1/generation-runs/run-1', (route) =>
    route.fulfill({ json: server.run })
  );
  await page.route('**/api/v1/generation-runs/run-1/*', (route) => {
    const name = new URL(route.request().url()).pathname.split('/').at(-1);
    if (route.request().method() !== 'POST') return route.fallback();
    server.actions.push(name ?? '');
    server.run.status = name === 'cancel' ? 'cancel_requested' : 'pausing';
    return route.fulfill({ json: server.run });
  });
  await page.route(`${base}/generation-admissions`, (route) => {
    server.started.push(route.request().postDataJSON());
    return route.fulfill({
      status: 409,
      json: { error: { code: 'busy', message: 'Enough for this test.' } }
    });
  });
  await page.route(`${base}/generation/summary`, async (route) => {
    const answer = await route.fetch();
    await route.fulfill({
      response: answer,
      json: { ...(await answer.json()), ...server.summary }
    });
  });
  await page.route(`${base}/generation-segments?*`, (route) => {
    const status = new URL(route.request().url()).searchParams.get('status');
    const items = server.rows.filter(
      (item) => !status || item.status === status
    );
    return route.fulfill({
      json: {
        items,
        total: items.length,
        next_cursor: null,
        plan_revision_id: 'plan-a'
      }
    });
  });
  await page.route('**/api/v1/generation-segments/*', (route) => {
    if (route.request().method() !== 'PATCH') return route.fallback();
    const id = new URL(route.request().url()).pathname.split('/').at(-1);
    const changes = route.request().postDataJSON();
    server.changes.push({ id, ...changes });
    const item = server.rows.find((entry) => entry.id === id)!;
    Object.assign(item, changes, { revision: item.revision + 1 });
    return route.fulfill({ json: item });
  });
  return { id, server };
}

test('passages that could not be spoken say why and can be tried again or left out', async ({
  page
}) => {
  const { id, server } = await project(page);
  await page.goto(`/sessions/${id}/generation`);
  const notice = page.getByTestId('generation-unspoken');
  await expect(notice).toContainText('2 passages could not be spoken.');
  const second = page.locator('tr[data-segment-id="passage-1"]');
  await expect(second).toContainText('Not spoken');
  await expect(second).toContainText(REASON);

  await notice.getByRole('button', { name: 'Show them' }).click();
  await expect(page.locator('tr[data-segment-id]')).toHaveCount(2);
  await page.screenshot({
    path: test.info().outputPath('unspoken.png'),
    fullPage: true
  });
  await notice.getByRole('button', { name: 'Show every passage' }).click();
  await expect(page.locator('tr[data-segment-id]')).toHaveCount(4);

  await second.getByRole('button', { name: 'Try segment 2 again' }).click();
  await expect.poll(() => server.started.length).toBe(1);
  expect(server.started[0]).toMatchObject({
    operation: 'regenerate',
    segment_ids: ['passage-1']
  });
  await notice.getByRole('button', { name: 'Try them again' }).click();
  await expect.poll(() => server.started.length).toBe(2);
  expect(server.started[1]).toMatchObject({
    operation: 'regenerate',
    segment_ids: ['passage-1', 'passage-3']
  });

  await page
    .locator('tr[data-segment-id="passage-3"]')
    .getByRole('button', { name: 'Leave segment 4 out' })
    .click();
  await expect
    .poll(() => server.changes)
    .toEqual([expect.objectContaining({ id: 'passage-3', removed: true })]);
});

test('a new recording that failed leaves the one before, and says so', async ({
  page
}) => {
  const { id, server } = await project(page);
  Object.assign(server.run, {
    operation: 'regenerate',
    failed_count: 0,
    failed_segment_ids: [],
    kept_previous_count: 1,
    kept_previous_segment_ids: ['passage-50'],
    kept_previous_ordinals: [50]
  });
  server.rows = Array.from({ length: 60 }, (_, ordinal) => row(ordinal));
  server.rows[50].failure = {
    message: REASON,
    kind: 'refused_text',
    run_id: 'run-1',
    kept_previous: true
  } as never;
  await page.goto(`/sessions/${id}/generation`);
  const notice = page.getByTestId('generation-not-renewed');
  await expect(notice).toContainText(
    'The new recording of one passage failed, so it keeps the one before.'
  );
  await expect(page.getByTestId('generation-unspoken')).toHaveCount(0);
  const passage = page.locator('tr[data-segment-id="passage-50"]');
  await notice.getByRole('button', { name: 'Show it' }).click();
  await expect(passage).toBeInViewport();
  await expect(passage).toContainText('this is still the one before.');
  await expect(passage).toContainText(REASON);
  await expect(passage).not.toContainText('Not spoken');
  await expect(
    passage.getByRole('button', { name: 'Leave segment 51 out' })
  ).toHaveCount(0);
  await page.screenshot({
    path: test.info().outputPath('not-renewed.png'),
    fullPage: true
  });
  await notice.getByRole('button', { name: 'Try it again' }).click();
  await expect.poll(() => server.started.length).toBe(1);
  expect(server.started[0]).toMatchObject({
    operation: 'regenerate',
    segment_ids: ['passage-50']
  });
});

test('a run that is pausing says so and can still be cancelled', async ({
  page
}) => {
  const { id, server } = await project(page);
  Object.assign(server.run, {
    status: 'running',
    progress: 0.4,
    failed_count: 0,
    failed_segment_ids: []
  });
  await page.goto(`/sessions/${id}/generation`);
  await page.getByRole('button', { name: 'Pause', exact: true }).click();
  await expect(page.getByText('Stopping after this passage')).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Pause', exact: true })
  ).toHaveCount(0);
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect.poll(() => server.actions).toEqual(['pause', 'cancel']);
});

test('a recording of an older text is marked, on the export page as well', async ({
  page
}) => {
  const { id, server } = await project(page);
  Object.assign(server.run, {
    status: 'completed',
    failed_count: 0,
    failed_segment_ids: []
  });
  server.rows = [
    row(0),
    row(1, {
      status: 'stale',
      optimized_text: 'Sentence number two.',
      optimization_status: 'reviewed',
      takes: [
        take('new', { is_active: false }),
        take('old', { is_current: false })
      ]
    }),
    row(2)
  ];
  server.summary.changed_after_recording = 1;
  await page.goto(`/sessions/${id}/output`);
  await expect(
    page.getByText('One passage was changed after it was recorded')
  ).toBeVisible();
  await page.getByRole('link', { name: 'Show it' }).click();
  const older = page.getByTestId('generation-older-text');
  await expect(older).toContainText(
    'This passage was changed after it was recorded.'
  );
  const passage = page.locator('tr[data-segment-id="passage-1"]');
  await expect(passage).toContainText('Text changed');
  await expect(passage).toContainText('The recording says an older text.');
  await expect(passage.locator('[data-optimized-speech]')).toHaveText('Edited');
  await expect(
    passage.getByRole('combobox', { name: 'Recording for segment 2' })
  ).toContainText('older text');
  await page.screenshot({
    path: test.info().outputPath('older-text.png'),
    fullPage: true
  });
  await passage
    .getByRole('button', { name: 'Make a new take of segment 2' })
    .click();
  await expect.poll(() => server.started.length).toBe(1);
  expect(server.started[0]).toMatchObject({
    operation: 'regenerate',
    segment_ids: ['passage-1']
  });
  await older.getByRole('button', { name: 'Show every passage' }).click();
  await expect(page.locator('tr[data-segment-id]')).toHaveCount(3);
});

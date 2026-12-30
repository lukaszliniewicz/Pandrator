import { expect, test, type Page, type Route } from '@playwright/test';

const TOTAL = 1500;

/** A long plan that checks revisions as the server does. */
async function longPlan(page: Page) {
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
      name: `Long book ${crypto.randomUUID()}`,
      workflow_kind: 'audiobook'
    }
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const { id } = await created.json();
  const base = `/api/v1/sessions/${id}`;
  const take = (n: number, k: number) => ({
    id: `t${n}-${k}`,
    generation_run_id: null,
    artifact_id: `a${n}-${k}`,
    kind: 'tts',
    status: 'completed',
    is_active: k === 1,
    revision: 1,
    created_at: `2026-01-0${k}T00:00:00Z`
  });
  const state = {
    plan: 'plan-a',
    refuse: false,
    broken: false,
    cursors: [] as number[],
    rows: Array.from({ length: TOTAL }, (_, n) => ({
      id: `s${n}`,
      ordinal: n,
      revision: 1,
      node_kind: 'paragraph',
      text: `Block ${n + 1} text.`,
      optimized_text: null,
      marked: false,
      removed: false,
      status: 'completed',
      source_segment_ids: [],
      takes: [take(n, 1), take(n, 2)]
    }))
  };
  const conflict = {
    status: 409,
    json: {
      error: { code: 'revision_conflict', message: 'It was changed elsewhere.' }
    }
  };
  await page.route(`**${base}/generation-runs*`, (route) =>
    route.fulfill({ json: { items: [] } })
  );
  await page.route(`**${base}/generation-segments?*`, (route) => {
    if (state.broken)
      return route.fulfill({
        status: 503,
        json: { error: { code: 'busy', message: 'The library is busy.' } }
      });
    const query = new URL(route.request().url()).searchParams;
    const around = query.get('around_ordinal');
    const cursor = Number(around ?? query.get('cursor') ?? 0);
    const end = Number(around ?? query.get('end_ordinal') ?? TOTAL);
    const items = state.rows
      .filter((row) => row.ordinal >= cursor && row.ordinal <= end)
      .slice(0, Number(query.get('limit') ?? 100));
    if (!around) state.cursors.push(cursor);
    const next = (items.at(-1)?.ordinal ?? TOTAL) + 1;
    return route.fulfill({
      json: {
        items,
        total: state.rows.length,
        next_cursor: next < state.rows.length ? next : null,
        plan_revision_id: state.plan
      }
    });
  });
  await page.route('**/api/v1/generation-segments/**', (route: Route) => {
    const parts = new URL(route.request().url()).pathname.split('/');
    const row = state.rows.find((item) => item.id === parts[4])!;
    if (state.refuse) return route.fulfill(conflict);
    row.revision += 1;
    row.takes = row.takes.map((item) => ({
      ...item,
      is_active: item.id === parts[6]
    }));
    return route.fulfill({
      json: { id: row.id, active_take_id: parts[6], revision: row.revision }
    });
  });
  const list = page.getByTestId('generation-scroll-root');
  const first = () =>
    list.evaluate((root) => {
      const edge = root.getBoundingClientRect().top;
      const row = [
        ...root.querySelectorAll<HTMLElement>('tr[data-segment-id]')
      ].find((node) => node.getBoundingClientRect().bottom > edge + 60);
      return Number((row?.dataset.segmentId ?? 's-1').slice(1));
    });
  const goTo = async (number: number) => {
    await page.getByLabel('Go to segment').fill(String(number));
    await page.getByLabel('Go to segment').press('Enter');
    await expect(
      list.locator(`tr[data-segment-id="s${number - 1}"]`)
    ).toBeInViewport();
  };
  return { id, state, list, first, goTo };
}

test('the list of a long book stays where the person is', async ({ page }) => {
  const { id, state, list, first, goTo } = await longPlan(page);
  await page.goto(`/sessions/${id}/generation`);
  await expect(list.locator('tr[data-segment-id="s2"]')).toBeVisible();

  await goTo(819);
  expect(page.url()).toContain('segment=819');
  // It read what is around the place, not everything before it.
  expect(state.cursors.length).toBeLessThan(6);
  const recording = page.getByLabel('Recording for segment 819');
  const before = await first();

  state.cursors.length = 0;
  await recording.selectOption('t818-2');
  await expect(recording).toHaveValue('t818-2');
  await page.waitForTimeout(700);
  expect(Math.abs((await first()) - before)).toBeLessThanOrEqual(1);

  await page.keyboard.press('Control+k');
  await expect(page.locator('#generation-search-panel')).toBeVisible();
  await page.waitForTimeout(700);
  await page.keyboard.press('Escape');
  await expect(page.locator('#generation-search-panel')).toHaveCount(0);
  await page.waitForTimeout(400);
  expect(Math.abs((await first()) - before)).toBeLessThanOrEqual(2);
  expect(Math.min(...state.cursors, 818)).toBeGreaterThan(700);

  // The address leads back to the segment.
  await page.reload();
  await expect(list.locator('tr[data-segment-id="s818"]')).toBeInViewport();
});

test('another version of the plan is shown at the same place', async ({
  page
}) => {
  const { id, state, list, first, goTo } = await longPlan(page);
  await page.goto(`/sessions/${id}/generation`);
  await expect(list.locator('tr[data-segment-id="s2"]')).toBeVisible();
  await goTo(819);
  const before = await first();
  // Somebody else splits a block far above: the plan is another one.
  state.plan = 'plan-b';
  const recording = page.getByLabel('Recording for segment 819');
  await recording.selectOption('t818-2');
  await expect(recording).toHaveValue('t818-2');
  await page.waitForTimeout(700);
  expect(Math.abs((await first()) - before)).toBeLessThanOrEqual(1);
});

test('a refused recording is shown as refused', async ({ page }) => {
  const { id, state, list } = await longPlan(page);
  await page.goto(`/sessions/${id}/generation`);
  await expect(list.locator('tr[data-segment-id="s2"]')).toBeVisible();
  state.refuse = true;
  const recording = page.getByLabel('Recording for segment 3', {
    exact: true
  });
  await recording.selectOption('t2-2');
  const reason = page
    .getByRole('alert')
    .filter({ hasText: 'The recording of segment 3 was not changed.' });
  await expect(reason).toBeVisible();
  await expect(recording).toHaveValue('t2-1');
  await reason.getByRole('button', { name: 'Dismiss' }).click();
  await expect(reason).toHaveCount(0);
});

test('a list that could not be read can be read again', async ({ page }) => {
  const { id, state, list } = await longPlan(page);
  state.broken = true;
  await page.goto(`/sessions/${id}/generation`);
  const reason = page
    .getByRole('alert')
    .filter({ hasText: 'The library is busy.' });
  await expect(reason).toBeVisible();
  state.broken = false;
  await reason.getByRole('button', { name: 'Try again' }).click();
  await expect(list.locator('tr[data-segment-id="s2"]')).toBeVisible();
  await expect(reason).toHaveCount(0);
});

test('the newest runs and the passages are read at once, and older runs on request', async ({
  page
}) => {
  const { id, state, list } = await longPlan(page);
  const runs = Array.from({ length: 40 }, (_, index) => ({
    id: `run-${40 - index}`,
    session_id: id,
    plan_revision_id: 'plan-a',
    sequence_number: 40 - index,
    operation: 'generate',
    label: `Run ${40 - index}`,
    status: 'completed',
    progress: 1
  }));
  const asked: string[] = [];
  let answer = () => {};
  const held = new Promise<void>((resolve) => (answer = resolve));
  await page.route(
    `**/api/v1/sessions/${id}/generation-runs*`,
    async (route) => {
      const query = new URL(route.request().url()).searchParams;
      asked.push(`${query.get('view')} ${query.get('limit')}`);
      await held;
      const limit = Number(query.get('limit') ?? runs.length);
      return route.fulfill({ json: { items: runs.slice(0, limit) } });
    }
  );
  await page.route('**/api/v1/generation-runs/run-3', (route) => {
    asked.push('run-3');
    return route.fulfill({
      json: { ...runs[37], settings_snapshot: { tts: {} } }
    });
  });
  await page.goto(`/sessions/${id}/generation`);
  await expect.poll(() => state.cursors.length).toBeGreaterThan(0);
  expect(asked[0]).toBe('compact 25');
  answer();
  await expect(list.locator('tr[data-segment-id="s2"]')).toBeVisible();

  const picker = page.getByLabel('Audio view');
  await expect(picker.locator('option')).toHaveCount(26);
  await page.getByRole('button', { name: 'Older runs' }).click();
  await expect(picker.locator('option')).toHaveCount(41);
  await expect(page.getByRole('button', { name: 'Older runs' })).toBeHidden();
  expect(asked.at(-1)).toBe('compact null');

  // What a run was made with is read when it is chosen.
  await picker.selectOption('run-3');
  await expect(picker).toHaveValue('run-3');
  await expect.poll(() => asked).toContain('run-3');
});

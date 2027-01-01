import { expect, test, type Page } from '@playwright/test';

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  const { csrf_token } = await (
    await page.request.get('/api/v1/auth/status')
  ).json();
  return { 'X-CSRF-Token': csrf_token as string };
}

test('a long pronunciation list is read in parts and keeps its place', async ({
  page
}) => {
  const headers = await signIn(page);
  // The tests share one library: a marker keeps these entries to themselves.
  const mark = `q${Date.now().toString(36).replace(/\d/g, 'x')}`;
  for (let index = 0; index < 105; index++) {
    const created = await page.request.post('/api/v1/pronunciations', {
      headers,
      data: {
        source_form: `${mark} ${String(index).padStart(3, '0')}`,
        phonetic: 'ee-mah',
        status: 'proposed'
      }
    });
    expect(created.ok(), await created.text()).toBeTruthy();
  }
  await page.goto('/pronunciations');
  await page.getByRole('textbox', { name: 'Search pronunciations' }).fill(mark);
  await page.getByRole('button', { name: 'Filter' }).click();
  const rows = page.locator('article.entry-row');
  const waiting = page.locator('.metric-card', { hasText: 'Needs review' });
  await expect(rows).toHaveCount(100);
  await expect(waiting.locator('strong')).toHaveText('105');

  const middle = rows.nth(60);
  const name = await middle.locator('strong').innerText();
  await middle.scrollIntoViewIfNeeded();
  const before = await middle.boundingBox();
  await middle.getByRole('button', { name: 'Approve' }).click();
  await expect(middle.getByRole('button', { name: 'Disable' })).toBeVisible();
  await expect(middle.locator('strong')).toHaveText(name);
  expect((await middle.boundingBox())?.y).toBeCloseTo(before!.y, 0);
  await expect(waiting.locator('strong')).toHaveText('104');

  await page.getByRole('button', { name: 'Show more' }).click();
  await expect(page.getByRole('button', { name: 'Show more' })).toHaveCount(0);
  const names = await rows.locator('strong').allInnerTexts();
  expect(names).toHaveLength(105);
  expect(new Set(names).size).toBe(105);

  page.on('dialog', (dialog) => void dialog.accept());
  await rows
    .nth(10)
    .getByRole('button', { name: /^Delete / })
    .click();
  await expect(rows).toHaveCount(104);
});

test('the panel of references closes with the list it came from', async ({
  page
}) => {
  await signIn(page);
  const source = (id: string) => ({
    id,
    artifact_id: '',
    display_name: `Source ${id}`,
    kind: 'txt',
    mime_type: 'text/plain',
    size_bytes: 10,
    state: 'ready',
    revision: 1,
    reference_count: 1,
    updated_at: '2026-01-01T00:00:00Z',
    purge_after: null
  });
  await page.route('**/api/v1/sources?*', (route) =>
    route.fulfill({ json: { items: [source('a'), source('b')] } })
  );
  await page.route('**/api/v1/sources/*/references*', (route) =>
    route.request().url().includes('/a/')
      ? route.fulfill({
          status: 500,
          json: { error: { code: 'x', message: 'First one failed.' } }
        })
      : route.fulfill({ json: { items: [], next_offset: null } })
  );
  await page.goto('/sources');
  await page
    .getByRole('button', { name: 'Show projects using Source a' })
    .click();
  await expect(page.getByRole('alert')).toContainText('First one failed.');
  await page
    .getByRole('button', { name: 'Show projects using Source b' })
    .click();
  await expect(page.getByText('No project attachments.')).toBeVisible();
  await page
    .getByRole('button', { name: 'Show projects using Source a' })
    .click();
  await expect(page.getByRole('alert')).toContainText('First one failed.');
  await page
    .getByRole('button', { name: 'Show projects using Source b' })
    .click();
  await expect(page.getByRole('alert')).toHaveCount(0);
  // Reading the list again forgets what the panel showed, so it closes.
  await page.getByRole('switch', { name: 'Trash' }).click();
  await expect(page.getByText('Used in projects')).toHaveCount(0);
});

/** The pronunciations of a server that keeps the list, two to a page. */
async function smallList(page: Page) {
  await signIn(page);
  const entry = (name: string, language = 'en') => ({
    id: name,
    scope: 'global',
    session_id: null,
    session_name: null,
    source_form: name,
    language,
    phonetic: 'ee',
    backend: '*',
    status: 'proposed',
    source: 'manual',
    notes: null,
    metadata: {},
    revision: 1,
    updated_at: '2026-01-01T00:00:00Z'
  });
  const kept = [entry('Anna'), entry('Berta'), entry('Clara')];
  const server = { later: Promise.resolve() };
  await page.route('**/api/v1/pronunciations**', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const id = url.pathname.split('/').at(-1)!;
    const at = kept.findIndex((item) => item.id === id);
    if (request.method() === 'DELETE') {
      kept.splice(at, 1);
      return route.fulfill({ status: 204 });
    }
    if (request.method() !== 'GET') {
      Object.assign(kept[at], request.postDataJSON(), {
        revision: kept[at].revision + 1
      });
      return route.fulfill({ json: kept[at] });
    }
    const language = url.searchParams.get('language');
    const matching = kept.filter(
      (item) => !language || item.language === language
    );
    const after = url.searchParams.get('cursor');
    const rest = after
      ? matching.filter((item) => item.id > after)
      : matching.slice();
    const counts = {
      proposed: matching.filter((item) => item.status === 'proposed').length,
      reviewed: matching.filter((item) => item.status === 'reviewed').length,
      disabled: 0,
      global: matching.length
    };
    const items = structuredClone(rest.slice(0, 2));
    if (after) await server.later;
    return route.fulfill({
      json: {
        items,
        counts,
        next_cursor: rest.length > 2 ? items.at(-1)!.id : null,
        can_edit: true
      }
    });
  });
  await page.goto('/pronunciations');
  const rows = page.locator('article.entry-row');
  await expect(rows).toHaveCount(2);
  const waiting = page.locator('.metric-card', { hasText: 'Needs review' });
  return { server, rows, waiting: waiting.locator('strong') };
}

test('a page on its way does not put back the counts of before an approval', async ({
  page
}) => {
  const f = await smallList(page);
  let release = () => {};
  f.server.later = new Promise<void>((resolve) => (release = resolve));
  await page.getByRole('button', { name: 'Show more' }).click();
  await f.rows.first().getByRole('button', { name: 'Approve' }).click();
  await expect(f.waiting).toHaveText('2');
  release();
  await expect(f.rows).toHaveCount(3);
  await expect(f.waiting).toHaveText('2');
});

test('an entry edited out of the filter leaves the list and its counts', async ({
  page
}) => {
  const f = await smallList(page);
  await page.getByRole('textbox', { name: 'Language filter' }).fill('en');
  await page.getByRole('button', { name: 'Filter' }).click();
  await expect(f.waiting).toHaveText('3');
  await page.getByRole('button', { name: 'Edit Anna' }).click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('Language', { exact: false }).first().fill('fr');
  await dialog.getByRole('button', { name: /^Save/ }).click();
  await expect(dialog).toHaveCount(0);
  await expect(f.rows.getByText('Anna', { exact: true })).toHaveCount(0);
  await expect(f.waiting).toHaveText('2');
});

test('further entries can be shown after the shown ones are deleted', async ({
  page
}) => {
  const f = await smallList(page);
  page.on('dialog', (dialog) => void dialog.accept());
  for (const name of ['Anna', 'Berta'])
    await page.getByRole('button', { name: `Delete ${name}` }).click();
  await expect(f.rows).toHaveCount(0);
  await expect(page.getByText('No matching pronunciations')).toHaveCount(0);
  await page.getByRole('button', { name: 'Show more' }).click();
  await expect(f.rows).toHaveCount(1);
});

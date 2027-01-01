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

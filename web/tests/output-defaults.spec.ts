import { expect, test, type Page } from '@playwright/test';

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const closeTour = page.getByRole('button', { name: 'Close tour' });
  if (await closeTour.isVisible()) await closeTour.click();
  return (await (await page.request.get('/api/v1/auth/status')).json())
    .csrf_token as string;
}

async function makeAudiobook(page: Page, usual: string, format?: string) {
  await page.goto('/');
  await page.getByRole('button', { name: /^Generate an audiobook/ }).click();
  const wizard = page.getByRole('dialog');
  await wizard.getByRole('button', { name: 'Add later' }).click();
  await wizard.getByRole('button', { name: 'Continue' }).click();
  const choice = wizard.getByLabel('Audiobook format');
  await expect(choice).toHaveValue(usual);
  if (format) await choice.selectOption(format);
  await wizard.getByRole('button', { name: 'Review' }).click();
  await wizard.getByLabel(/name/i).fill(`Book ${crypto.randomUUID()}`);
  await wizard.getByRole('button', { name: 'Create project' }).click();
  await page.waitForURL(/\/sessions\/[0-9a-f-]{36}/);
  const id = /sessions\/([0-9a-f-]{36})/.exec(page.url())![1];
  const stored = await (
    await page.request.get(`/api/v1/sessions/${id}/settings/output`)
  ).json();
  return { id, stored };
}

test('the defaults keep a format and never the title of a book', async ({
  page
}) => {
  const csrf = await signIn(page);
  const before = await (
    await page.request.get('/api/v1/defaults/output')
  ).json();
  try {
    const first = await makeAudiobook(page, 'm4b');
    expect(first.stored.effective.format).toBe('m4b');
    // Nothing was chosen, so the project follows the defaults.
    expect(first.stored.override.format).toBeUndefined();

    await page.goto(`/sessions/${first.id}/output`);
    await page.getByText('Format and export settings').click();
    await page.getByLabel('Title', { exact: true }).fill('The first book');
    await page.getByLabel('Author / artist').fill('A. Reader');
    await page
      .getByRole('combobox', { name: 'Format', exact: true })
      .selectOption('mp3');
    await page.getByRole('button', { name: 'Save as defaults' }).click();
    await expect(
      page.getByText('The title, album and cover stay with this book.')
    ).toBeVisible();
    await expect(page.getByLabel('Title', { exact: true })).toHaveValue(
      'The first book'
    );

    const second = await makeAudiobook(page, 'mp3');
    expect(second.stored.effective).toMatchObject({
      format: 'mp3',
      title: '',
      artist: 'A. Reader'
    });
    const third = await makeAudiobook(page, 'mp3', 'flac');
    expect(third.stored.override.format).toBe('flac');

    await page.goto('/settings');
    await page.locator('summary', { hasText: /^\s*Output/ }).click();
    await expect(page.getByLabel(/^Artist/)).toHaveValue('A. Reader');
    await expect(page.getByLabel('Title', { exact: true })).toHaveCount(0);
    await page
      .getByRole('combobox', { name: 'Format', exact: true })
      .selectOption({ label: 'M4B for audiobooks, WAV for the rest' });
    await page.getByRole('button', { name: 'Save workspace defaults' }).click();
    await expect(page.getByText('Saved.', { exact: true })).toBeVisible();
    await makeAudiobook(page, 'm4b');
  } finally {
    const now = await (
      await page.request.get('/api/v1/defaults/output')
    ).json();
    await page.request.put('/api/v1/settings/defaults.output', {
      headers: { 'X-CSRF-Token': csrf, 'If-Match': `"${now.revision}"` },
      data: { value: before.value }
    });
  }
});

test('the export form says which details the book itself gives', async ({
  page
}) => {
  await signIn(page);
  const { id } = await makeAudiobook(page, 'm4b');
  const book = {
    title: 'Letters from the Ferry',
    artist: 'Marta Lis, Jan Lis',
    cover_artifact_id: 'book-cover'
  };
  const saved: Record<string, unknown>[] = [];
  await page.route(
    `**/api/v1/sessions/${id}/settings/output`,
    async (route) => {
      if (route.request().method() === 'PATCH')
        saved.push(route.request().postDataJSON().value);
      const answer = await route.fetch();
      const json = await answer.json();
      const own = json.override ?? {};
      for (const [key, value] of Object.entries(book))
        if (!(key in own)) {
          json.effective[key] = value;
          json.origins = { ...json.origins, [key]: 'from the EPUB' };
        }
      await route.fulfill({ response: answer, json });
    }
  );
  await page.route('**/api/v1/artifacts?*role=epub_cover*', (route) =>
    route.fulfill({
      json: {
        items: [
          {
            id: 'book-cover',
            role: 'epub_cover',
            kind: 'image',
            state: 'current',
            metadata_json: {}
          }
        ]
      }
    })
  );
  await page.goto(`/sessions/${id}/output`);
  await page.getByText('Format and export settings').click();
  const title = page.getByLabel(/^Title/);
  await expect(title).toHaveValue(book.title);
  await expect(page.getByLabel('Author / artist')).toHaveValue(book.artist);
  await expect(page.getByText('From the EPUB', { exact: true })).toHaveCount(2);
  await expect(page.getByText('Cover from the EPUB').first()).toBeVisible();
  await page.screenshot({
    path: test.info().outputPath('book-details.png'),
    fullPage: true
  });

  // An emptied field is a choice too, and stays empty.
  await title.fill('');
  await expect(page.getByText('From the EPUB', { exact: true })).toHaveCount(1);
  await page.getByRole('button', { name: 'Remove cover' }).click();
  await expect(page.getByText('No cover selected')).toBeVisible();
  await page.getByRole('button', { name: 'Save settings' }).click();
  await expect.poll(() => saved.length).toBe(1);
  expect(saved[0]).toMatchObject({ title: '', cover_artifact_id: '' });
  expect(saved[0]).not.toHaveProperty('artist');
  await page.reload();
  await page.getByText('Format and export settings').click();
  await expect(page.getByLabel(/^Title/)).toHaveValue('');
  await expect(page.getByLabel('Author / artist')).toHaveValue(book.artist);
});

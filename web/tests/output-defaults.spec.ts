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

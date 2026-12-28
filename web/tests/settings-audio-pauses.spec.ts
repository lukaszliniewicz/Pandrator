import { expect, test, type Page, type Response } from '@playwright/test';

const PAUSES = [
  ['Pause before a chapter heading (ms)', '3000'],
  ['Pause after a chapter title (ms)', '1750']
] as const;

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const closeTour = page.getByRole('button', { name: 'Close tour' });
  if (await closeTour.isVisible()) await closeTour.click();
}

async function openAudio(page: Page) {
  await page.goto('/settings');
  await page
    .locator('summary')
    .filter({ hasText: /^Audio$/ })
    .click();
  return page
    .locator('details')
    .filter({ has: page.locator('summary').filter({ hasText: /^Audio$/ }) })
    .last();
}

const isSave = (response: Response) =>
  response.url().includes('/api/v1/settings/defaults.audio') &&
  response.request().method() !== 'GET';

test('the chapter pauses show their defaults, and an edit is saved and survives a reload', async ({
  page
}) => {
  await signIn(page);
  let panel = await openAudio(page);
  for (const [label, value] of PAUSES)
    await expect(panel.getByLabel(label, { exact: true })).toHaveValue(value);

  try {
    await panel.getByLabel(PAUSES[0][0], { exact: true }).fill('3500');
    const save = page.waitForResponse(isSave);
    await panel
      .getByRole('button', { name: 'Save workspace defaults' })
      .click();
    expect((await save).ok()).toBeTruthy();

    await page.reload();
    panel = await openAudio(page);
    await expect(panel.getByLabel(PAUSES[0][0], { exact: true })).toHaveValue(
      '3500'
    );
    // The other keeps its default.
    for (const [label, value] of PAUSES.slice(1))
      await expect(panel.getByLabel(label, { exact: true })).toHaveValue(value);
  } finally {
    // Return the override to its starting state, empty, for the specs after this one.
    const reopened = await openAudio(page);
    await expect(
      reopened.getByLabel(PAUSES[0][0], { exact: true })
    ).toBeVisible();
    const restore = reopened.getByRole('button', {
      name: 'Restore built-in defaults'
    });
    if (await restore.isEnabled()) {
      const restored = page.waitForResponse(isSave);
      await restore.click();
      await page.getByRole('button', { name: 'Restore defaults' }).click();
      expect((await restored).ok()).toBeTruthy();
    }
  }
});

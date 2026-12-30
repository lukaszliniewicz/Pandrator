import { Buffer } from 'node:buffer';
import { expect, test, type Page } from '@playwright/test';

// Larger than one request, so it goes in five parts of 8 MiB.
const recording = (name: string) => ({
  name,
  mimeType: 'text/plain',
  buffer: Buffer.alloc(33 * 1024 * 1024, 'Once upon a time. ')
});

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.locator('.app-shell')).toBeVisible();
}

/** Lets two parts through and holds the third until the upload is stopped. */
async function holdTheThirdPart(page: Page) {
  const seen = { held: 0, removed: 0 };
  await page.route(/\/api\/v1\/uploads\/[^/]+\/chunks\/2$/, () => {
    seen.held += 1;
  });
  page.on('response', (response) => {
    if (
      response.request().method() === 'DELETE' &&
      /\/api\/v1\/uploads\/[^/]+$/.test(response.url()) &&
      response.ok()
    )
      seen.removed += 1;
  });
  return seen;
}

test('an upload to the source library can be stopped, and nothing of it stays', async ({
  page
}) => {
  await signIn(page);
  const seen = await holdTheThirdPart(page);
  await page.goto('/sources');
  await page
    .getByLabel(/^Add source/)
    .setInputFiles(recording('stopped-in-library.txt'));
  await expect(page.getByText('Uploading 40%')).toBeVisible();
  await expect.poll(() => seen.held).toBe(1);
  await page.getByRole('button', { name: 'Stop upload' }).click();
  await expect(page.getByLabel(/^Add source/)).toBeEnabled();
  await expect.poll(() => seen.removed).toBe(1);
  await expect(page.getByText('stopped-in-library')).toHaveCount(0);
});

test('stopping an upload leaves the dialog open with the file, and it can be sent again', async ({
  page
}) => {
  await signIn(page);
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const created = await page.request.post('/api/v1/sessions', {
    headers: {
      'X-CSRF-Token': auth.csrf_token,
      'Idempotency-Key': crypto.randomUUID()
    },
    data: { name: 'Upload', workflow_kind: 'audiobook', source_language: 'en' }
  });
  const { id } = await created.json();
  const seen = await holdTheThirdPart(page);
  await page.goto(`/sessions/${id}`);
  await page
    .getByRole('button', { name: /^Add (a )?source/ })
    .first()
    .click();
  const dialog = page.getByRole('dialog', { name: 'Add a source' });
  await dialog
    .locator('input[type=file]')
    .setInputFiles(recording('stopped-in-project.txt'));
  await dialog.getByRole('button', { name: 'Add and select' }).click();
  await expect.poll(() => seen.held).toBe(1);
  await page.keyboard.press('Escape');
  await expect(dialog).toContainText('Stop the upload if you do not want it.');
  await dialog.getByRole('button', { name: 'Stop upload' }).click();
  await expect(dialog.getByRole('button', { name: 'Cancel' })).toBeEnabled();
  await expect.poll(() => seen.removed).toBe(1);
  await expect(dialog.getByRole('alert')).toHaveCount(0);

  await page.unroute(/\/api\/v1\/uploads\/[^/]+\/chunks\/2$/);
  await dialog.getByRole('button', { name: 'Add and select' }).click();
  await expect(dialog).toBeHidden({ timeout: 30_000 });
  await expect(page.getByText('stopped-in-project.txt').first()).toBeVisible();
});

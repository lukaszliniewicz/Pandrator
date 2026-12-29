import { expect, test } from '@playwright/test';

// A run uses what is saved, whatever a settings window showed before.
test('settings that were looked at and cancelled do not come along with a run', async ({
  page
}) => {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  const { csrf_token } = await (
    await page.request.get('/api/v1/auth/status')
  ).json();
  const headers = { 'X-CSRF-Token': csrf_token };
  const { id } = await (
    await page.request.post('/api/v1/sessions', {
      headers,
      data: {
        name: `Saved settings ${crypto.randomUUID()}`,
        interface_mode: 'advanced',
        workflow_kind: 'subtitles',
        included_stages: ['correct', 'translate']
      }
    })
  ).json();
  const upload = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: id,
      purpose: 'source',
      file: {
        name: 'harbour.srt',
        mimeType: 'application/x-subrip',
        buffer: Buffer.from('1\n00:00:00,000 --> 00:00:01,500\nGood morning.\n')
      }
    }
  });
  expect(upload.ok(), await upload.text()).toBeTruthy();
  const runs: unknown[] = [];
  await page.route('**/stages/correct/run', (route) => {
    runs.push(route.request().postDataJSON());
    return route.fulfill({ status: 202, json: { id: 'job-1' } });
  });

  await page.goto(`/sessions/${id}`);
  const card = page
    .getByRole('heading', { name: 'Correct', exact: true })
    .locator('xpath=ancestor::article');
  await card.getByRole('button', { name: 'Settings' }).click();
  const dialog = page.getByRole('dialog');
  await dialog
    .getByLabel('Additional correction guidance')
    .fill('Typed, but not saved.');
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(dialog).toHaveCount(0);

  await card.getByRole('button', { name: 'Run now', exact: true }).click();
  await expect.poll(() => runs).toEqual([{}]);
});

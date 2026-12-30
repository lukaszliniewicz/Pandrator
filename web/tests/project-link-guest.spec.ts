import { expect, test } from '@playwright/test';

test('a guest sees the service and model of the project and cannot change them', async ({
  page,
  browser
}) => {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(
    page.getByRole('button', { name: 'Sign out', exact: true })
  ).toBeVisible();
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const headers = { 'X-CSRF-Token': auth.csrf_token };
  const sharing = '/api/v1/admin/public-sharing';
  const before = await (await page.request.get(sharing)).json();
  const setSharing = async (enabled: boolean) => {
    const { revision } = await (await page.request.get(sharing)).json();
    const answer = await page.request.put(sharing, {
      headers,
      data: {
        enabled,
        public_origin: enabled
          ? await page.evaluate(() => location.origin)
          : null,
        expected_revision: revision
      }
    });
    expect(answer.ok(), await answer.text()).toBeTruthy();
  };
  if (!before.enabled) await setSharing(true);
  const guest = await browser.newContext();
  try {
    const created = await page.request.post('/api/v1/sessions', {
      headers,
      data: {
        interface_mode: 'advanced',
        name: `With a guest ${crypto.randomUUID()}`,
        workflow_kind: 'audiobook'
      }
    });
    expect(created.ok(), await created.text()).toBeTruthy();
    const session = await created.json();
    const made = await page.request.post(
      `/api/v1/projects/${session.project_id}/links`,
      {
        headers,
        data: {
          label: 'A guest',
          mode: 'manage_project',
          expires_in_days: 7,
          request_key: crypto.randomUUID()
        }
      }
    );
    expect(made.ok(), await made.text()).toBeTruthy();

    const theirs = await guest.newPage();
    await theirs.goto((await made.json()).url);
    await theirs.getByRole('button', { name: 'Open shared work' }).click();
    await theirs.waitForURL(new RegExp(`/sessions/${session.id}`));
    await theirs
      .getByRole('heading', { name: 'Generate audio', exact: true })
      .locator('xpath=ancestor::article')
      .getByRole('button', { name: 'Settings' })
      .click();
    const dialog = theirs.getByRole('dialog');
    await expect(
      dialog.getByText('Chosen by the owner of this project.').first()
    ).toBeVisible();
    // Both are named, also where the service is not ready on this computer.
    const service = dialog.getByRole('combobox', { name: 'TTS service' });
    await expect(service).toBeDisabled();
    await expect(service.locator('option:checked')).toHaveText(/\w/);
    const model = dialog.getByRole('combobox', { name: 'TTS model' });
    await expect(model).toBeDisabled();
    await expect(model.locator('option:checked')).toHaveText(/\w/);
    await expect(
      dialog.getByRole('link', { name: 'Manage services' })
    ).toHaveCount(0);
  } finally {
    await guest.close();
    if (!before.enabled) await setSharing(false);
  }
});

import { expect, test, type Page } from '@playwright/test';

async function signIn(page: Page, path = '/') {
  await page.goto(path);
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const closeTour = page.getByRole('button', { name: 'Close tour' });
  if (await closeTour.isVisible()) await closeTour.click();
}

async function write(page: Page, path: string, data: object) {
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const response = await page.request.post(path, {
    headers: { 'X-CSRF-Token': auth.csrf_token },
    data
  });
  expect(response.ok()).toBe(true);
  return response.json();
}

const bar = (page: Page) =>
  page
    .getByRole('alert')
    .filter({ has: page.getByRole('button', { name: 'Close this message' }) });

test('an error that nothing catches is shown, a cancelled request is not', async ({
  page
}) => {
  await signIn(page, '/activity');
  await page.evaluate(() => {
    void Promise.reject(new DOMException('Stopped.', 'AbortError'));
    void Promise.reject(undefined);
  });
  await page.waitForTimeout(300);
  await expect(bar(page)).toHaveCount(0);
  await page.evaluate(() => {
    void Promise.reject(new Error('The disk is full.'));
  });
  await expect(bar(page)).toContainText(
    'Something could not be done: The disk is full.'
  );
  await bar(page).getByRole('button').click();
  await expect(bar(page)).toHaveCount(0);
});

test('a browser that blocks storage still opens every page', async ({
  page
}) => {
  await page.addInitScript(() => {
    for (const area of ['localStorage', 'sessionStorage'])
      Object.defineProperty(window, area, {
        get() {
          throw new DOMException('Access is denied.', 'SecurityError');
        }
      });
  });
  await signIn(page);
  const { id } = await write(page, '/api/v1/sessions', {
    name: 'Without storage',
    workflow_kind: 'audiobook'
  });
  for (const [path, title] of [
    ['/', 'Create a project'],
    ['/transcribe', 'Quick Transcribe'],
    ['/settings', 'Application settings'],
    [`/sessions/${id}`, 'Without storage']
  ]) {
    await page.goto(path);
    await expect(
      page.getByRole('heading', { name: title }).first()
    ).toBeVisible();
    await page.getByRole('button', { name: 'Collapse sidebar' }).click();
    await page.waitForTimeout(300);
    await expect(bar(page)).toHaveCount(0);
  }
});

test('a page opened before an update asks to be loaded again', async ({
  page
}) => {
  await signIn(page);
  const { id } = await write(page, '/api/v1/sessions', {
    name: 'Opened before the update',
    workflow_kind: 'audiobook'
  });
  await page.goto(`/sessions/${id}`);
  await page.getByRole('button', { name: /^advanced$/i }).click();
  const settings = page
    .getByRole('button', { name: 'Settings', exact: true })
    .first();
  const all = page.getByRole('button', { name: /^All .* settings$/ });
  await settings.click();
  await expect(all).toBeVisible();

  let missing = true;
  await page.route('**/_app/immutable/**', (route) =>
    missing
      ? route.fulfill({ status: 404, contentType: 'text/plain', body: 'No' })
      : route.fallback()
  );
  await all.click();
  await expect(bar(page)).toContainText('could not be loaded. Try again.');
  await expect(page.getByText('Pandrator was updated.')).toHaveCount(0);

  await page.route('**/_app/version.json', (route) =>
    route.fulfill({ json: { version: '99.0.0-another' } })
  );
  await bar(page).getByRole('button').click();
  await all.click();
  await expect(page.getByText('Pandrator was updated.')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Reload' })).toBeVisible();
  await expect(bar(page)).toHaveCount(0);

  missing = false;
  await page.reload();
  await expect(settings).toBeVisible();
  await expect(page.getByText('Pandrator was updated.')).toHaveCount(0);
});

test('a refused deletion of a voice says so in its dialog', async ({
  page
}) => {
  await signIn(page);
  const voice = await write(page, '/api/v1/voices', {
    name: `Kept ${crypto.randomUUID()}`,
    language: 'en'
  });
  let answer = () => {};
  const answered = new Promise<void>((resolve) => (answer = resolve));
  await page.route(`**/api/v1/voices/${voice.id}*`, async (route) => {
    if (route.request().method() !== 'DELETE') return route.fallback();
    await answered;
    await route.fulfill({
      status: 409,
      json: { error: { code: 'busy', message: 'A narration uses it.' } }
    });
  });
  await page.goto('/voices');
  await page.getByLabel('Search voices', { exact: true }).fill(voice.name);
  await page.getByRole('button', { name: voice.name, exact: true }).click();
  await page
    .getByRole('button', { name: 'Manage samples and provider links' })
    .click();
  await page.getByRole('button', { name: 'Delete voice', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: /^Delete/ });
  await dialog.getByRole('button', { name: 'Delete local voice' }).click();
  await expect(dialog.getByRole('button', { name: 'Deleting…' })).toBeVisible();
  await page.keyboard.press('Escape');
  answer();
  await expect(dialog.getByRole('alert')).toHaveText(
    'The voice was not deleted. A narration uses it.'
  );
});

test('a profile that cannot be saved says so where it was asked', async ({
  page
}) => {
  await signIn(page);
  const voice = await write(page, '/api/v1/voices', {
    name: `Edited ${crypto.randomUUID()}`,
    language: 'en'
  });
  await page.goto('/voices');
  await page.getByLabel('Search voices', { exact: true }).fill(voice.name);
  await page.getByRole('button', { name: voice.name, exact: true }).click();
  await page.getByRole('button', { name: 'Edit profile', exact: true }).click();
  await page.getByLabel('Description', { exact: true }).fill('Warm.');
  await page.route('**/api/v1/**', (route) =>
    ['PUT', 'PATCH'].includes(route.request().method())
      ? route.fulfill({
          status: 409,
          json: { error: { code: 'conflict', message: 'It was changed.' } }
        })
      : route.fallback()
  );
  await page
    .getByRole('button', { name: 'Back to voices', exact: true })
    .click();
  const dialog = page.getByRole('dialog', {
    name: 'Keep your profile changes?'
  });
  await expect(dialog.getByRole('alert')).toHaveCount(0);
  await dialog.getByRole('button', { name: 'Save and continue' }).click();
  await expect(dialog.getByRole('alert')).toHaveText('It was changed.');
});

test('preferences that could not be read are not saved over', async ({
  page
}) => {
  await signIn(page);
  let status = 500;
  await page.route('**/api/v1/settings/web.preferences', (route) =>
    route.request().method() !== 'GET'
      ? route.fulfill({
          json: { revision: 4, value: route.request().postDataJSON().value }
        })
      : route.fulfill(
          status === 200
            ? { json: { revision: 3, value: { retention_days: 90 } } }
            : { status, json: { error: { message: 'The disk is slow.' } } }
        )
  );
  await page.goto('/settings');
  const save = page.getByRole('button', { name: 'Save installation settings' });
  await expect(page.getByText('The disk is slow.')).toBeVisible();
  await expect(save).toBeDisabled();
  status = 200;
  await page.getByRole('button', { name: 'Read them again' }).click();
  const days = page.getByRole('spinbutton', { name: /temporary history/ });
  await expect(days).toHaveValue('90');
  await expect(save).toBeEnabled();
  for (const value of ['0', '-5', '4000', '']) {
    await days.fill(value);
    await expect(save).toBeDisabled();
  }
  await days.fill('60');
  await save.click();
  await expect(page.getByText('Application preferences saved.')).toBeVisible();
});

test('refreshing the activity shows that it runs, and why it did not', async ({
  page
}) => {
  await signIn(page, '/activity');
  let answer = () => {};
  const waiting = new Promise<void>((resolve) => (answer = resolve));
  await page.route('**/api/v1/capabilities*', async (route) => {
    await waiting;
    await route.fulfill({
      status: 500,
      json: { error: { message: 'The probe failed.' } }
    });
  });
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Refreshing…' })).toBeVisible();
  answer();
  await expect(page.getByRole('alert')).toHaveText('The probe failed.');
  await expect(
    page.getByRole('button', { name: 'Refresh', exact: true })
  ).toBeVisible();
});

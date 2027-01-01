import { expect, test, type Page } from '@playwright/test';

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
}

async function project(page: Page, kind = 'voiceover') {
  await signIn(page);
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const headers = { 'X-CSRF-Token': auth.csrf_token };
  const created = await page.request.post('/api/v1/sessions', {
    headers,
    data: {
      interface_mode: 'advanced',
      name: `Follows defaults ${crypto.randomUUID()}`,
      workflow_kind: kind
    }
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const { id } = await created.json();
  const root = `/api/v1/sessions/${id}`;
  const outcome = await (await page.request.get(`${root}/outcome-plan`)).json();
  const changed = await page.request.put(`${root}/outcome-plan`, {
    headers: { ...headers, 'If-Match': `"${outcome.revision}"` },
    data: {
      value: {
        ...outcome.value,
        transformations: {
          ...outcome.value.transformations,
          correct: true,
          translate: true
        }
      }
    }
  });
  expect(changed.ok(), await changed.text()).toBeTruthy();
  const settings = async (section: string) =>
    (await page.request.get(`${root}/settings/${section}`)).json();
  await page.goto(`/sessions/${id}`);
  await expect(page.getByTestId('session-workflow-root')).toHaveAttribute(
    'data-initialized',
    'true'
  );
  return { id, root, headers, settings };
}

async function clickSettings(page: Page, title: string) {
  const card = page
    .getByRole('heading', { name: title, exact: true })
    .locator('xpath=ancestor::article');
  const more = card.getByTestId('stage-disclosure-toggle');
  if (
    (await more.count()) &&
    (await more.getAttribute('aria-expanded')) === 'false'
  )
    await more.click();
  await card.getByRole('button', { name: 'Settings', exact: true }).click();
}

async function openStage(page: Page, title: string) {
  await clickSettings(page, title);
  const dialog = page.getByRole('dialog', { name: title, exact: true });
  await expect(dialog.getByRole('group').first()).toBeEnabled();
  return dialog;
}

test('a stage stores only what was changed in its settings', async ({
  page
}) => {
  const { settings } = await project(page);
  const dialog = await openStage(page, 'Correct');
  await dialog
    .getByLabel('Additional correction guidance')
    .first()
    .fill('Keep the dialect.');
  await dialog.getByRole('button', { name: 'Save settings' }).click();
  await expect(dialog).toHaveCount(0);
  expect((await settings('correction')).override).toEqual({
    enabled: true,
    instructions: 'Keep the dialect.'
  });
  // Opened and saved without a change, the project still follows the defaults.
  await (
    await openStage(page, 'Transcribe')
  )
    .getByRole('button', { name: 'Save settings' })
    .click();
  await expect(page.getByRole('dialog')).toHaveCount(0);
  expect((await settings('stt')).override).toEqual({});
  expect((await settings('subtitles')).override).toEqual({});
  const transcribe = await openStage(page, 'Transcribe');
  await transcribe
    .getByRole('checkbox', { name: /^Tell speakers apart/ })
    .check();
  await transcribe.getByRole('button', { name: 'Save settings' }).click();
  await expect(page.getByRole('dialog')).toHaveCount(0);
  expect((await settings('stt')).override).toEqual({
    diarization_enabled: true
  });
  const again = await openStage(page, 'Transcribe');
  await again
    .getByRole('checkbox', { name: /^More than eight people speak/ })
    .check();
  await expect(again.getByText(/^\s*Checking the selected model/)).toHaveCount(
    0
  );
  await expect(again.getByText(/Could not check model files/)).toHaveCount(0);
  await again.getByRole('button', { name: 'Save settings' }).click();
  await expect(page.getByRole('dialog')).toHaveCount(0);
  expect((await settings('stt')).override).toEqual({
    diarization_enabled: true,
    diarization_method: 'foxnose'
  });
});

test('changed settings are not lost by a press beside the window', async ({
  page
}) => {
  const { settings } = await project(page);
  let dialog = await openStage(page, 'Correct');
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);

  dialog = await openStage(page, 'Correct');
  const instructions = dialog
    .getByLabel('Additional correction guidance')
    .first();
  await instructions.fill('Keep the dialect.');
  await page.mouse.click(4, 4);
  const question = page.getByRole('alertdialog');
  await question.getByRole('button', { name: 'Keep editing' }).click();
  await expect(instructions).toHaveValue('Keep the dialect.');
  await page.keyboard.press('Escape');
  await question.getByRole('button', { name: 'Discard changes' }).click();
  await expect(dialog).toHaveCount(0);
  expect((await settings('correction')).override).toEqual({});
});

test('settings that could not be read are not saved over', async ({ page }) => {
  const { root } = await project(page);
  let away = true;
  await page.route(`**${root}/settings/correction`, (route) =>
    away
      ? route.fulfill({
          status: 503,
          json: { error: { code: 'busy', message: 'The library is busy.' } }
        })
      : route.continue()
  );
  await clickSettings(page, 'Correct');
  const dialog = page.getByRole('dialog', { name: 'Correct', exact: true });
  await expect(dialog.getByText('The library is busy.')).toBeVisible();
  await expect(
    dialog.getByRole('button', { name: 'Save settings' })
  ).toBeDisabled();
  away = false;
  await dialog.getByRole('button', { name: 'Try again' }).click();
  await expect(
    dialog.getByRole('button', { name: 'Save settings' })
  ).toBeEnabled();
});

test('the export settings of a project are the ones of its Output page', async ({
  page
}) => {
  const { id, settings } = await project(page, 'subtitles');
  await clickSettings(page, 'Export subtitles');
  const dialog = page.getByRole('dialog');
  await expect(
    dialog.getByRole('link', { name: 'Subtitle composition' })
  ).toHaveAttribute('href', `/sessions/${id}/text`);
  await dialog.getByLabel('Subtitle format').selectOption('vtt');
  await page.keyboard.press('Escape');
  await page
    .getByRole('alertdialog')
    .getByRole('button', { name: 'Keep editing' })
    .click();
  await dialog.getByRole('button', { name: 'Save settings' }).click();
  await expect(dialog.getByText('Output settings saved')).toBeVisible();
  expect((await settings('output')).override.subtitle_format).toBe('vtt');
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
});

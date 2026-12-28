import { Buffer } from 'node:buffer';
import { expect, test, type Locator, type Page } from '@playwright/test';

async function project(page: Page, workflowKind: string) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.locator('.app-shell')).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const headers = { 'X-CSRF-Token': auth.csrf_token as string };
  const created = await page.request.post('/api/v1/sessions', {
    headers,
    data: {
      interface_mode: 'advanced',
      name: `Kept settings ${crypto.randomUUID()}`,
      workflow_kind: workflowKind
    }
  });
  expect(created.ok()).toBeTruthy();
  const id = (await created.json()).id as string;
  const url = (section: string) => `/api/v1/sessions/${id}/settings/${section}`;
  const read = async (section: string) =>
    (await page.request.get(url(section))).json();
  const store = async (section: string, value: Record<string, unknown>) => {
    const { revision } = await read(section);
    const saved = await page.request.put(url(section), {
      headers: { ...headers, 'If-Match': `"${revision}"` },
      data: { value }
    });
    expect(saved.ok(), await saved.text()).toBeTruthy();
  };
  return { id, headers, read, store };
}

const revert = (page: Page) =>
  page.getByRole('button', { name: 'Revert to defaults', exact: true });

const loudnessField = (page: Page) =>
  page.getByLabel('Voice loudness target (LUFS)');

/**
 * Type -18 over the selected level. Firefox's synthetic minus key press does
 * not reach a number field, so the whole value is inserted there instead.
 */
async function typeNegativeLevel(
  page: Page,
  field: Locator,
  browserName: string
) {
  // The project page takes no input until it has loaded.
  await expect(async () => {
    await field.focus();
    await expect(field).toBeFocused({ timeout: 250 });
  }).toPass();
  await page.keyboard.press('ControlOrMeta+a');
  if (browserName === 'firefox') {
    await field.fill('');
    await page.keyboard.insertText('-18');
  } else await page.keyboard.type('-18', { delay: 20 });
}

const hiddenAudio = {
  fade_enabled: true,
  sentence_silence_ms: 600,
  paragraph_silence_ms: 900,
  synchronization_trim_silence: false
};

/** A voiceover with a source video, its hidden audio settings and the Output page. */
async function outputProject(page: Page) {
  const settings = await project(page, 'voiceover');
  const upload = await page.request.post('/api/v1/uploads', {
    headers: settings.headers,
    multipart: {
      session_id: settings.id,
      purpose: 'source',
      file: {
        name: 'source-video.mp4',
        mimeType: 'video/mp4',
        buffer: Buffer.from('media fixture')
      }
    }
  });
  expect(upload.ok()).toBeTruthy();
  await settings.store('audio', {
    ...hiddenAudio,
    synchronization_speed: 1.05
  });
  await settings.store('output', {
    audio_mode: 'mixed',
    video_tail_extension_policy: 'extend'
  });
  await page.goto(`/sessions/${settings.id}/output`);
  await expect(loudnessField(page)).toHaveValue('-16');
  return settings;
}

test('saving or reverting the output profile keeps what the page does not show', async ({
  page,
  browserName
}, info) => {
  const { read } = await outputProject(page);
  await page.getByRole('button', { name: 'Save output profile' }).click();
  await expect(page.getByText('Output settings saved')).toBeVisible();
  expect((await read('audio')).override).toMatchObject(hiddenAudio);
  expect((await read('output')).override).toEqual({
    audio_mode: 'mixed',
    video_tail_extension_policy: 'extend'
  });

  const loudness = loudnessField(page);
  await typeNegativeLevel(page, loudness, browserName);
  await page.getByRole('button', { name: 'Save output profile' }).click();
  await expect(page.getByText('Output settings saved')).toBeVisible();
  expect((await read('audio')).override).toMatchObject(hiddenAudio);
  expect((await read('output')).override).toMatchObject({
    mix_voice_lufs: -18,
    video_tail_extension_policy: 'extend'
  });

  // Out of range or emptied, the field goes to a level that can be stored.
  await loudness.fill('5');
  await loudness.blur();
  await expect(loudness).toHaveValue('-8');
  await loudness.fill('');
  await loudness.blur();
  await expect(loudness).toHaveValue('-8');

  const question = page.getByRole('alertdialog', {
    name: 'Go back to the default output settings?'
  });
  await revert(page).click();
  await expect(question).toBeVisible();
  await page.screenshot({ path: info.outputPath('revert-output.png') });
  await question.getByRole('button', { name: 'Cancel' }).click();
  expect((await read('output')).override.mix_voice_lufs).toBe(-18);
  await revert(page).click();
  await question.getByRole('button', { name: 'Revert to defaults' }).click();
  await expect(page.getByText('Reverted to the default')).toBeVisible();
  await expect(loudness).toHaveValue('-16');
  expect((await read('audio')).override).toEqual(hiddenAudio);
  expect((await read('output')).override).toEqual({
    video_tail_extension_policy: 'extend'
  });
});

test('a negative level typed over an existing one is stored as typed', async ({
  page,
  browserName
}) => {
  const { read } = await outputProject(page);
  const loudness = loudnessField(page);
  await typeNegativeLevel(page, loudness, browserName);
  await expect(loudness).toHaveValue('-18');
  await page.getByRole('button', { name: 'Save output profile' }).click();
  await expect(page.getByText('Output settings saved')).toBeVisible();
  const saved = (await read('output')).override.mix_voice_lufs;
  expect(saved).toBe(-18);
});

test('reverting the generation settings asks first and keeps several voices on', async ({
  page
}, info) => {
  const { id, read, store } = await project(page, 'audiobook');
  await store('tts', {
    casting_enabled: true,
    max_attempts: 7,
    voice: 'Someone',
    speed: 1.2
  });
  await page.goto(`/sessions/${id}`);
  await page
    .getByRole('heading', { name: 'Generate audio', exact: true })
    .locator('xpath=ancestor::article')
    .getByRole('button', { name: 'Settings' })
    .click();
  const dialog = page.getByRole('dialog');
  await expect(dialog).toHaveAttribute('aria-busy', 'false');
  const question = page.getByRole('alertdialog', {
    name: 'Go back to the default settings?'
  });
  await revert(page).click();
  await expect(question).toBeVisible();
  await page.screenshot({ path: info.outputPath('revert-stage.png') });
  await question.getByRole('button', { name: 'Cancel' }).click();
  await expect(dialog).toBeVisible();
  expect((await read('tts')).override.max_attempts).toBe(7);

  // A revert that fails must not leave what was typed for the next run.
  const settings = `**/sessions/${id}/settings/*`;
  await page.route(settings, (route) =>
    route.request().method() === 'GET'
      ? route.continue()
      : route.fulfill({
          status: 500,
          json: { error: { code: 'failed', message: 'The disk is full.' } }
        })
  );
  await revert(page).click();
  await question.getByRole('button', { name: 'Revert to defaults' }).click();
  await expect(dialog.getByText('The disk is full.')).toBeVisible();
  expect((await read('tts')).override.max_attempts).toBe(7);
  await page.unroute(settings);

  await revert(page).click();
  await question.getByRole('button', { name: 'Revert to defaults' }).click();
  await expect(
    page.getByText('Reverted to application defaults.')
  ).toBeVisible();
  const { override } = await read('tts');
  expect(override).toMatchObject({ casting_enabled: true, speed: 1.2 });
  for (const key of ['max_attempts', 'voice', 'speaker'])
    expect(override).not.toHaveProperty(key);
});

test('reverting the text preparation keeps settings it does not show', async ({
  page
}) => {
  const { id, read, store } = await project(page, 'audiobook');
  await store('text', {
    speech_optimization_mode: 'flexible',
    remove_diacritics: true
  });
  await page.goto(`/sessions/${id}`);
  await page
    .getByRole('heading', { name: 'Segment narration', exact: true })
    .locator('xpath=ancestor::article')
    .getByRole('button', { name: 'Settings' })
    .click();
  await expect(page.getByRole('dialog')).toHaveAttribute('aria-busy', 'false');
  await revert(page).click();
  await page
    .getByRole('alertdialog')
    .getByRole('button', { name: 'Revert to defaults' })
    .click();
  await expect(
    page.getByText('Reverted to application defaults.')
  ).toBeVisible();
  expect((await read('text')).override).toEqual({
    speech_optimization_mode: 'flexible'
  });
});

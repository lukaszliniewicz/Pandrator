import { expect, test, type Page } from '@playwright/test';

async function openWizard(page: Page, kind: RegExp) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  await page.getByRole('button', { name: kind }).first().click();
  return page.getByRole('dialog');
}

const recording = {
  name: 'harbour.mp4',
  mimeType: 'video/mp4',
  buffer: Buffer.from('media fixture')
};
const captions = '1\n00:00:00,000 --> 00:00:01,500\nGood morning.\n';

test('subtitles burned into a new voiceover stay chosen when the video arrives', async ({
  page
}) => {
  const wizard = await openWizard(page, /Create a voiceover/);
  const next = wizard.getByRole('button', { name: 'Continue' });
  await expect(next).toBeDisabled();
  await wizard.getByLabel('Source file').setInputFiles(recording);
  // Its answer moves the button below it.
  await expect(
    wizard.getByRole('status', { name: 'Transcription check' })
  ).toContainText('No transcription engine');
  await next.click();
  await wizard.getByLabel(/Video subtitles/).selectOption('burned');
  await wizard.getByRole('button', { name: 'Review', exact: true }).click();
  await wizard.getByLabel('Project name').fill(`Burned ${crypto.randomUUID()}`);
  await wizard
    .getByRole('button', { name: 'Create project', exact: true })
    .click();
  await page.waitForURL(/\/sessions\/[^/?]+$/);
  const id = page.url().split('/').pop();
  const output = await (
    await page.request.get(`/api/v1/sessions/${id}/settings/output`)
  ).json();
  expect(output.context.has_source_video).toBe(true);
  expect(output.effective.subtitle_mode).toBe('burned');
  // The language is not known before the recording has been heard.
  expect(output.override).not.toHaveProperty('language');
});

test('the dialog follows the source that is chosen and says what a project cannot use', async ({
  page
}) => {
  const wizard = await openWizard(page, /Create a voiceover/);
  const next = wizard.getByRole('button', { name: 'Continue' });
  const field = wizard.getByLabel('Source file');
  await field.setInputFiles({
    name: 'harbour.srt',
    mimeType: 'application/x-subrip',
    buffer: Buffer.from(captions)
  });

  await wizard.getByRole('button', { name: 'Paste', exact: true }).click();
  const text = wizard.getByPlaceholder('Paste text here…');
  await expect(next).toBeDisabled();
  await text.fill('It was a bright cold day in April.');
  await expect(wizard.getByRole('alert')).toContainText(
    'Text without times is read aloud in an audiobook.'
  );
  await expect(next).toBeDisabled();
  await text.fill(captions);
  await expect(wizard.getByRole('alert')).toHaveCount(0);
  await expect(next).toBeEnabled();

  // The file that is still held says nothing about a link.
  await wizard.getByRole('button', { name: 'URL', exact: true }).click();
  await wizard.getByLabel('Public media URL').fill('https://example.org/v=1');
  await next.click();
  await wizard.getByRole('button', { name: 'Review', exact: true }).click();
  await expect(wizard.getByText('Transcribe', { exact: true })).toBeVisible();
  await expect(wizard.getByLabel('Project name')).toHaveValue('New voiceover');

  await wizard.getByRole('button', { name: 'Back' }).click();
  await wizard.getByRole('button', { name: 'Back' }).click();
  await wizard.getByRole('button', { name: 'Upload', exact: true }).click();
  expect(
    await field.evaluate((input: HTMLInputElement) => input.files?.[0]?.name)
  ).toBe('harbour.srt');

  await wizard.getByRole('button', { name: 'Paste', exact: true }).click();
  await text.fill('It was a bright cold day in April.');
  await wizard
    .getByRole('button', { name: 'Make an audiobook instead' })
    .click();
  await expect(text).toHaveValue('It was a bright cold day in April.');
  await expect(next).toBeEnabled();
});

test('the dialog stays open while a new project gets its recording', async ({
  page
}) => {
  const wizard = await openWizard(page, /Create subtitles/);
  await wizard.getByLabel('Source file').setInputFiles(recording);
  // Its answer moves the button below it.
  await expect(
    wizard.getByRole('status', { name: 'Transcription check' })
  ).toContainText('No transcription engine');
  await wizard.getByRole('button', { name: 'Continue' }).click();
  await wizard.getByRole('button', { name: 'Review', exact: true }).click();
  await wizard.getByLabel('Project name').fill(`Upload ${crypto.randomUUID()}`);
  let release = () => {};
  const held = new Promise<void>((resolve) => (release = resolve));
  await page.route('**/api/v1/uploads**', async (route) => {
    await held;
    await route.continue();
  });
  await wizard
    .getByRole('button', { name: 'Create project', exact: true })
    .click();
  await expect(wizard.getByText('Uploading source')).toBeVisible();
  await wizard.getByRole('button', { name: 'Close' }).click();
  await expect(wizard.getByRole('status')).toContainText(
    'Your project is still being made.'
  );
  release();
  await page.waitForURL(/\/sessions\/[^/?]+$/);
});

for (const kind of [/Create subtitles/, /Create a voiceover/])
  test(`${kind.source}: a video and its subtitles make one project, without a transcription`, async ({
    page
  }) => {
    const wizard = await openWizard(page, kind);
    const next = wizard.getByRole('button', { name: 'Continue' });
    const own = wizard.getByLabel('Its subtitles');
    await expect(own).toHaveCount(0);
    await wizard.getByLabel('Source file').setInputFiles(recording);
    await own.setInputFiles({
      name: 'harbour.ass',
      mimeType: 'text/plain',
      buffer: Buffer.from('[Script Info]')
    });
    await expect(wizard.getByRole('alert')).toContainText(
      'Choose subtitles in the SRT or WebVTT format.'
    );
    await expect(next).toBeDisabled();
    await own.setInputFiles({
      name: 'harbour.srt',
      mimeType: 'application/x-subrip',
      buffer: Buffer.from(captions)
    });
    await expect(wizard.getByRole('alert')).toHaveCount(0);
    await next.click();
    await wizard.getByRole('button', { name: 'Review', exact: true }).click();
    await expect(
      wizard.getByText('Use subtitles', { exact: true })
    ).toBeVisible();
    await expect(wizard.getByText('Transcribe', { exact: true })).toHaveCount(
      0
    );
    await wizard.getByLabel('Project name').fill(`Both ${crypto.randomUUID()}`);
    await wizard
      .getByRole('button', { name: 'Create project', exact: true })
      .click();
    await page.waitForURL(/\/sessions\/[^/?]+$/);
    const id = page.url().split('/').pop();
    const status = await (
      await page.request.get(`/api/v1/sessions/${id}/sources/status`)
    ).json();
    expect(status.primary.filename).toBe('harbour.srt');
    expect(status.media.filename).toBe('harbour.mp4');
    expect(status.subtitle.has_video).toBe(true);
    expect(status.subtitle.cue_count).toBe(1);
  });

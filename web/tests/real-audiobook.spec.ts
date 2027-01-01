import { expect, test, type Page } from '@playwright/test';

// From a pasted text to a finished book with the real server, worker, database
// and FFmpeg. Only the speech is a tone (scripts/tone_speech_service.py), as
// long as the text would take to read: twenty letters a second.
const speech = `http://127.0.0.1:${process.env.PANDRATOR_E2E_SPEECH_PORT ?? '8198'}`;
const connection = `OpenAI-compatible TTS (${new URL(speech).host})`;
const services = '/api/v1/settings/services.tts';

const passages = [
  'Chapter One.',
  'The ferry left the harbour before dawn. Nobody on the quay waved.',
  'Marta counted the lights on the far shore and wrote the number down.',
  'Chapter Two.',
  'By noon the wind had turned, and the captain ordered soup for everyone.'
];
const addition = ' Then she closed the book and went below to sleep.';

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
}

async function connectSpeechService(page: Page) {
  await page.goto('/providers?speech=external');
  await page.getByRole('button', { name: 'Add a speech service' }).click();
  const dialog = page.getByRole('dialog', { name: 'Add a speech service' });
  await dialog.getByLabel('Address').fill(speech);
  await dialog.getByRole('button', { name: 'Try it' }).click();
  await dialog.getByRole('button', { name: 'Hear a sample' }).click();
  await expect
    .poll(() =>
      dialog
        .getByLabel('Sample', { exact: true })
        .evaluate((audio: HTMLAudioElement) => audio.duration)
    )
    .toBeGreaterThan(0.5);
  await dialog.getByRole('button', { name: /^(Add|Replace)/ }).click();
  await expect(dialog).toBeHidden();
  await expect(
    page.getByRole('article', { name: connection }).getByText('Answered at')
  ).toBeVisible();
}

async function createBook(page: Page) {
  await page.goto('/');
  await page
    .locator('main')
    .getByRole('button', { name: /audiobook/i })
    .first()
    .click();
  const wizard = page.getByRole('dialog');
  await wizard.getByRole('button', { name: /^Paste/ }).click();
  await wizard.getByPlaceholder('Paste text here…').fill(passages.join('\n\n'));
  await wizard.getByRole('button', { name: 'Continue' }).click();
  await wizard.getByRole('button', { name: 'Review', exact: true }).click();
  await wizard
    .getByLabel('Project name')
    .fill(`The Ferry ${crypto.randomUUID().slice(0, 8)}`);
  await wizard.getByRole('button', { name: 'Create project' }).click();
  await page.waitForURL(/\/sessions\/[^/?]+$/);
}

async function chooseVoice(page: Page) {
  await page.locator('summary', { hasText: 'Voice and narration' }).click();
  await page.getByRole('link', { name: 'Choose voice' }).click();
  const narrator = page
    .getByRole('heading', { name: 'Speech generation', exact: true })
    .locator('xpath=ancestor::section[1]');
  await narrator
    .getByRole('combobox', { name: /^Service/ })
    .selectOption({ label: connection });
  await narrator.getByRole('combobox', { name: /^Voice/ }).selectOption('high');
  await narrator.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(narrator.getByText('Saved for this project.')).toBeVisible();
}

test('a pasted text becomes an audiobook that can be corrected, exported and heard', async ({
  page
}) => {
  test.setTimeout(180_000);
  page.setDefaultTimeout(20_000);
  const slow = { timeout: 60_000 };
  await signIn(page);
  const before = await (await page.request.get(services)).json();
  try {
    await connectSpeechService(page);
    await createBook(page);
    await chooseVoice(page);

    // Generate, and turn to the passages without waiting for an answer.
    const tabs = page.getByRole('navigation', { name: 'Project sections' });
    await tabs.getByRole('link', { name: 'Overview', exact: true }).click();
    await page.getByRole('button', { name: 'Automatic workflow' }).click();
    await page.getByRole('button', { name: 'Generate audio segments' }).click();
    await tabs.getByRole('link', { name: 'Generation', exact: true }).click();
    const rows = page.locator('tbody').getByRole('row');
    await expect(rows).toHaveCount(passages.length, slow);
    for (const [index, passage] of passages.entries()) {
      await expect(rows.nth(index)).toContainText(passage);
      await expect(rows.nth(index)).toContainText('completed', slow);
    }

    // A corrected passage needs a new recording, and only that passage.
    await page.getByRole('button', { name: 'advanced', exact: true }).click();
    const corrected = rows.filter({ hasText: 'Marta counted' });
    await page.getByText(passages[2]).dblclick();
    const editor = page.getByRole('textbox', {
      name: 'Spoken override for segment 3'
    });
    await expect(editor).toBeFocused();
    await editor.fill(passages[2] + addition);
    await page.getByRole('button', { name: 'Done editing' }).click();
    await expect(corrected).toContainText('Text changed', slow);
    await expect(rows.filter({ hasText: 'Text changed' })).toHaveCount(1);
    await corrected
      .getByRole('button', { name: 'Regenerate segment 3' })
      .click();
    await page
      .getByRole('menuitem', { name: 'Regenerate', exact: true })
      .click();
    await expect(corrected).toContainText('completed', slow);
    await expect(rows.filter({ hasText: 'completed' })).toHaveCount(
      passages.length
    );

    // MP3, because the browser of these tests cannot play an M4B.
    await tabs.getByRole('link', { name: 'Output', exact: true }).click();
    await page
      .getByRole('combobox', { name: 'Format', exact: true })
      .selectOption({ label: 'MP3' });
    await page.getByRole('button', { name: 'Create export' }).click();
    await page
      .getByRole('button', { name: /^Preview The_Ferry.*\.mp3$/ })
      .click(slow);
    const player = page.getByRole('dialog');
    const book = player.locator('audio');
    const length = () =>
      book.evaluate((audio: HTMLAudioElement) => audio.duration);
    const spoken =
      [...passages, addition].reduce((sum, text) => sum + text.length, 0) / 20;
    await expect.poll(length, slow).toBeGreaterThan(spoken - 0.5);
    expect(await length()).toBeLessThan(spoken + 10);
    await player.getByRole('button', { name: 'Play', exact: true }).click();
    // Firefox on a computer without a sound card takes its time to begin.
    await expect
      .poll(
        () => book.evaluate((audio: HTMLAudioElement) => audio.currentTime),
        slow
      )
      .toBeGreaterThan(0.5);
  } finally {
    const auth = await (await page.request.get('/api/v1/auth/status')).json();
    const now = await (await page.request.get(services)).json();
    const restored = await page.request.put(services, {
      headers: {
        'If-Match': `"${now.revision}"`,
        'X-CSRF-Token': auth.csrf_token
      },
      data: { value: before.value ?? {} }
    });
    // Soft: a failure above is the one to read.
    expect.soft(restored.ok(), await restored.text()).toBeTruthy();
  }
});

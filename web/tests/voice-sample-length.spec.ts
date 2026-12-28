import { expect, test, type Page } from '@playwright/test';
import { voiceReferenceFixture } from './helpers/voice-reference';

/** Every voice as the server lists it, with what these tests are about added. */
async function voicesWith(page: Page, extra: Record<string, unknown>) {
  await page.route(/\/api\/v1\/voices(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') return route.fallback();
    const response = await route.fetch();
    const json = await response.json();
    for (const voice of json.items)
      if (voice.name.startsWith('Draft voice A')) Object.assign(voice, extra);
    await route.fulfill({ response, json });
  });
}

test('a sample too long for audio.cpp says so and is cropped from there', async ({
  page
}) => {
  await voicesWith(page, {
    preferred_sample_id: 'second',
    preferred_sample_duration_seconds: 150.4,
    sample_seconds_limits: { audio_cpp: 109.2 }
  });
  const f = await voiceReferenceFixture(page);
  await expect(f.rows.nth(0).getByText('audio.cpp takes up to')).toHaveCount(0);
  await expect(
    f.rows.nth(1).getByText('is 2:30 long, and audio.cpp takes up to 1:49')
  ).toBeVisible();
  await f.rows.nth(1).getByRole('button', { name: 'Crop it…' }).click();
  const dialog = page.getByRole('dialog', {
    name: 'Trim and import a voice sample'
  });
  await expect(dialog.getByLabel('Source')).toHaveValue('second-audio');
  await expect(dialog.getByLabel('End (seconds)')).toHaveValue('109');
});

test('a sample of ordinary length says nothing about its length', async ({
  page
}) => {
  await voicesWith(page, {
    preferred_sample_id: 'second',
    preferred_sample_duration_seconds: 30,
    sample_seconds_limits: { audio_cpp: 109.2 }
  });
  const f = await voiceReferenceFixture(page);
  await expect(f.rows).toHaveCount(2);
  await expect(page.getByText('audio.cpp takes up to')).toHaveCount(0);
});

test('a voice that Google never confirmed says why it is empty', async ({
  page
}) => {
  await voicesWith(page, {
    metadata_json: {
      google_voice_design: {
        state: 'uncertain',
        warning: 'Google voice creation could not be confirmed.'
      }
    }
  });
  await voiceReferenceFixture(page);
  await expect(
    page.getByText('Google voice creation could not be confirmed.')
  ).toBeVisible();
});

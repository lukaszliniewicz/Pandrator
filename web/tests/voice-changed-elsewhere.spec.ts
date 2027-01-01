import { expect, test, type Page } from '@playwright/test';

type Voice = { id: string; name: string; revision: number };

function wav(seconds = 1) {
  const data = Buffer.alloc(16000 * 2 * seconds);
  for (let i = 0; i < data.length / 2; i += 1)
    data.writeInt16LE(Math.round(8000 * Math.sin(i / 12)), i * 2);
  const header = Buffer.alloc(44);
  header.write('RIFF');
  header.writeUInt32LE(36 + data.length, 4);
  header.write('WAVEfmt ', 8);
  header.writeUInt32LE(16, 16);
  header.writeUInt16LE(1, 20);
  header.writeUInt16LE(1, 22);
  header.writeUInt32LE(16000, 24);
  header.writeUInt32LE(32000, 28);
  header.writeUInt16LE(2, 32);
  header.writeUInt16LE(16, 34);
  header.write('data', 36);
  header.writeUInt32LE(data.length, 40);
  return Buffer.concat([header, data]);
}

/** The library with a new voice, and the requests of somebody who is no tab. */
async function library(page: Page) {
  await page.goto('/voices');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(
    page.getByRole('heading', { name: 'Voice library', exact: true })
  ).toBeVisible();
  const { csrf_token } = await (
    await page.request.get('/api/v1/auth/status')
  ).json();
  const headers = { 'X-CSRF-Token': csrf_token };
  const create = async (prefix: string) => {
    const response = await page.request.post('/api/v1/voices', {
      headers,
      data: {
        name: `${prefix} ${crypto.randomUUID().slice(0, 8)}`,
        language: 'en',
        description: 'A dry voice.'
      }
    });
    expect(response.ok(), await response.text()).toBeTruthy();
    return (await response.json()) as Voice;
  };
  return {
    headers,
    create,
    async describe(voice: Voice, description: string) {
      const { items } = await (await page.request.get('/api/v1/voices')).json();
      const { revision } = items.find((item: Voice) => item.id === voice.id);
      const response = await page.request.patch(`/api/v1/voices/${voice.id}`, {
        headers: { ...headers, 'If-Match': `"${revision}"` },
        data: { description }
      });
      expect(response.ok(), await response.text()).toBeTruthy();
    },
    async open(voice: Voice, samples = true) {
      await page.goto('/voices');
      await page.getByLabel('Search voices', { exact: true }).fill(voice.name);
      await page.getByRole('button', { name: voice.name, exact: true }).click();
      if (!samples) return;
      await page
        .getByRole('button', { name: 'Samples & setup', exact: true })
        .click();
      await expect(
        page.getByRole('heading', { name: 'Samples', exact: true })
      ).toBeVisible();
      await expect(
        page.getByRole('button', { name: 'Upload sample', exact: true }).first()
      ).toBeEnabled();
    },
    async upload() {
      const chooser = page.waitForEvent('filechooser');
      await page
        .getByRole('button', { name: 'Upload sample', exact: true })
        .first()
        .click();
      await (
        await chooser
      ).setFiles({ name: 'voice.wav', mimeType: 'audio/wav', buffer: wav() });
    }
  };
}

const rows = (page: Page) =>
  page
    .locator('article')
    .filter({ has: page.getByRole('button', { name: 'Delete voice sample' }) })
    .filter({ hasNot: page.locator('article') });

test('a voice edited elsewhere while its samples are open still takes an upload', async ({
  page
}) => {
  const shown = await library(page);
  const voice = await shown.create('Edited meanwhile');
  await shown.open(voice);
  await shown.describe(voice, 'A voice somebody else described.');
  // The page around the sample tools shows the change by itself.
  await expect(
    page.getByText('A voice somebody else described.')
  ).toBeVisible();
  await shown.upload();
  await expect(
    page.getByRole('status').filter({ hasText: 'Voice sample saved.' })
  ).toBeVisible();
  await expect(rows(page)).toHaveCount(1);
  await expect(page.getByRole('alert')).toHaveCount(0);
});

test('a voice deleted in its own page is gone from the page and the list', async ({
  page
}) => {
  const shown = await library(page);
  const voice = await shown.create('To be deleted');
  await shown.open(voice);
  await page.getByRole('button', { name: 'Delete voice', exact: true }).click();
  await page
    .getByRole('dialog')
    .getByRole('button', { name: /^Delete/ })
    .click();
  await expect(
    page.getByText('Voice and its managed local samples were deleted.')
  ).toBeVisible();
  await expect(
    page.getByRole('heading', { name: 'Voice library', exact: true })
  ).toBeVisible();
  await expect(page.getByLabel('Search voices')).toHaveValue(voice.name);
  await expect(
    page.getByRole('button', { name: voice.name, exact: true })
  ).toHaveCount(0);
});

test('unsaved text stays when the voice is changed elsewhere, until it is loaded again', async ({
  page
}) => {
  const shown = await library(page);
  const voice = await shown.create('Two writers');
  await shown.open(voice, false);
  await page.getByRole('button', { name: 'Edit profile', exact: true }).click();
  const description = page.getByLabel('Description', { exact: true });
  await description.fill('Half of a description');
  await shown.describe(voice, 'The description of somebody else.');
  const message = page
    .getByRole('status')
    .filter({ hasText: 'This voice was changed elsewhere.' });
  await expect(message).toBeVisible();
  await expect(description).toHaveValue('Half of a description');
  await expect(description).toBeFocused();
  await message.getByRole('button', { name: 'Load it again' }).click();
  await expect(description).toHaveValue('The description of somebody else.');
  await expect(message).toHaveCount(0);
  await description.fill('Written after both.');
  await page.getByRole('button', { name: 'Save profile', exact: true }).click();
  await expect(
    page.getByText('Voice profile saved.', { exact: true })
  ).toBeVisible();
});

test('a typed transcript stays when the voice is changed elsewhere', async ({
  page
}) => {
  const shown = await library(page);
  const voice = await shown.create('Half a transcript');
  await shown.open(voice);
  await shown.upload();
  await expect(rows(page)).toHaveCount(1);
  await rows(page).locator('summary').click();
  const text = rows(page).getByRole('textbox');
  await text.fill('What I hear so far');
  await shown.describe(voice, 'Described in the meantime.');
  const message = page
    .getByRole('status')
    .filter({ hasText: 'This voice was changed elsewhere.' });
  await expect(message).toBeVisible();
  await expect(text).toHaveValue('What I hear so far');
  await message.getByRole('button', { name: 'Load it again' }).click();
  await expect(message).toHaveCount(0);
  // Nobody else has written a transcript, so there was none to lose this one to.
  await expect(text).toHaveValue('What I hear so far');
  await page
    .getByRole('button', { name: 'Save reviewed transcript', exact: true })
    .click();
  await expect(
    page.getByRole('status').filter({ hasText: 'Reviewed transcript saved.' })
  ).toBeVisible();
});

const cloning = {
  default_service: '',
  services: [
    {
      id: 'audio_cpp',
      name: 'audio.cpp',
      adapter: 'audio_cpp',
      available: true,
      supports_voice_cloning: true,
      models: ['clone-model'],
      model_catalog: []
    }
  ]
};

test('a sample uploaded on the library page is not linked to a provider by itself', async ({
  page
}) => {
  await page.route('**/api/v1/services/tts**', (route) =>
    route.fulfill({ json: cloning })
  );
  const published: string[] = [];
  page.on('request', (request) => {
    if (
      request.method() !== 'GET' &&
      /\/voices\/[^/]+\/(publish|providers)/.test(request.url())
    )
      published.push(request.url());
  });
  const shown = await library(page);
  const voice = await shown.create('Only kept');
  await shown.open(voice);
  await shown.upload();
  await expect(rows(page)).toHaveCount(1);
  await expect(
    page.getByRole('status').filter({ hasText: 'Voice sample saved.' })
  ).toBeVisible();
  expect(published).toEqual([]);
});

test('a designed sample saved with another voice opens that voice', async ({
  page
}) => {
  const service = {
    ...cloning.services[0],
    models: ['qwen3_tts_1_7b_voicedesign_q8_0']
  };
  await page.route('**/api/v1/services/tts**', (route) =>
    route.fulfill({ json: { ...cloning, services: [service] } })
  );
  let auditions = 0;
  await page.route('**/api/v1/services/tts/audio_cpp/preview**', (route) =>
    route.fulfill({ json: { id: `audition-${++auditions}`, status: 'queued' } })
  );
  await page.route('**/api/v1/jobs/audition-*', (route) =>
    route.fulfill({
      json: {
        id: new URL(route.request().url()).pathname.split('/').pop(),
        status: 'succeeded',
        result_json: { artifact_id: `designed-${auditions}` }
      }
    })
  );
  await page.route('**/api/v1/artifacts/designed-*/content', (route) =>
    route.fulfill({ contentType: 'audio/wav', body: wav() })
  );
  const shown = await library(page);
  const voice = await shown.create('Shown');
  const other = await shown.create('Other');
  const saved: string[] = [];
  await page.route('**/api/v1/voices/*/samples/from-preview**', (route) => {
    saved.push(new URL(route.request().url()).pathname);
    return route.fulfill({
      status: 202,
      json: { id: 'promotion', status: 'queued' }
    });
  });
  await page.route('**/api/v1/jobs/promotion', (route) =>
    route.fulfill({
      json: { id: 'promotion', status: 'succeeded', result_json: {} }
    })
  );
  await shown.open(voice);
  await page
    .getByRole('button', { name: 'Design sample', exact: true })
    .first()
    .click();
  const designer = page.getByRole('dialog', {
    name: 'Design a reusable voice'
  });
  await designer
    .getByLabel('Voice description', { exact: false })
    .fill('Older, dry, low.');
  await designer.getByRole('button', { name: 'Continue to auditions' }).click();
  await designer.getByRole('button', { name: 'Generate 3 candidates' }).click();
  await expect(designer.getByRole('radio', { name: /Candidate/ })).toHaveCount(
    3
  );
  await designer.getByRole('button', { name: '1. Voice brief' }).click();
  await designer.getByLabel('Save to').selectOption(other.id);
  await designer.getByRole('button', { name: 'Continue to auditions' }).click();
  // Paid for once: both voices speak the same language.
  await expect(designer.getByRole('radio', { name: /Candidate/ })).toHaveCount(
    3
  );
  expect(auditions).toBe(3);
  await designer.getByRole('checkbox').first().uncheck();
  await designer
    .getByRole('button', { name: 'Save selected voice', exact: true })
    .click();
  await expect(designer).toHaveCount(0);
  await expect(
    page.getByRole('heading', { name: other.name, exact: true })
  ).toBeVisible();
  expect(saved).toHaveLength(1);
  expect(saved[0]).toContain(other.id);
});

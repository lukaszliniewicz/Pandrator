import { expect, test, type Page } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';
import { readFile } from 'node:fs/promises';
import { execFileSync } from 'node:child_process';
import type {
  SoundCandidate,
  SoundCatalogue,
  SoundGeneration,
  SoundModel
} from '../src/lib/sound-api';

const soundModel: SoundModel = {
  id: 'stable_audio_3_small_sfx_q8_0',
  label: 'Sound effects model',
  family: 'stable_audio',
  cached: true,
  kinds: ['sound'],
  description: 'Sound effects only',
  backends: ['cpu'],
  duration: { minimum: 1, maximum: 30, default: 4 },
  supports_lyrics: false,
  seed_maximum: 4294967295,
  download_bytes: 0,
  available: true,
  parameters: {}
};
const musicModel: SoundModel = {
  ...soundModel,
  id: 'stable_audio_3_small_music_q8_0',
  label: 'Music model',
  kinds: ['music'],
  description: 'Music only',
  duration: { minimum: 1, maximum: 90, default: 12 }
};

async function fixture(
  page: Page,
  {
    musicAvailable = false,
    delayCatalogue = false,
    candidates = [],
    music = musicModel
  }: {
    musicAvailable?: boolean;
    delayCatalogue?: boolean;
    candidates?: SoundCandidate[];
    music?: SoundModel;
  } = {}
) {
  const errors: string[] = [];
  const requests: SoundGeneration[] = [];
  page.on('pageerror', (error) => errors.push(error.message));
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(
    page.getByRole('heading', { name: 'Create a project', exact: true })
  ).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  const catalogue: SoundCatalogue = {
    runtime: { available: true, version: '0.9.1' },
    models: [soundModel, { ...music, available: musicAvailable }],
    defaults: { model_id: soundModel.id, duration_seconds: 4, threads: 4 }
  };
  let releaseCatalogue = () => {};
  const catalogueReady = delayCatalogue
    ? new Promise<void>((resolve) => {
        releaseCatalogue = resolve;
      })
    : Promise.resolve();
  await page.route('**/api/v1/sounds/catalogue', async (route) => {
    await catalogueReady;
    await route.fulfill({ json: catalogue });
  });
  await page.route('**/api/v1/sounds/candidates?*', (route) =>
    route.fulfill({ json: { items: candidates, next_cursor: null } })
  );
  await page.route('**/api/v1/sounds/candidates/*', (route) =>
    route.fulfill({
      json: candidates.find((item) => route.request().url().endsWith(item.id))
    })
  );
  await page.route('**/api/v1/sounds/generate', (route) => {
    requests.push(route.request().postDataJSON() as SoundGeneration);
    return route.fulfill({
      status: 400,
      json: {
        code: 'fixture_request',
        message: 'Request recorded by the test.'
      }
    });
  });
  await page.goto('/sounds');
  await expect(
    page.getByRole('combobox', { name: 'Create', exact: true })
  ).toBeVisible();
  if (!delayCatalogue)
    await expect(
      page.getByRole('combobox', { name: 'Model', exact: true })
    ).toHaveValue(soundModel.id);
  return { errors, requests, releaseCatalogue };
}

for (const width of [1280, 390]) {
  test(`an unavailable music choice clears sound settings and cannot submit a sound-only model at ${width}px`, async ({
    page
  }, info) => {
    await page.setViewportSize({ width, height: 900 });
    const f = await fixture(page);
    const create = page.getByRole('combobox', { name: 'Create', exact: true });
    const model = page.getByRole('combobox', { name: 'Model', exact: true });
    const prompt = page.getByLabel('Description', { exact: true });
    await create.selectOption('music');
    await prompt.fill('A quiet instrumental piano intro.');
    await expect(model).toHaveValue('');
    await expect(model).toBeDisabled();
    await expect(
      page.getByText('No models are available for music.', { exact: true })
    ).toBeVisible();
    await expect(
      page.getByLabel('Duration (seconds)', { exact: true })
    ).toBeDisabled();
    await expect(
      page.getByRole('button', { name: 'Generate', exact: true })
    ).toBeDisabled();
    await expect(
      page.getByText('Length: 1–30 seconds.', { exact: true })
    ).not.toBeVisible();
    expect(
      await page.evaluate(
        () =>
          document.documentElement.scrollWidth <=
          document.documentElement.clientWidth
      )
    ).toBe(true);
    const accessibility = await new AxeBuilder({ page }).analyze();
    expect(
      accessibility.violations.filter((violation) =>
        ['serious', 'critical'].includes(violation.impact ?? '')
      )
    ).toEqual([]);
    await page.screenshot({
      path: info.outputPath('unavailable-music.png'),
      fullPage: true
    });
    // The submit handler must guard programmatic submissions as well as clicks.
    await page
      .locator('form')
      .filter({
        has: page.getByRole('button', { name: 'Generate', exact: true })
      })
      .dispatchEvent('submit');
    await expect(page.getByRole('alert')).toContainText(
      'Choose an available model and backend'
    );
    expect(f.requests).toEqual([]);

    await create.selectOption('sound');
    await expect(model).toHaveValue(soundModel.id);
    await expect(prompt).toHaveValue('A quiet instrumental piano intro.');
    await expect(
      page.getByLabel('Duration (seconds)', { exact: true })
    ).toHaveValue('4');
    await page.getByRole('button', { name: 'Generate', exact: true }).click();
    await expect.poll(() => f.requests.length).toBe(1);
    expect(f.requests[0]).toMatchObject({
      kind: 'sound',
      model_id: soundModel.id,
      parameters: {}
    });
    expect(f.errors).toEqual([]);
  });
}

test('a late catalogue response preserves the selected kind and chooses its compatible model', async ({
  page
}) => {
  const f = await fixture(page, { musicAvailable: true, delayCatalogue: true });
  try {
    await page
      .getByRole('combobox', { name: 'Create', exact: true })
      .selectOption('music');
    await page
      .getByLabel('Description', { exact: true })
      .fill('A slow piano melody.');
    f.releaseCatalogue();
    await expect(
      page.getByRole('combobox', { name: 'Model', exact: true })
    ).toHaveValue(musicModel.id);
    await expect(
      page.getByLabel('Duration (seconds)', { exact: true })
    ).toHaveValue('12');
    await page.getByRole('button', { name: 'Generate', exact: true }).click();
    await expect.poll(() => f.requests.length).toBe(1);
    expect(f.requests[0]).toMatchObject({
      kind: 'music',
      model_id: musicModel.id,
      duration_seconds: 12
    });
    expect(f.errors).toEqual([]);
  } finally {
    f.releaseCatalogue();
  }
});

test('reusing an incompatible take cannot submit until a compatible model is chosen', async ({
  page
}) => {
  const candidate: SoundCandidate = {
    id: 'incompatible-take',
    status: 'ready',
    job_id: null,
    artifact_id: null,
    item_id: null,
    duration_seconds: 4,
    sample_rate: 44100,
    channels: 1,
    created_at: '2026-10-12T00:00:00Z',
    provenance: {
      model_id: soundModel.id,
      kind: 'music',
      prompt: 'A recorded music description.',
      backend: 'cpu',
      parameters: { guidance_scale: 2 }
    }
  };
  const f = await fixture(page, {
    musicAvailable: true,
    candidates: [candidate]
  });
  await page.getByRole('button', { name: 'Use settings', exact: true }).click();
  const model = page.getByRole('combobox', { name: 'Model', exact: true });
  await expect(
    page.getByRole('combobox', { name: 'Create', exact: true })
  ).toHaveValue('music');
  await expect(model).toHaveValue('');
  await expect(
    page.getByRole('button', { name: 'Generate', exact: true })
  ).toBeDisabled();
  await page
    .locator('form')
    .filter({
      has: page.getByRole('button', { name: 'Generate', exact: true })
    })
    .dispatchEvent('submit');
  await expect(page.getByRole('alert')).toContainText(
    'Choose an available model and backend'
  );
  expect(f.requests).toEqual([]);
  await model.selectOption(musicModel.id);
  await page.getByRole('button', { name: 'Generate', exact: true }).click();
  await expect.poll(() => f.requests.length).toBe(1);
  expect(f.requests[0]).toMatchObject({
    kind: 'music',
    model_id: musicModel.id,
    parameters: {}
  });
  expect(f.errors).toEqual([]);
});

const yueModel: SoundModel = {
  ...musicModel,
  id: 'yue2_main_q8_0',
  label: 'YuE2 Q8',
  family: 'yue2',
  supports_lyrics: true,
  duration: { minimum: 8, maximum: 360, default: 30 },
  parameters: {
    instrumental: { type: 'boolean', label: 'Instrumental', default: false },
    cot: {
      type: 'string',
      label: 'Chain-of-thought mode',
      default: 'full',
      options: ['off', 'melody', 'full']
    }
  },
  instrumental_adapter: {
    id: 'yue2_instrumental_ar_v3abc_bf16',
    repository: 'Mothersuperior/YuE2-instrumental-cot-full-loras',
    revision: '947f2f4b28978b2b6c3e316e6a87925c76bf3c4b',
    filename: 'ar_lora_inst_v3abc.bf16.safetensors',
    size_bytes: 139502088,
    sha256: 'e408fd3148b75b1165f7ddbf63db575d83bb6402a0b5f876fcb767dbcb2c5414',
    license: 'CC-BY-NC-4.0',
    source_url:
      'https://huggingface.co/Mothersuperior/YuE2-instrumental-cot-full-loras'
  }
};
const instrumentalCandidate: SoundCandidate = {
  id: 'instrumental-take',
  status: 'ready',
  job_id: null,
  artifact_id: 'instrumental-audio',
  item_id: null,
  duration_seconds: 8,
  sample_rate: 44100,
  channels: 2,
  created_at: '2026-10-12T12:00:00Z',
  provenance: {
    model_id: yueModel.id,
    kind: 'music',
    prompt: 'A solo piano introduction.',
    lyrics: '[instrumental]',
    parameters: { instrumental: true, cot: 'full' },
    backend: 'cpu',
    duration_seconds: 8
  }
};

for (const width of [1280, 390]) {
  test(`YuE2 instrumental settings restore and preserve typed lyrics at ${width}px`, async ({
    page
  }, info) => {
    await page.setViewportSize({ width, height: 1000 });
    const f = await fixture(page, {
      musicAvailable: true,
      music: yueModel,
      candidates: [instrumentalCandidate]
    });
    const tools = page.locator('dialog[data-workspace-tools]');
    if (width === 390 && (await tools.isVisible())) {
      await page.keyboard.press('Escape');
      await expect(tools).not.toBeVisible();
    }
    await page
      .getByRole('button', { name: 'Use settings', exact: true })
      .click();
    const toggle = page.getByRole('checkbox', {
      name: 'Instrumental',
      exact: true
    });
    await expect(toggle).toBeChecked();
    await expect(
      page.getByRole('link', { name: /Adapter licence: CC BY-NC 4.0/ })
    ).toBeVisible();
    await expect(
      page.getByRole('textbox', { name: /Lyrics/ })
    ).not.toBeVisible();
    await page.screenshot({
      path: info.outputPath('yue2-instrumental.png'),
      fullPage: true
    });
    await toggle.uncheck();
    const lyrics = page.getByRole('textbox', { name: /Lyrics/ });
    await expect(lyrics).toHaveValue('');
    await lyrics.fill('Lyrics I want to keep');
    await page.getByText('Advanced settings', { exact: true }).click();
    await page
      .getByRole('combobox', { name: /Chain-of-thought mode/ })
      .selectOption('off');
    await toggle.check();
    await expect(lyrics).not.toBeVisible();
    await expect(
      page.getByRole('combobox', { name: /Chain-of-thought mode/ })
    ).not.toBeVisible();
    await page.getByRole('button', { name: 'Generate', exact: true }).click();
    await expect.poll(() => f.requests.length).toBe(1);
    expect(f.requests[0]).toMatchObject({
      model_id: yueModel.id,
      lyrics: '[instrumental]',
      parameters: { instrumental: true, cot: 'full' }
    });
    await toggle.uncheck();
    await expect(lyrics).toHaveValue('Lyrics I want to keep');
    await page.getByRole('button', { name: 'Generate', exact: true }).click();
    await expect.poll(() => f.requests.length).toBe(2);
    expect(f.requests[1].lyrics).toBe('Lyrics I want to keep');
    expect(f.requests[1].parameters?.instrumental).toBe(false);
    await toggle.check();
    await page
      .getByRole('combobox', { name: 'Create', exact: true })
      .selectOption('sound');
    await expect(toggle).not.toBeVisible();
    await page.getByRole('button', { name: 'Generate', exact: true }).click();
    await expect.poll(() => f.requests.length).toBe(3);
    expect(f.requests[2].parameters).toEqual({});
    await page
      .getByRole('combobox', { name: 'Create', exact: true })
      .selectOption('music');
    await expect(toggle).not.toBeChecked();
    expect(
      await page.evaluate(
        () =>
          document.documentElement.scrollWidth <=
          document.documentElement.clientWidth
      )
    ).toBe(true);
    const accessibility = await new AxeBuilder({ page }).analyze();
    expect(
      accessibility.violations.filter((v) =>
        ['serious', 'critical'].includes(v.impact ?? '')
      )
    ).toEqual([]);
    expect(f.errors).toEqual([]);
  });
}

function sampleWav() {
  const samples = 8000;
  const wav = Buffer.alloc(44 + samples * 2);
  wav.write('RIFF', 0);
  wav.writeUInt32LE(wav.length - 8, 4);
  wav.write('WAVEfmt ', 8);
  wav.writeUInt32LE(16, 16);
  wav.writeUInt16LE(1, 20);
  wav.writeUInt16LE(1, 22);
  wav.writeUInt32LE(8000, 24);
  wav.writeUInt32LE(16000, 28);
  wav.writeUInt16LE(2, 32);
  wav.writeUInt16LE(16, 34);
  wav.write('data', 36);
  wav.writeUInt32LE(samples * 2, 40);
  for (let i = 0; i < samples; i++)
    wav.writeInt16LE(Math.round(5000 * Math.sin(i / 10)), 44 + i * 2);
  return wav;
}

for (const format of ['wav', 'flac']) {
  test(`ready candidates and saved variants download the original ${format} file`, async ({
    page
  }, info) => {
    const failed = {
      ...instrumentalCandidate,
      id: 'failed-take',
      status: 'failed',
      artifact_id: null
    };
    const f = await fixture(page, {
      musicAvailable: true,
      music: yueModel,
      candidates: [failed]
    });
    await expect(
      page.getByRole('link', { name: 'Download candidate audio', exact: true })
    ).toHaveCount(0);
    // Exercise the authenticated file endpoint and real import/save lifecycle.
    // Browser download requests do not use page-scoped route interception.
    await page.unroute('**/api/v1/sounds/candidates?*');
    await page.unroute('**/api/v1/sounds/candidates/*');
    let original = sampleWav();
    if (format === 'flac') {
      const flacPath = info.outputPath('sample.flac');
      // A seekable output lets FFmpeg finalize the FLAC duration metadata.
      execFileSync('ffmpeg', ['-v', 'error', '-i', 'pipe:0', '-y', flacPath], {
        input: original
      });
      original = await readFile(flacPath);
    }
    const filename = `download-sample.${format}`;
    // The page ignores a file while it is still opening the first take, and
    // disables its button for that time. Wait as a person would have to.
    await expect(
      page.getByRole('button', { name: 'Import audio', exact: true })
    ).toBeEnabled();
    await page.getByLabel('Import sound audio', { exact: true }).setInputFiles({
      name: filename,
      mimeType: `audio/${format}`,
      buffer: original
    });
    const take = page
      .getByRole('article', { name: 'Candidate take', exact: true })
      .filter({
        has: page.getByRole('textbox', { name: 'Name', exact: true })
      });
    const link = take.getByRole('link', {
      name: 'Download candidate audio',
      exact: true
    });
    await expect(link).toBeVisible();
    const candidateDownload = page.waitForEvent('download');
    await link.click();
    const download = await candidateDownload;
    expect(download.suggestedFilename()).toMatch(new RegExp(`\\.${format}$`));
    expect(await readFile((await download.path())!)).toEqual(original);
    await take
      .getByRole('textbox', { name: 'Name', exact: true })
      .fill(`Saved piano ${format}`);
    await take
      .locator('form')
      .getByRole('button', { name: 'Save', exact: true })
      .click();
    await page
      .getByRole('article', { name: 'Candidate take', exact: true })
      .filter({ hasText: filename })
      .getByRole('button', { name: 'Open saved clip' })
      .click();
    const savedLink = page.getByRole('link', {
      name: `Download Saved piano ${format} variant`,
      exact: true
    });
    await expect(savedLink).toBeVisible();
    const savedDownload = page.waitForEvent('download');
    await savedLink.click();
    const saved = await savedDownload;
    expect(saved.suggestedFilename()).toMatch(new RegExp(`\\.${format}$`));
    expect(await readFile((await saved.path())!)).toEqual(original);
    await page.screenshot({
      path: info.outputPath(`saved-${format}-download.png`),
      fullPage: true
    });
    expect(f.errors).toEqual([]);
  });
}

function take(number: number, status = 'ready'): SoundCandidate {
  return {
    id: `take-${number}`,
    status,
    job_id: `job-${number}`,
    artifact_id: status === 'ready' ? `audio-${number}` : null,
    item_id: null,
    duration_seconds: status === 'ready' ? 4 : null,
    sample_rate: 44100,
    channels: 2,
    created_at: `2026-12-29T12:00:0${number}Z`,
    provenance: {
      model_id: soundModel.id,
      kind: 'sound',
      prompt: `Bells, take ${number}.`,
      backend: 'cpu',
      seed: number,
      duration_seconds: 4
    }
  };
}
const takes = (page: Page) =>
  page.getByRole('article', { name: 'Candidate take', exact: true });

test('every take reaches its end beside an open finished one after a reload', async ({
  page
}) => {
  const candidates = [8, 7, 6, 5, 4, 3, 2].map((n) => take(n, 'queued'));
  candidates.push(take(1));
  await fixture(page, { candidates });
  await page.reload();
  await expect(takes(page)).toHaveCount(8);
  const finished = takes(page).filter({ hasText: 'Bells, take 1.' });
  await finished.getByRole('button', { name: 'Settings', exact: true }).click();
  await expect(
    finished.getByRole('textbox', { name: 'Name', exact: true })
  ).toBeVisible();
  const progress = page.getByRole('status').filter({ hasText: 'generating' });
  await expect(progress).toHaveText('7 generating or queued');
  await expect(
    page.getByRole('button', { name: 'Cancel remaining', exact: true })
  ).toBeVisible();

  candidates.splice(0, 7, ...[8, 7, 6, 5, 4, 3, 2].map((n) => take(n)));
  await expect(takes(page).getByText('ready', { exact: true })).toHaveCount(8);
  await expect(progress).toHaveCount(0);
  await expect(
    finished.getByRole('textbox', { name: 'Name', exact: true })
  ).toBeVisible();
});

test('a description and its takes stay when one is saved and the library is looked at', async ({
  page
}) => {
  const candidates: SoundCandidate[] = [];
  const f = await fixture(page, { candidates });
  await page.route('**/api/v1/sounds/generate', (route) => {
    candidates.push(take(3), take(2), take(1));
    return route.fulfill({
      status: 202,
      json: {
        candidate_id: 'take-1',
        job_id: 'job-1',
        status: 'ready',
        cache_hit: false,
        resolved_settings: { seed: 1 },
        candidates: [1, 2, 3].map((n) => ({
          candidate_id: `take-${n}`,
          job_id: `job-${n}`,
          status: 'ready',
          cache_hit: false,
          seed: n
        }))
      }
    });
  });
  const saved = {
    id: 'bells',
    name: 'Village bells',
    tags: [],
    revision: 1,
    archived: false,
    preferred_variant: take(2),
    created_at: '2026-12-29T12:00:00Z',
    updated_at: '2026-12-29T12:00:00Z'
  };
  await page.route('**/api/v1/sounds/save', (route) => {
    candidates[1] = { ...candidates[1], item_id: 'bells' };
    return route.fulfill({
      json: { item: saved, item_id: 'bells', reused: false }
    });
  });
  await page.route('**/api/v1/sounds?*', (route) =>
    route.fulfill({ json: { items: [saved], next_cursor: null } })
  );
  await page.route('**/api/v1/sounds/bells?*', (route) =>
    route.fulfill({
      json: { ...saved, variants: { items: [take(2)], next_cursor: null } }
    })
  );
  const description = page.getByLabel('Description', { exact: true });
  await description.fill('The bells of a village at noon.');
  await page.getByRole('button', { name: 'Generate', exact: true }).click();
  const progress = page.getByText('3 of 3 ready', { exact: true });
  await expect(progress).toBeVisible();

  const second = takes(page).filter({ hasText: 'Bells, take 2.' });
  await second.getByRole('button', { name: 'Save', exact: true }).click();
  await second
    .getByRole('textbox', { name: 'Name', exact: true })
    .fill('Village bells');
  await second
    .locator('form')
    .getByRole('button', { name: 'Save', exact: true })
    .click();
  await expect(
    page.getByText('“Village bells” is in the library.', { exact: true })
  ).toBeVisible();
  await expect(second.getByText('Saved', { exact: true })).toBeVisible();
  await expect(progress).toBeVisible();
  await expect(description).toHaveValue('The bells of a village at noon.');

  await page.getByRole('button', { name: 'Library', exact: true }).click();
  await expect(
    page.getByRole('heading', { name: 'Village bells', exact: true })
  ).toBeVisible();
  await expect(description).toBeHidden();

  // Another variant of it, and a change of mind.
  await page.getByRole('button', { name: 'Add a variant' }).click();
  await expect(page.getByText('New variant for Village bells.')).toBeVisible();
  await description.fill('Bells from further away.');
  const first = takes(page).filter({ hasText: 'Bells, take 1.' });
  await first.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(first).toContainText('Save as the preferred variant of');
  await page
    .getByRole('button', { name: 'Save as a new clip instead', exact: true })
    .click();
  await expect(
    first.getByRole('textbox', { name: 'Name', exact: true })
  ).toBeVisible();
  await expect(page.getByText('New variant for Village bells.')).toHaveCount(0);
  await expect(description).toHaveValue('Bells from further away.');
  expect(f.errors).toEqual([]);
});

test('the library says what it did not find and keeps a name that is being typed', async ({
  page
}) => {
  const f = await fixture(page);
  const item = {
    id: 'bells',
    name: 'Village bells',
    tags: ['noon'],
    revision: 1,
    archived: false,
    preferred_variant: take(1),
    created_at: '2026-12-29T12:00:00Z',
    updated_at: '2026-12-29T12:00:00Z'
  };
  await page.route('**/api/v1/sounds?*', (route) => {
    const asked = new URL(route.request().url()).searchParams;
    const found = !asked.get('query') && asked.get('archived') === 'false';
    return route.fulfill({
      json: { items: found ? [item] : [], next_cursor: null }
    });
  });
  await page.route('**/api/v1/sounds/bells{,?*}', (route) => {
    if (route.request().method() === 'PATCH') {
      item.revision += 1;
      item.preferred_variant = take(2);
      return route.fulfill({ json: item });
    }
    return route.fulfill({
      json: {
        ...item,
        variants: { items: [take(1), take(2)], next_cursor: null }
      }
    });
  });
  await page.getByRole('button', { name: 'Library', exact: true }).click();
  const find = page.getByRole('searchbox', { name: 'Find a sound' });
  await find.fill('kettle');
  await page.getByRole('button', { name: 'Search', exact: true }).click();
  await expect(
    page.getByText('No saved sound matches “kettle”.', { exact: true })
  ).toBeVisible();
  await find.fill('');
  await page.getByRole('checkbox', { name: 'Archived' }).check();
  await expect(
    page.getByText('Nothing is archived.', { exact: true })
  ).toBeVisible();
  await page.getByRole('checkbox', { name: 'Archived' }).uncheck();

  const row = page.getByRole('button', { name: /^Village bells/ });
  await row.click();
  const details = page.getByRole('region', { name: 'Sound or music details' });
  const heading = details.getByRole('heading', { name: 'Village bells' });
  await expect(heading).toBeFocused();
  const name = details.getByRole('textbox', { name: 'Name', exact: true });
  await name.fill('Village bells at noon');
  await details.getByRole('button', { name: 'Use by default' }).click();
  await expect(details.getByText('take 2.')).toBeVisible();
  await expect.poll(() => item.revision).toBe(2);
  await expect(
    details.getByRole('button', { name: 'Use by default' })
  ).toBeEnabled();
  await expect(name).toHaveValue('Village bells at noon');
  await details.getByRole('button', { name: 'Close sound details' }).click();
  await expect(row).toBeFocused();
  expect(f.errors).toEqual([]);
});

/** Two saved clips, one take to save, and a server that answers when asked to. */
async function savedClips(page: Page) {
  const candidates: SoundCandidate[] = [take(1)];
  const f = await fixture(page, { candidates });
  const clip = (id: string, name: string) => ({
    id,
    name,
    tags: [],
    revision: 1,
    archived: false,
    preferred_variant: take(2),
    created_at: '2026-12-29T12:00:00Z',
    updated_at: '2026-12-29T12:00:00Z'
  });
  const bells = clip('bells', 'Village bells');
  const kettle = clip('kettle', 'Kettle');
  const server = {
    saves: [] as Record<string, unknown>[],
    held: Promise.resolve(),
    refuse: false
  };
  await page.route('**/api/v1/sounds/save', async (route) => {
    server.saves.push(route.request().postDataJSON());
    await server.held;
    if (server.refuse) {
      server.refuse = false;
      bells.revision = 2;
      return route.fulfill({
        status: 409,
        json: {
          error: { code: 'revision_conflict', message: 'Changed elsewhere.' }
        }
      });
    }
    return route.fulfill({
      json: { item: bells, item_id: 'bells', reused: false }
    });
  });
  await page.route('**/api/v1/sounds?*', (route) =>
    route.fulfill({ json: { items: [bells, kettle], next_cursor: null } })
  );
  await page.route('**/api/v1/sounds/{bells,kettle}{,?*}', (route) => {
    const item = route.request().url().includes('kettle') ? kettle : bells;
    return route.fulfill({
      json: { ...item, variants: { items: [take(2)], next_cursor: null } }
    });
  });
  const library = page.getByRole('button', { name: 'Library', exact: true });
  const playground = page.getByRole('button', {
    name: 'Playground',
    exact: true
  });
  const row = takes(page).filter({ hasText: 'Bells, take 1.' });
  async function addVariant(name: string) {
    await library.click();
    await page
      .getByRole('button', { name: new RegExp(`^${name}`) })
      .first()
      .click();
    await page.getByRole('button', { name: 'Add a variant' }).click();
    // From here on the form has no field for a name.
    await expect(page.getByText(`New variant for ${name}.`)).toBeVisible();
  }
  async function save() {
    const submit = row
      .locator('form')
      .getByRole('button', { name: 'Save', exact: true });
    // The form may already be open, as it is after a variant was chosen.
    if (!(await submit.isVisible()))
      await row
        .getByRole('button', { name: 'Save', exact: true })
        .first()
        .click();
    // A new clip needs a name; a variant takes the one of its clip.
    const name = row.getByRole('textbox', { name: 'Name', exact: true });
    if (await name.isVisible()) await name.fill('Village bells');
    await submit.click();
  }
  return { f, server, library, playground, row, addVariant, save };
}

test('a variant chosen while a save is on its way stays chosen', async ({
  page
}) => {
  const s = await savedClips(page);
  let release = () => {};
  s.server.held = new Promise<void>((resolve) => (release = resolve));
  await s.addVariant('Village bells');
  await s.save();
  await s.addVariant('Kettle');
  release();
  await expect(
    page.getByText('“Village bells” is in the library.')
  ).toBeVisible();
  await expect(page.getByText('New variant for Kettle.')).toBeVisible();
});

test('a clip changed elsewhere can be saved onto at the second press', async ({
  page
}) => {
  const s = await savedClips(page);
  s.server.refuse = true;
  await s.addVariant('Village bells');
  await s.save();
  await expect(page.getByRole('alert')).toContainText('Changed elsewhere.');
  await s.row
    .locator('form')
    .getByRole('button', { name: 'Save', exact: true })
    .click();
  await expect(
    page.getByText('“Village bells” is in the library.')
  ).toBeVisible();
  expect(s.server.saves.map((item) => item.expected_revision)).toEqual([1, 2]);
});

test('a save that ends late leaves the clip open in the library as it is', async ({
  page
}) => {
  const s = await savedClips(page);
  let release = () => {};
  s.server.held = new Promise<void>((resolve) => (release = resolve));
  await s.save();
  await s.library.click();
  await page.getByRole('button', { name: /^Kettle/ }).click();
  const details = page.getByRole('region', { name: 'Sound or music details' });
  const name = details.getByRole('textbox', { name: 'Name', exact: true });
  await name.fill('Kettle, boiling');
  const answered = page.waitForResponse('**/api/v1/sounds/save');
  release();
  await answered;
  await s.playground.click();
  await expect(
    page.getByText('“Village bells” is in the library.')
  ).toBeVisible();
  await s.library.click();
  await expect(
    details.getByRole('heading', { name: 'Kettle', exact: true })
  ).toBeVisible();
});

test('the settings of the hidden playground do not open over the library on a narrow window', async ({
  page
}) => {
  const s = await savedClips(page);
  await s.library.click();
  await page.setViewportSize({ width: 800, height: 800 });
  await expect(page.locator('dialog:modal')).toHaveCount(0);
  await s.playground.click({ timeout: 5_000 });
  // Shown again, it opens as the dialog of a narrow window.
  await expect(page.locator('dialog:modal')).toHaveCount(1);
});

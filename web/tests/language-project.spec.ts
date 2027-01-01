import { expect, test } from '@playwright/test';
import { elsewhere, signIn } from './fixtures/language-project';

const unique = (name: string) => `${name} ${crypto.randomUUID().slice(0, 8)}`;

test('added languages are in the menu at once, and Enter in the search adds none', async ({
  page
}) => {
  const api = elsewhere(page, await signIn(page));
  const id = await api.captions(unique('Several languages'));
  const added: string[][] = [];
  page.on('request', (request) => {
    if (request.method() === 'POST' && request.url().endsWith('/branches'))
      added.push(
        request
          .postDataJSON()
          .targets.map(
            (target: { target_language: string }) => target.target_language
          )
      );
  });
  await page.goto(`/sessions/${id}/languages`);
  await page
    .getByRole('button', { name: 'Create multilingual project' })
    .click();
  await page.getByRole('checkbox', { name: 'German', exact: true }).check();
  await page.getByRole('checkbox', { name: 'French', exact: true }).check();
  const search = page.getByRole('searchbox', {
    name: 'Search target languages'
  });
  await search.fill('pol');
  await search.press('Enter');
  await page.getByRole('checkbox', { name: 'Polish', exact: true }).check();
  await page.getByRole('button', { name: 'Add languages' }).click();

  const menu = page.getByLabel('Project language', { exact: true });
  await expect(menu).toBeVisible();
  await expect(menu.getByRole('option')).toHaveText([
    /^English/,
    /^French/,
    /^German/,
    /^Polish/
  ]);
  await expect(page.getByLabel('Select Polish')).toBeVisible();
  expect(added).toEqual([['de', 'fr', 'pl']]);
});

test('an export begun in one browser is found and fetched in another', async ({
  page,
  browser,
  baseURL
}) => {
  const api = elsewhere(page, await signIn(page));
  const name = unique('Found again');
  const id = await api.captions(name);
  const project = await api.languages(id, name, ['de']);
  const [german] = project.branches;
  await api.post(
    `/sessions/${german.session_id}/subtitles/translation/review`,
    {
      expected_revision: 0,
      translation_of_artifact_id: german.source_checkpoint_artifact_id,
      segments: [
        { start_ms: 0, end_ms: 3000, text: 'Eine Quelle für alle.' },
        { start_ms: 4000, end_ms: 6000, text: 'Sie hat zwei Untertitel.' }
      ]
    }
  );
  await page.goto(`/sessions/${id}/languages`);
  await page.getByLabel('Select German').check();
  await page.getByRole('button', { name: 'Export selected' }).click();
  await page.getByRole('button', { name: 'Export one language' }).click();
  await expect(page.getByRole('heading', { name: 'Export: done' })).toBeVisible(
    { timeout: 30_000 }
  );
  // A look that was never started is there as well.
  await page.getByRole('button', { name: 'Translate selected' }).click();
  await expect(
    page.getByRole('heading', { name: 'Translation: not started yet' })
  ).toBeVisible();

  const other = await browser.newContext({ baseURL });
  try {
    const tab = await other.newPage();
    await signIn(tab);
    await tab.goto(`/sessions/${id}/languages`);
    const earlier = tab.getByRole('button', {
      name: /^Export one language · finished \d/
    });
    await expect(
      tab.getByRole('button', {
        name: 'Translate one language · not started yet'
      })
    ).toBeVisible();
    await earlier.focus();
    await tab.keyboard.press('Enter');
    const opened = tab.getByRole('heading', { name: 'Export: done' });
    await expect(opened).toBeFocused();
    await expect(earlier).toHaveCount(0);
    const download = tab.waitForEvent('download');
    await tab.getByRole('link', { name: 'Download completed output' }).click();
    const stream = await (await download).createReadStream();
    const parts: Buffer[] = [];
    for await (const part of stream) parts.push(part as Buffer);
    expect(Buffer.concat(parts).toString('utf8')).toContain(
      'Eine Quelle für alle.'
    );
  } finally {
    await other.close();
  }
});

test.describe('after a change made elsewhere that this tab did not hear of', () => {
  test.beforeEach(({ page }) =>
    page.route('**/api/v1/events?**', (route) => route.abort())
  );

  test('a language can be added at the second attempt', async ({ page }) => {
    const api = elsewhere(page, await signIn(page));
    const name = unique('Two at once');
    const id = await api.captions(name);
    const project = await api.languages(id, name, ['de']);
    await page.goto(`/sessions/${id}`);
    const languages = page.getByTestId('project-language-boundary');
    await languages.getByRole('button', { name: 'Add language' }).click();
    await languages
      .getByRole('checkbox', { name: 'French', exact: true })
      .check();
    await api.addLanguages(project, ['pl']);

    const add = languages.getByRole('button', {
      name: 'Add language',
      exact: true
    });
    await add.last().click();
    await expect(languages.getByRole('alert')).toBeVisible();
    await expect(add.last()).toBeEnabled();
    await add.last().click();
    await expect(
      page
        .getByLabel('Project language', { exact: true })
        .getByRole('option', { name: 'French' })
    ).toHaveCount(1);
  });

  test('a project can be renamed at the second attempt', async ({ page }) => {
    const api = elsewhere(page, await signIn(page));
    const id = await api.captions(unique('First name'));
    await page.goto(`/sessions/${id}`);
    await page.getByRole('button', { name: /^Rename project/ }).click();
    await api.rename(id, unique('Renamed elsewhere'));
    const mine = unique('My name');
    await page.getByLabel('Project name', { exact: true }).fill(mine);
    const save = page.getByRole('button', { name: 'Save project name' });
    await save.click();
    await expect(page.getByRole('main').getByRole('alert')).toBeVisible();
    await expect(save).toBeEnabled();
    await expect(page.getByLabel('Project name', { exact: true })).toHaveValue(
      mine
    );
    await save.click();
    await expect(page.getByRole('heading', { name: mine })).toBeVisible();
  });
});

test('an earlier source is made current after the project was renamed', async ({
  page
}) => {
  const api = elsewhere(page, await signIn(page));
  const id = await api.captions(unique('Two sources'));
  await api.upload(
    id,
    'second.srt',
    '1\n00:00:00,000 --> 00:00:02,000\nAnother file.\n'
  );
  await page.goto(`/sessions/${id}/sources`);
  await expect(
    page.getByRole('button', { name: 'Make current' }).first()
  ).toBeVisible();
  await page.getByRole('button', { name: /^Rename project/ }).click();
  const name = unique('Renamed here');
  await page.getByLabel('Project name', { exact: true }).fill(name);
  await page.getByRole('button', { name: 'Save project name' }).click();
  await expect(page.getByRole('heading', { name })).toBeVisible();

  await page.getByRole('button', { name: 'Make current' }).first().click();
  await expect(page.getByText(/is now the current .* source\./)).toBeVisible();

  // And the header knows of the change that this page has just made.
  await page.getByRole('button', { name: /^Rename project/ }).click();
  const last = unique('Renamed again');
  await page.getByLabel('Project name', { exact: true }).fill(last);
  await page.getByRole('button', { name: 'Save project name' }).click();
  await expect(page.getByRole('heading', { name: last })).toBeVisible();
});

test.describe('importing subtitles that somebody already has', () => {
  const srt = (...captions: [string, string, string][]) => ({
    name: 'subtitles.srt',
    mimeType: 'application/x-subrip',
    buffer: Buffer.from(
      captions
        .map(
          ([start, end, text], index) =>
            `${index + 1}\n00:00:${start} --> 00:00:${end}\n${text}\n`
        )
        .join('\n')
    )
  });
  const german = srt(
    ['00,000', '03,000', 'Eine Quelle für alle.'],
    ['08,500', '09,000', 'Das sagt niemand.']
  );

  test('a translation is shown against the source first and replaces nothing unsaid', async ({
    page
  }) => {
    const api = elsewhere(page, await signIn(page));
    const name = unique('Translated already');
    const id = await api.captions(name);
    const project = await api.languages(id, name, ['de', 'fr']);
    const [branch] = project.branches;
    const saved = async () =>
      (
        await api.get(`/sessions/${branch.session_id}/subtitles?rows=false`)
      ).stages.translation?.segments.map((cue: { text: string }) => cue.text);

    await page.goto(`/sessions/${id}/languages`);
    const row = page
      .locator('section')
      .filter({ has: page.getByLabel('Select German') });
    const open = row.getByRole('button', { name: 'Import subtitles…' });
    await open.click();
    const dialog = page.getByRole('dialog', { name: 'Import subtitles' });
    const put = dialog.getByRole('button', { name: 'Import', exact: true });
    await expect(put).toBeDisabled();
    await expect(
      dialog.getByLabel('the translation into German')
    ).toBeChecked();

    const file = dialog.getByLabel('Subtitle file');
    await file.setInputFiles({
      ...german,
      buffer: Buffer.from('1\n00:00:0x,000 --> 00:00:01,000\nEins\n')
    });
    await expect(dialog.getByRole('alert')).toContainText(
      'Caption 1 has no readable timing line.'
    );
    await expect(put).toBeDisabled();

    await file.setInputFiles(german);
    const told = dialog.getByRole('status');
    await expect(told).toContainText('2 captions.');
    await expect(told).toContainText(
      '1 caption of the file has no source text at its time: 2 (00:08.500).'
    );
    await expect(told).toContainText(
      '1 caption of the source text has no translation in the file: 2 (00:04.000).'
    );
    await expect(told).not.toContainText('replaces');
    expect(await saved()).toBeUndefined();
    await put.click();
    await expect(dialog).toHaveCount(0);
    await expect(open).toBeFocused();
    expect(await saved()).toEqual([
      'Eine Quelle für alle.',
      'Das sagt niemand.'
    ]);

    // Over a translation that is there, it says what will be replaced.
    await open.click();
    await file.setInputFiles(
      srt(
        ['00,000', '03,000', 'Eine Quelle.'],
        ['04,000', '06,000', 'Zwei Untertitel.']
      )
    );
    await expect(told).toContainText('All of them fit the source text.');
    await expect(told).toContainText(
      'This replaces the translation into German that is there now (2 captions).'
    );
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    expect(await saved()).toHaveLength(2);
    expect((await saved())[0]).toBe('Eine Quelle für alle.');
  });

  test('the source text of one language is replaced, and the others keep theirs', async ({
    page
  }) => {
    const api = elsewhere(page, await signIn(page));
    const name = unique('Better source');
    const id = await api.captions(name);
    const project = await api.languages(id, name, ['de', 'fr']);
    const source = async (index: number) =>
      (
        await api.get(
          `/sessions/${project.branches[index].session_id}/subtitles?stage=transcription&rows=false`
        )
      ).stages.transcription.segments.map(
        (cue: { text: string; speaker: string }) => [cue.speaker, cue.text]
      );
    const untouched = await source(1);

    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`/sessions/${id}/languages`);
    await page
      .locator('section')
      .filter({ has: page.getByLabel('Select German') })
      .getByRole('button', { name: 'Import subtitles…' })
      .click();
    const dialog = page.getByRole('dialog', { name: 'Import subtitles' });
    await dialog
      .getByLabel('Subtitle file')
      .setInputFiles(srt(['00,000', '03,000', '[Ana]: One source for all.']));
    await dialog.getByLabel('the source text').check();
    await expect(dialog.getByRole('status')).toContainText(
      'This replaces the source text of German that is there now (2 captions). Other languages keep theirs.'
    );
    await dialog.getByRole('button', { name: 'Import', exact: true }).click();
    await expect(dialog).toHaveCount(0);
    expect(await source(0)).toEqual([['Ana', 'One source for all.']]);
    expect(await source(1)).toEqual(untouched);
  });
});

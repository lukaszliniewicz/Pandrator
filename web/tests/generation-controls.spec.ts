import { expect, test, type Page } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

async function setup(page: Page, annotationWorkspace = false) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.locator('.app-shell')).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  const csrf = (await (await page.request.get('/api/v1/auth/status')).json())
    .csrf_token;
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': csrf },
    data: {
      interface_mode: 'advanced',
      name: `Cast test ${crypto.randomUUID()}`,
      workflow_kind: 'audiobook'
    }
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const sid = (await created.json()).id;
  const revision = 'accepted-dialogue';
  await page.route(
    `**/api/v1/sessions/${sid}/generation-plan/status*`,
    (route) =>
      route.fulfill({
        json: {
          session_id: sid,
          session_revision: 1,
          items: [
            {
              id: revision,
              revision_number: 1,
              summary: 'Accepted dialogue',
              origin: 'manual',
              reviewed: true,
              compatible: true,
              segment_count: 2,
              active_segment_count: 2,
              reusable_segment_count: 0,
              stale_segment_count: 2,
              source_artifact_id: null
            }
          ],
          selected_revision_id: revision,
          latest_revision_id: revision,
          content_signature: 'test',
          can_prepare: false,
          can_generate: false,
          current_input: null,
          blocked_reason: null,
          warning: null
        }
      })
  );
  const capability = {
    model: 'gemini-2.5-flash-tts',
    instructions: 'inline',
    semantic_context: 'prompt',
    status: 'documented'
  };
  let exists = false,
    version = 1,
    status = 'draft',
    writes = 0;
  const units = [
    {
      id: 'block-1',
      ordinal: 0,
      text: 'He said, “Bah!” Then left.',
      spoken_text: 'He said, “Bah!” Then left.',
      annotation: {
        decision: 'steer',
        delivery: { emotion: 'reserved' },
        locked: false
      },
      speech_xml:
        '<segment id="block-1"><em>reserved</em>He said, <dialogue><speaker g="male">“Bah!”</speaker></dialogue> Then left.</segment>'
    },
    {
      id: 'block-2',
      ordinal: 1,
      text: 'The night was cold.',
      spoken_text: 'The night was cold.',
      annotation: { decision: 'none', delivery: {}, locked: false },
      speech_xml: '<segment id="block-2">The night was cold.</segment>'
    }
  ];
  const plan = () => ({
    id: 'directions-1',
    plan_revision_id: revision,
    status,
    version,
    total: 2,
    filtered_total: 2,
    analysed_count: 2,
    steered_count: 1,
    locked_count: 0,
    stale: false,
    settings: {
      workflow_kind: 'audiobook',
      mode: 'manual',
      annotation_format: 'xml'
    },
    items: units
  });
  await page.route(
    `**/api/v1/sessions/${sid}/performance-plans**`,
    async (route) => {
      const request = route.request(),
        suffix = new URL(request.url()).pathname.split('/performance-plans')[1];
      if (request.method() === 'GET')
        return route.fulfill({
          json: suffix
            ? plan()
            : { items: exists ? [plan()] : [], capabilities: capability }
        });
      const body = request.postDataJSON();
      if (!suffix) {
        exists = true;
        expect(body.annotation_format).toBe('xml');
        return route.fulfill({ status: 201, json: plan() });
      }
      if (request.method() === 'PATCH') {
        expect(body.expected_version).toBe(version);
        const unit = units.find(
          (item) => item.id === body.items[0].segment_id
        )!;
        unit.speech_xml = body.items[0].speech_xml;
        writes++;
        version++;
        return route.fulfill({
          json: { id: 'directions-1', version, updated: 1 }
        });
      }
      if (suffix.endsWith('/preview'))
        return route.fulfill({
          json: {
            transcript: units[0].text,
            input: 'Natural narration.',
            instructions: '',
            report: [
              {
                status: 'approximated',
                control: 'emotion',
                message: 'Emotion is interpreted by the model.'
              }
            ],
            capabilities: capability,
            parts: [
              {
                text: units[0].text,
                voice: 'Kore',
                voice_source: 'narrator',
                fallback: false
              }
            ]
          }
        });
      if (suffix.endsWith('/adopt')) {
        status = 'adopted';
        version++;
        return route.fulfill({ json: plan() });
      }
      throw new Error(`Unexpected request ${suffix}`);
    }
  );
  await page.goto(`/sessions/${sid}`);
  const panel = page.getByRole('region', {
    name: 'Annotation workspace',
    exact: true
  });
  if (annotationWorkspace) {
    await page
      .getByRole('region', { name: 'Speech plan', exact: true })
      .getByRole('link', { name: 'Speakers & delivery', exact: true })
      .click();
    await panel
      .getByRole('button', { name: 'Create manual draft', exact: true })
      .click();
    await expect(panel.getByLabel('Block delivery direction')).toBeVisible();
    await panel
      .locator('summary')
      .filter({ hasText: /^Generation defaults/ })
      .click();
  }
  return { panel, writes: () => writes, sid, csrf };
}

test('one XML draft survives refresh, view changes, navigation and save; preview becomes stale', async ({
  page
}) => {
  const errors: string[] = [];
  page.on('pageerror', (error) => errors.push(error.message));
  const { panel, writes } = await setup(page, true);
  await expect(panel.getByLabel('Emotion', { exact: true })).toHaveValue(
    'reserved'
  );
  await panel
    .getByLabel('Block delivery direction')
    .fill('Quietly, with restraint.');
  await panel
    .getByRole('textbox', { name: 'General speech direction', exact: true })
    .fill('Warm, steady narration.');
  await panel.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(panel.getByLabel('Block delivery direction')).toHaveValue(
    'Quietly, with restraint.'
  );
  await expect(
    panel.getByRole('textbox', {
      name: 'General speech direction',
      exact: true
    })
  ).toHaveValue('Warm, steady narration.');
  await panel
    .locator('summary')
    .filter({ hasText: /^XML annotation/ })
    .click();
  const xml = panel.getByLabel('XML annotation', { exact: true });
  await expect(xml).toHaveValue(/<ins>Quietly, with restraint.<\/ins>/);
  await xml.fill(
    (await xml.inputValue()).replace('<em>reserved</em>', '<em>happy</em>')
  );
  await expect(panel.getByLabel('Emotion', { exact: true })).toHaveValue(
    'happy'
  );
  await panel
    .getByRole('button', { name: 'Preview model request', exact: true })
    .click();
  await expect(
    panel.getByRole('region', { name: 'Compiled model request' })
  ).toContainText('no audio generated');
  await panel.getByLabel('Emotion', { exact: true }).fill('curious');
  await expect(
    panel.getByRole('region', { name: 'Compiled model request' })
  ).toContainText('out of date');
  await panel
    .getByRole('navigation', { name: 'Speech blocks' })
    .getByRole('button')
    .nth(1)
    .click();
  await expect(
    page.getByRole('dialog', { name: 'Save this block before leaving?' })
  ).toBeVisible();
  await page.getByRole('button', { name: 'Stay here', exact: true }).click();
  await panel
    .getByRole('button', { name: 'Save block annotations', exact: true })
    .click();
  expect(writes()).toBe(1);
  await expect(
    panel.getByLabel('Accepted spoken text', { exact: false })
  ).toHaveValue('He said, “Bah!” Then left.');
  await panel
    .getByRole('button', { name: 'Clear block directions', exact: true })
    .click();
  await expect(panel.getByLabel('Emotion', { exact: true })).toHaveValue('');
  // Saving retains the selected block; reopen the advanced view after the reload.
  if (!(await xml.isVisible()))
    await panel
      .locator('summary')
      .filter({ hasText: /^XML annotation/ })
      .click();
  await expect(xml).toHaveValue(/<dialogue><speaker g="male">/);
  await expect(
    panel.getByRole('textbox', {
      name: 'General speech direction',
      exact: true
    })
  ).toHaveValue('Warm, steady narration.');
  expect(errors).toEqual([]);
  await page.screenshot({
    path: test.info().outputPath('pandrator-generation-controls-desktop.png'),
    fullPage: false
  });
});

test('recognition settings and managed voice categories are editable without generation', async ({
  page
}) => {
  test.setTimeout(60_000);
  const { csrf, sid } = await setup(page);
  const stage = page.locator('article').filter({
    has: page.getByRole('heading', {
      name: 'Optimize text for speech',
      exact: true
    })
  });
  await stage.getByRole('button', { name: 'Timing & settings' }).click();
  const dialog = page.getByRole('dialog', { name: 'Optimize text for speech' });
  await expect(
    dialog.getByRole('combobox', { name: 'Annotation level' })
  ).toHaveValue('off');
  await expect(
    dialog
      .getByRole('combobox', { name: 'Annotation level' })
      .getByRole('option', { name: /Dialogue/ })
  ).toHaveAttribute('value', 'dialogue');
  await page.getByRole('button', { name: 'Close stage settings' }).click();
  const textUrl = `/api/v1/sessions/${sid}/settings/text`;
  const textSettings = await (await page.request.get(textUrl)).json();
  const legacy = await page.request.put(textUrl, {
    headers: { 'X-CSRF-Token': csrf, 'If-Match': `"${textSettings.revision}"` },
    data: {
      value: {
        ...textSettings.override,
        llm_tts_annotation_mode: 'speakers',
        llm_tts_annotation_only: false,
        llm_tts_document_optimization: true
      }
    }
  });
  expect(legacy.ok(), await legacy.text()).toBeTruthy();
  await page.reload();
  await stage.getByRole('button', { name: 'Timing & settings' }).click();
  await dialog
    .getByRole('combobox', { name: 'Annotation level' })
    .selectOption('speakers');
  await expect(
    dialog.getByRole('checkbox', { name: /Annotate only/ })
  ).toBeVisible();
  await dialog.getByRole('checkbox', { name: /Annotate only/ }).check();
  await expect(
    dialog.getByRole('radio', { name: /During plan preparation/ })
  ).toBeDisabled();
  await dialog
    .getByRole('group', { name: 'Dialogue and character recognition' })
    .scrollIntoViewIfNeeded();
  await page.screenshot({
    path: test.info().outputPath('pandrator-speech-optimization-settings.png')
  });
  await page.getByRole('button', { name: 'Close stage settings' }).click();

  const referenceName = `Character reference ${crypto.randomUUID().slice(0, 8)}`;
  const created = await page.request.post('/api/v1/voices', {
    headers: { 'X-CSRF-Token': csrf },
    data: { name: referenceName, voice_category: 'unspecified' }
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const voice = await created.json();
  await page.goto('/voices');
  await page.getByLabel('Search voices').fill(referenceName);
  await page.getByRole('button', { name: referenceName, exact: true }).click();
  await page.getByRole('button', { name: 'Edit profile', exact: true }).click();
  await page
    .getByRole('combobox', { name: 'Voice presentation', exact: true })
    .selectOption('androgynous');
  await page.screenshot({
    path: test.info().outputPath('pandrator-voice-category.png')
  });
  const saved = page.waitForResponse(
    (response) =>
      new URL(response.url()).pathname === `/api/v1/voices/${voice.id}` &&
      response.request().method() === 'PATCH'
  );
  await page.getByRole('button', { name: 'Save profile', exact: true }).click();
  expect((await saved).ok()).toBeTruthy();
  const catalogue = await (await page.request.get('/api/v1/voices')).json();
  expect(
    catalogue.items.find((item: { id: string }) => item.id === voice.id)
      .voice_category
  ).toBe('androgynous');
});

async function openAudiobookCast(page: Page) {
  const card = page.getByRole('region', { name: 'Voices', exact: true });
  await card.getByRole('radio', { name: /Multiple voices/ }).check();
  const cast = card.getByTestId('cast-disclosure');
  await expect(cast).toHaveJSProperty('open', true);
  await expect(
    cast.getByRole('button', { name: 'Add speaker', exact: true })
  ).toBeVisible();
  return card;
}

test('catalog selection retains an unprepared reference as an unsaved cast draft', async ({
  page
}) => {
  const { sid, csrf } = await setup(page);
  const original = await (
    await page.request.get(`/api/v1/sessions/${sid}/generation-controls`)
  ).json();
  const panel = await openAudiobookCast(page);
  const name = `Cast reference ${crypto.randomUUID()}`;
  const created = await page.request.post('/api/v1/voices', {
    headers: { 'X-CSRF-Token': csrf },
    data: { name, language: 'en' }
  });
  expect(created.ok()).toBeTruthy();
  await panel.getByRole('button', { name: 'Add speaker', exact: true }).click();
  const character = panel.locator('article');
  await character.getByLabel('Speaker name', { exact: true }).fill('Scrooge');
  await character
    .getByRole('button', { name: 'Choose Voice for Scrooge', exact: true })
    .click();
  const library = page.getByRole('dialog', {
    name: 'Choose Voice for Scrooge',
    exact: true
  });
  await library.getByLabel('Search voices').fill(name);
  await expect(
    library.getByRole('button', { name, exact: true })
  ).toBeVisible();
  const voiceCard = library.locator('article').filter({
    has: page.getByRole('button', { name, exact: true })
  });
  await voiceCard
    .getByRole('button', { name: 'Use voice', exact: true })
    .click();
  await expect(library).toBeHidden();
  await expect(character.locator('p').filter({ hasText: name })).toBeVisible();
  await panel
    .getByRole('button', { name: 'Save characters and cast', exact: true })
    .click();
  await expect(
    panel
      .getByRole('alert')
      .filter({
        hasText: `Publish or link '${name}' to audio_cpp before casting it.`
      })
      .first()
  ).toBeVisible();
  const saved = await (
    await page.request.get(`/api/v1/sessions/${sid}/generation-controls`)
  ).json();
  expect(saved).toEqual(original);
  await expect(character.locator('p').filter({ hasText: name })).toBeVisible();
  await expect(
    panel.getByText('Unsaved character or cast changes')
  ).toBeVisible();
});

test('character dictionary and cast remain usable on mobile without synthesis', async ({
  page
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const errors: string[] = [];
  page.on('pageerror', (error) => errors.push(error.message));
  const { sid } = await setup(page);
  const panel = await openAudiobookCast(page);
  await panel.getByRole('button', { name: 'Add speaker', exact: true }).click();
  const character = panel.locator('article');
  await character.getByLabel('Speaker name', { exact: true }).fill('Scrooge');
  await character
    .getByRole('combobox', { name: /^Voice presentation/ })
    .selectOption('male');
  await character
    .getByLabel('Aliases', { exact: false })
    .fill('Ebenezer, Mr Scrooge');
  await character
    .getByLabel('Identity notes')
    .fill('Same character throughout the book.');
  await character.getByText('Manual voice settings', { exact: true }).click();
  await character
    .getByLabel('Provider voice ID', { exact: true })
    .fill('Charon');
  await panel
    .getByRole('button', { name: 'Save characters and cast', exact: true })
    .click();
  await expect(
    panel.getByText('Characters and cast saved.', { exact: false })
  ).toBeVisible();
  const saved = await (
    await page.request.get(`/api/v1/sessions/${sid}/generation-controls`)
  ).json();
  expect(saved.characters[0].voice_category).toBe('male');
  expect(saved.cast.characters[saved.characters[0].id].voice).toBe('Charon');
  const fieldWidth = await character
    .getByLabel('Speaker name', { exact: true })
    .evaluate((node) => node.getBoundingClientRect().width);
  expect(fieldWidth).toBeGreaterThan(290);
  await character.scrollIntoViewIfNeeded();
  const header = page.locator('.mobile-app-header');
  await expect(header).toBeVisible();
  expect((await header.boundingBox())?.y).toBe(0);
  await expect(
    header.getByRole('combobox', { name: 'Project section' })
  ).toHaveValue(`/sessions/${sid}`);
  await page
    .getByRole('button', { name: 'Open navigation', exact: true })
    .click();
  await expect(
    page.getByRole('dialog', { name: 'Main navigation' })
  ).toBeVisible();
  const drawerBox = await page
    .getByRole('dialog', { name: 'Main navigation' })
    .boundingBox();
  expect(drawerBox?.width).toBeLessThan(390);
  await expect
    .poll(
      async () =>
        (
          await page
            .getByRole('dialog', { name: 'Main navigation' })
            .boundingBox()
        )?.x
    )
    .toBe(0);
  await page.screenshot({
    path: test.info().outputPath('pandrator-mobile-navigation.png')
  });
  await page.keyboard.press('Escape');
  await expect(
    page.getByRole('button', { name: 'Open navigation', exact: true })
  ).toBeFocused();
  await expect
    .poll(() =>
      page.evaluate(
        () => document.documentElement.scrollWidth <= window.innerWidth
      )
    )
    .toBe(true);
  expect(errors).toEqual([]);
  const accessibility = await new AxeBuilder({ page })
    .include('[aria-label="Speech plan"]')
    .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
    .analyze();
  expect(
    accessibility.violations.filter((issue) =>
      ['serious', 'critical'].includes(issue.impact ?? '')
    )
  ).toEqual([]);
  await page.screenshot({
    path: test.info().outputPath('pandrator-generation-controls-mobile.png'),
    fullPage: false
  });
  await character.screenshot({
    path: test.info().outputPath('pandrator-character-editor-mobile.png')
  });
  await page.setViewportSize({ width: 320, height: 740 });
  await expect
    .poll(() =>
      page.evaluate(
        () => document.documentElement.scrollWidth <= window.innerWidth
      )
    )
    .toBe(true);
  await page.screenshot({
    path: test.info().outputPath('pandrator-generation-controls-narrow.png')
  });
  await character.getByLabel('Identity notes').fill('An unsaved change.');
  await page.getByRole('button', { name: /^simple$/i, exact: true }).click();
  await expect(
    page
      .getByRole('alert')
      .filter({ hasText: 'Finish or close the open editor' })
  ).toBeVisible();
  await expect(character.getByLabel('Identity notes')).toHaveValue(
    'An unsaved change.'
  );
  await header
    .getByRole('combobox', { name: 'Project section' })
    .selectOption(`/sessions/${sid}/text`);
  const guard = page.getByRole('dialog', {
    name: 'Keep your cast changes?'
  });
  await expect(guard).toBeVisible();
  await guard
    .getByRole('button', { name: 'Keep editing', exact: true })
    .click();
  await expect(page).toHaveURL(`/sessions/${sid}`);
  await expect(
    header.getByRole('combobox', { name: 'Project section' })
  ).toHaveValue(`/sessions/${sid}`);
  await expect(character.getByLabel('Identity notes')).toHaveValue(
    'An unsaved change.'
  );
  await header
    .getByRole('combobox', { name: 'Project section' })
    .selectOption(`/sessions/${sid}/text`);
  await guard.getByRole('button', { name: 'Discard', exact: true }).click();
  await expect(page).toHaveURL(`/sessions/${sid}/text`);
  const unchanged = await (
    await page.request.get(`/api/v1/sessions/${sid}/generation-controls`)
  ).json();
  expect(unchanged.characters[0].notes).toBe(
    'Same character throughout the book.'
  );
});

test('leaving a section can save character, direction and generation-default drafts together', async ({
  page
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const { panel, sid, writes } = await setup(page, true);
  const cast = panel.getByTestId('cast-disclosure');
  await cast.locator('summary').first().click();
  await cast.getByRole('button', { name: 'Add speaker', exact: true }).click();
  await cast
    .locator('article')
    .getByLabel('Speaker name', { exact: true })
    .fill('Alice');
  await panel
    .getByRole('textbox', { name: 'General speech direction', exact: true })
    .fill('Read with warmth.');
  await panel
    .getByLabel('Block delivery direction', { exact: true })
    .fill('A quiet aside.');
  await page
    .getByRole('combobox', { name: 'Project section' })
    .selectOption(`/sessions/${sid}/text`);
  const guard = page.getByRole('dialog', {
    name: 'Save your changes before leaving?'
  });
  await expect(guard).toBeVisible();
  expect((await guard.boundingBox())?.height).toBeLessThan(500);
  await page.screenshot({
    path: test.info().outputPath('pandrator-unsaved-controls-mobile.png')
  });
  await guard
    .getByRole('button', { name: 'Save and continue', exact: true })
    .click();
  await expect(page).toHaveURL(`/sessions/${sid}/text`);
  expect(writes()).toBe(1);
  const controls = await (
    await page.request.get(`/api/v1/sessions/${sid}/generation-controls`)
  ).json();
  expect(controls.characters[0].display_name).toBe('Alice');
  const settings = await (
    await page.request.get(`/api/v1/sessions/${sid}/settings/tts`)
  ).json();
  expect(settings.effective.generation_prompt).toBe('Read with warmth.');
});

async function newRecording(page: Page, service: string) {
  const { sid } = await setup(page);
  // An audio.cpp at an address of the person's own is listed beside the managed one.
  if (service !== 'audio_cpp')
    await page.route('**/api/v1/services/tts**', async (route) => {
      const response = await route.fetch();
      const catalogue = await response.json();
      catalogue.services.push({
        ...catalogue.services.find(
          (item: { id: string }) => item.id === 'audio_cpp'
        ),
        id: service,
        name: 'My own server',
        adapter: 'audio_cpp'
      });
      await route.fulfill({ response, json: catalogue });
    });
  const slot = (id: string) => `cast:${JSON.stringify(['characters', id])}`;
  const speakers = ['Scrooge', 'Marley'].map((display_name) => ({
    id: display_name.toLowerCase(),
    display_name,
    aliases: [],
    voice_category: 'unspecified',
    notes: '',
    locked: false,
    status: 'accepted',
    origin: 'manual'
  }));
  const voice = { voice_id: 'voice-1', voice: 'Old friend' };
  const state = { revision: 3, newer: speakers.map(({ id }) => slot(id)) };
  const writes: Record<string, unknown>[] = [];
  const controls = () => ({
    revision: state.revision,
    characters: speakers,
    cast: {
      narrator: null,
      categories: {},
      characters: { scrooge: voice, marley: voice },
      source_speakers: {}
    },
    retained_cast: Object.fromEntries(
      speakers.map(({ id }) => [slot(id), { model: 'cloning-model' }])
    ),
    newer_recordings: state.newer
  });
  await page.route(
    `**/api/v1/sessions/${sid}/generation-controls{,?*}`,
    (route) => {
      if (route.request().method() === 'PUT') {
        const body = route.request().postDataJSON();
        writes.push(body);
        state.revision += 1;
        state.newer = state.newer.filter(
          (item) => !body.refresh_voices.includes(item)
        );
      }
      return route.fulfill({ json: controls() });
    }
  );
  const setupPath = `/api/v1/sessions/${sid}/voice-setup`;
  const voices = await (await page.request.get(setupPath)).json();
  await page.route(`**${setupPath}`, (route) =>
    route.fulfill({
      json: {
        ...voices,
        mode: 'multi_voice',
        tts: { ...voices.tts, service, model: 'cloning-model' }
      }
    })
  );
  await page.route('**/generation-recast/preview', (route) =>
    route.fulfill({
      json: {
        speech_plan_revision_id: 'plan',
        controls_revision: state.revision,
        selection_hash: 'selection',
        settings_summary: { service, model: 'cloning-model' },
        selectors: speakers.map(({ id, display_name }, index) => ({
          key: `character:${id}`,
          label: display_name,
          affected_count: 7 + index,
          changed_count: 0,
          missing_count: 2,
          unverified_count: 0,
          overridden_count: 0
        })),
        selected_keys: [],
        generate_count: 0,
        keep_count: 0,
        missing_count: 0,
        shared_segment_count: 0,
        blocked_reason: null
      }
    })
  );
  await page.reload();
  const panel = page.getByRole('region', { name: 'Voices', exact: true });
  const card = (name: string) =>
    panel.locator('article').filter({
      has: page.getByRole('heading', { name, exact: true })
    });
  const offer = { name: 'Use the new recording of this voice', exact: true };
  await expect(card('Marley').getByRole('button', offer)).toBeVisible();
  return { panel, card, offer, writes, slot };
}

for (const service of ['audio_cpp', 'external-speech'])
  test(`a new recording of a voice is offered with the service ${service}`, async ({
    page
  }) => {
    await newRecording(page, service);
  });

test('a new recording of a voice is taken up for one speaker, who learns what it changes', async ({
  page
}) => {
  const { panel, card, offer, writes, slot } = await newRecording(
    page,
    'audio_cpp'
  );

  // What is being typed stays, and is not saved along with the recording.
  await card('Marley')
    .getByLabel('Speaker name', { exact: true })
    .fill('Jacob Marley');
  await card('Scrooge').getByRole('button', offer).click();
  const question = page.getByRole('alertdialog', {
    name: 'Use the new recording of this voice?'
  });
  await expect(question).toContainText(
    '5 recorded passages will be marked as changed.'
  );
  await question.getByRole('button', { name: 'Cancel' }).click();
  expect(writes).toEqual([]);

  await card('Scrooge').getByRole('button', offer).click();
  await question
    .getByRole('button', { name: 'Use the new recording', exact: true })
    .click();
  await expect(question).toBeHidden();
  await expect(
    card('Scrooge').getByText('The project now uses the new recording.')
  ).toBeFocused();
  await expect(card('Scrooge').getByRole('button', offer)).toHaveCount(0);
  await expect(card('Jacob Marley').getByRole('button', offer)).toBeVisible();
  expect(writes).toEqual([
    { expected_revision: 3, refresh_voices: [slot('scrooge')] }
  ]);
  await expect(
    panel.getByText('Unsaved character or cast changes')
  ).toBeVisible();
});

test('a typed voice for a new source label keeps the label until it is done', async ({
  page
}) => {
  await setup(page);
  const panel = await openAudiobookCast(page);
  await panel.getByText('Source speaker assignments', { exact: true }).click();
  const label = panel.getByLabel('Source speaker label', { exact: true });
  await label.fill('SPEAKER_07');
  await panel
    .getByText('Manual voice settings', { exact: true })
    .last()
    .click();
  const voice = panel.getByLabel('Provider voice ID', { exact: true }).last();
  await voice.pressSequentially('Charon');
  await expect(label).toHaveValue('SPEAKER_07');
  await expect(voice).toBeFocused();
  await expect(voice).toHaveValue('Charon');
  await voice.press('Tab');
  await expect(
    panel.getByText('Source speaker SPEAKER_07', { exact: true })
  ).toBeVisible();
  await expect(label).toHaveValue('');

  // Emptied to be typed anew, the assignment and its field are still there.
  const assigned = panel
    .getByLabel('Provider voice ID', { exact: true })
    .and(panel.locator(':focus'));
  const fields = panel.getByLabel('Provider voice ID', { exact: true });
  const given = fields.nth((await fields.count()) - 2);
  await expect(given).toHaveValue('Charon');
  await panel
    .getByText('Manual voice settings', { exact: true })
    .nth(-2)
    .click();
  await given.click();
  await given.press('ControlOrMeta+a');
  await page.keyboard.press('Backspace');
  await page.keyboard.type('Kore');
  await expect(assigned).toHaveValue('Kore');
  await expect(
    panel.getByText('Source speaker SPEAKER_07', { exact: true })
  ).toBeVisible();
});

test('a voice typed by hand is unsaved work before the field is left', async ({
  page
}) => {
  await setup(page);
  const panel = await openAudiobookCast(page);
  await panel
    .getByText('Manual voice settings', { exact: true })
    .first()
    .click();
  const voice = panel.getByLabel('Provider voice ID', { exact: true }).first();
  await voice.pressSequentially('Charon');
  await expect(voice).toBeFocused();
  await expect(
    panel.getByText('Unsaved character or cast changes')
  ).toBeVisible();
});

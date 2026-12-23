import { expect, test, type Page } from '@playwright/test';

import { openVoicePage } from './helpers/voice-page';

// A linked audio.cpp voice is shared by every audio.cpp model, but only some
// of them refuse it without a reviewed transcript. Which ones comes from the
// server's own catalogue, so these tests keep its real model rows.
const BREEZE = 'breeze_tts_2_q8_0';
const QWEN = 'qwen3_tts_1_7b_base_q8_0';
const VOICE = {
  id: 'maren-voice',
  name: 'Maren',
  registration: 'maren-linked'
};

async function fixture(page: Page, chosen: string = VOICE.registration) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': auth.csrf_token },
    data: {
      interface_mode: 'advanced',
      name: `Transcript hint ${crypto.randomUUID()}`,
      workflow_kind: 'audiobook'
    }
  });
  expect(created.ok()).toBeTruthy();
  const id = (await created.json()).id as string;
  const state = { reviewed: false };

  // Read the real settings and catalogue once: a request still open when a
  // test ends would fail it.
  const settingsUrl = `/api/v1/sessions/${id}/settings/tts`;
  const settings = await (await page.request.get(settingsUrl)).json();
  const catalogue = await (
    await page.request.get(`/api/v1/services/tts?session_id=${id}&view=compact`)
  ).json();
  const selected = {
    service: 'audio_cpp',
    tts_service: 'audio_cpp',
    model: BREEZE,
    xtts_model: BREEZE,
    voice: chosen,
    speaker: chosen
  };
  await page.route(`**${settingsUrl}`, (route) =>
    route.request().method() === 'GET'
      ? route.fulfill({
          json: {
            ...settings,
            effective: { ...settings.effective, ...selected, language: 'en' },
            override: { ...settings.override, ...selected }
          }
        })
      : route.continue()
  );
  // The cast reads the project's voice here. Left alone it would follow the
  // workspace default, which other tests on this server may have changed.
  await page.route(`**/api/v1/sessions/${id}/voice-setup`, async (route) => {
    const response = await route.fetch();
    const setup = await response.json();
    await route.fulfill({
      response,
      json: {
        ...setup,
        tts: {
          ...setup.tts,
          service: selected.service,
          model: selected.model,
          voice: selected.voice
        }
      }
    });
  });
  await page.route('**/api/v1/services/tts?*', (route) =>
    route.fulfill({
      json: {
        ...catalogue,
        services: catalogue.services.map((service: { id: string }) =>
          service.id === 'audio_cpp'
            ? {
                ...service,
                available: true,
                online: true,
                models: [BREEZE, QWEN],
                default_model: BREEZE
              }
            : service
        )
      }
    })
  );
  await page.route('**/api/v1/voices{,?*}', (route) =>
    route.fulfill({
      json: {
        items: [
          {
            id: VOICE.id,
            name: VOICE.name,
            language: 'en',
            revision: 1,
            available_sample_count: 1,
            preferred_sample_transcript_reviewed: state.reviewed,
            metadata_json: {
              providers: chosen
                ? {
                    audio_cpp: {
                      status: 'ready',
                      voice_id: VOICE.registration,
                      resource_kind: 'linked_reference'
                    }
                  }
                : {}
            }
          }
        ]
      }
    })
  );
  await page.route('**/api/v1/voice-catalog?*', (route) =>
    route.fulfill({
      json: {
        items: [
          {
            key: `managed:${VOICE.id}`,
            reference: { kind: 'managed', voice_id: VOICE.id },
            kind: 'managed',
            id: VOICE.id,
            name: VOICE.name,
            description: '',
            voice_category: 'female',
            profile: {
              schema_version: 1,
              textures: [],
              delivery_presets: [],
              use_cases: [],
              languages: [],
              tags: [],
              evidence: {}
            },
            revision: 1,
            origin: 'imported',
            collections: [],
            sample_count: 1,
            preview_artifact_id: null,
            compatibility: [
              {
                service_id: 'audio_cpp',
                model: BREEZE,
                status: state.reviewed ? 'ready' : 'needs_transcript',
                ready: state.reviewed,
                prepared: state.reviewed,
                service_available: true,
                voice: VOICE.registration,
                supported_languages: ['en'],
                modes: { cloning: true, design: false }
              }
            ]
          }
        ],
        total: 1,
        next_cursor: null
      }
    })
  );
  return { id, state };
}

async function openSpeechSettings(page: Page, id: string) {
  await page.goto(`/sessions/${id}`);
  await page
    .getByRole('heading', { name: 'Generate audio', exact: true })
    .locator('xpath=ancestor::article')
    .getByRole('button', { name: 'Settings' })
    .click();
  const dialog = page.getByRole('dialog').first();
  await expect(dialog).toHaveAttribute('aria-busy', 'false');
  await dialog.locator('summary').filter({ hasText: 'Voice ·' }).click();
  return {
    dialog,
    warning: dialog.getByRole('alert').filter({
      hasText: `“${VOICE.name}” has no reviewed transcript`
    }),
    row: dialog.locator('article').filter({ hasText: VOICE.name })
  };
}

test('speech settings warn about the chosen voice until its transcript is reviewed', async ({
  page
}, info) => {
  const { id, state } = await fixture(page);
  const { dialog, warning, row } = await openSpeechSettings(page, id);
  await expect(warning).toBeVisible();
  await expect(
    dialog.getByText('only accepts a voice with a reviewed transcript')
  ).toBeVisible();
  await expect(row).toContainText('reviewed transcript needed');
  await expect(row.getByRole('button')).toHaveText('Review transcript');
  await dialog.screenshot({ path: info.outputPath('needs-transcript.png') });

  await warning.getByRole('button', { name: 'Review transcript' }).click();
  const library = page.getByRole('dialog').last();
  await expect(
    library.getByRole('heading', { name: VOICE.name })
  ).toBeVisible();
  state.reviewed = true;
  await library.getByRole('button', { name: 'Close Voice Library' }).click();
  await expect(row).toContainText('linked to newest sample');
  await expect(row.getByRole('button')).toHaveText('Selected');
  await expect(warning).toHaveCount(0);
});

test('speech settings do not warn about a voice nobody chose', async ({
  page
}) => {
  const { id } = await fixture(page, '');
  const { warning, row } = await openSpeechSettings(page, id);
  await expect(row).toContainText('reviewed transcript needed');
  await expect(warning).toHaveCount(0);
});

test('a model that speaks from the recording alone takes the same voice', async ({
  page
}) => {
  const { id } = await fixture(page);
  const { dialog, warning, row } = await openSpeechSettings(page, id);
  await expect(warning).toBeVisible();
  await dialog.getByRole('button', { name: /^TTS model:/ }).click();
  await page
    .getByRole('searchbox', { name: 'Search models', exact: true })
    .fill(QWEN);
  await page.locator(`input[type="radio"][value="${QWEN}"]`).check();
  await expect(row).toContainText('linked to newest sample');
  await expect(
    dialog.getByText('A reviewed transcript helps this model match the voice.')
  ).toBeVisible();
  // Choosing a voice folds the list away and names it in the heading.
  await row.getByRole('button', { name: 'Use', exact: true }).click();
  await expect(
    dialog.locator('summary').filter({ hasText: `Voice · ${VOICE.name}` })
  ).toBeVisible();
  await expect(warning).toHaveCount(0);
});

test('a cast voice says it needs a transcript until one is reviewed', async ({
  page
}) => {
  const { id, state } = await fixture(page);
  await page.goto(`/sessions/${id}`);
  const card = page.getByRole('region', { name: 'Voices', exact: true });
  await card.getByRole('radio', { name: /Multiple voices/ }).check();
  await card
    .locator('summary')
    .filter({ hasText: 'Manual voice settings' })
    .first()
    .click();
  await card.getByLabel('Managed reference').first().selectOption(VOICE.id);
  // The first picker is the narrator's; the others inherit its voice.
  await expect(
    card.getByText('Reviewed transcript needed').first()
  ).toBeVisible();

  await card.getByRole('button', { name: 'Samples & setup' }).first().click();
  const library = page.getByRole('dialog').last();
  await expect(library).toBeVisible();
  state.reviewed = true;
  await library.getByRole('button', { name: 'Close Voice Library' }).click();
  await expect(
    card.getByText('Voice prepared · service available').first()
  ).toBeVisible();
});

test('the Voice page marks the voice in its list and explains why', async ({
  page
}) => {
  const { id } = await fixture(page);
  await openVoicePage(page, id);
  const panel = page
    .getByRole('heading', { name: 'Speech generation', exact: true })
    .locator('xpath=ancestor::section[1]');
  const voice = panel.getByRole('combobox', { name: 'Voice', exact: true });
  await expect(voice.locator('option:checked')).toHaveText(
    `${VOICE.name} · transcript needed`
  );
  await expect(
    panel.getByText('This voice has no reviewed transcript')
  ).toBeVisible();
});

import {
  editGenerationWords,
  showGenerationTextLayer
} from './fixtures/generation-editing';
import { mockGenerationRuns } from './fixtures/generation-admission';
import { Buffer } from 'node:buffer';
import { expect, test, type Page } from '@playwright/test';

function uniqueName(prefix: string) {
  return `${prefix} ${crypto.randomUUID()}`;
}

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const closeTour = page.getByRole('button', { name: 'Close tour' });
  if (await closeTour.isVisible()) await closeTour.click();
}

async function createGenerationPlan(
  page: Page,
  segments: Array<{
    text: string;
    paragraph_break_after?: boolean;
    node_kind?: string;
  }>,
  workflowKind: 'audiobook' | 'voiceover' = 'audiobook'
) {
  const authStatus = await page.request.get('/api/v1/auth/status');
  expect(authStatus.ok()).toBeTruthy();
  const csrfToken = (await authStatus.json()).csrf_token;
  expect(typeof csrfToken).toBe('string');
  const headers = { 'X-CSRF-Token': csrfToken };
  const sessionResponse = await page.request.post('/api/v1/sessions', {
    headers,
    data: {
      name: uniqueName('Reading mode regression'),
      interface_mode: 'advanced',
      workflow_kind: workflowKind
    }
  });
  expect(sessionResponse.ok()).toBeTruthy();
  const session = await sessionResponse.json();
  const planResponse = await page.request.post(
    `/api/v1/sessions/${session.id}/generation-plan`,
    {
      headers,
      data: { segments }
    }
  );
  expect(planResponse.ok()).toBeTruthy();
  return session.id as string;
}

test('wizard offers Simple and Advanced and creates a guided subtitle workspace', async ({
  page
}) => {
  const sessionName = uniqueName('Playwright subtitles');
  await signIn(page);
  await expect(
    page.getByRole('heading', { name: 'Create a project' })
  ).toBeVisible();
  await page
    .getByRole('button', { name: /Create subtitles/ })
    .first()
    .click();
  await expect(page.getByRole('radio', { name: /Simple/ })).toBeChecked();
  await page.getByRole('radio', { name: /Advanced/ }).check();
  await page.getByRole('button', { name: 'Add later' }).click();
  await page.getByRole('button', { name: 'Continue' }).click();
  await page.getByRole('button', { name: 'Review', exact: true }).click();
  await page.getByLabel('Project name').fill(sessionName);
  await page
    .getByRole('button', { name: 'Create project', exact: true })
    .click();
  await page.waitForURL(/\/sessions\/[^/?]+$/);
  await expect(page.getByRole('heading', { name: sessionName })).toBeVisible({
    timeout: 20_000
  });
  await expect(page.getByRole('heading', { name: 'Transcribe' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Tour' })).toBeVisible();
});

test('media-edit wizard attaches a reused recording and uploaded captions with current project revisions', async ({
  page
}) => {
  const sessionName = uniqueName('Playwright recording edit');
  await signIn(page);
  const authStatus = await page.request.get('/api/v1/auth/status');
  const csrfToken = (await authStatus.json()).csrf_token;
  const uploadedVideo = await page.request.post('/api/v1/uploads', {
    headers: { 'X-CSRF-Token': csrfToken },
    multipart: {
      purpose: 'source',
      file: {
        name: 'reusable-recording.mp4',
        mimeType: 'video/mp4',
        buffer: Buffer.from('media fixture')
      }
    }
  });
  expect(uploadedVideo.ok()).toBeTruthy();
  const videoSourceId = (await uploadedVideo.json()).source_asset_id as string;

  await page
    .getByRole('button', { name: /Edit a recording/ })
    .first()
    .click();
  await page.getByRole('radio', { name: /^Advanced/ }).check();
  await page.getByRole('button', { name: 'Reuse' }).click();
  await page.getByLabel('Source library').selectOption(videoSourceId);
  await page.getByLabel(/Zoom or other captions/).setInputFiles({
    name: 'zoom-captions.vtt',
    mimeType: 'text/vtt',
    buffer: Buffer.from('WEBVTT\n\n00:00.000 --> 00:01.000\nSpeaker: Hello\n')
  });
  await page.getByRole('button', { name: 'Continue' }).click();
  await page.getByRole('button', { name: 'Review', exact: true }).click();
  await page.getByLabel('Project name').fill(sessionName);
  await expect(
    page.getByRole('dialog').getByText('Transcribe', { exact: true })
  ).toHaveCount(0);

  const sessionNameBox = await page.getByLabel('Project name').boundingBox();
  const pipelineBox = await page.getByText('Prepared pipeline').boundingBox();
  expect(sessionNameBox).not.toBeNull();
  expect(pipelineBox).not.toBeNull();
  expect(pipelineBox!.y).toBeGreaterThan(
    sessionNameBox!.y + sessionNameBox!.height
  );

  await page.getByRole('button', { name: 'Create project' }).click();
  // The wizard first commits its settings and attachments, then navigates.
  // Give the destination its own bounded readiness wait after that work.
  await page.waitForURL(/\/sessions\/[^/?]+$/);
  await expect(page.getByRole('heading', { name: sessionName })).toBeVisible({
    timeout: 20_000
  });

  const sessions = await page.request.get('/api/v1/sessions');
  const created = (await sessions.json()).items.find(
    (item: { name: string }) => item.name === sessionName
  );
  expect(created).toBeTruthy();
  const attached = await page.request.get(
    `/api/v1/sessions/${created.id}/sources`
  );
  const roles = (await attached.json()).items.map(
    (item: { attachment: { role: string } }) => item.attachment.role
  );
  expect(roles).toEqual(expect.arrayContaining(['primary', 'transcript']));

  const outcome = await page.request.get(
    `/api/v1/sessions/${created.id}/outcome-plan`
  );
  expect(outcome.ok()).toBeTruthy();
  expect(
    (await outcome.json()).pipeline.map((stage: { key: string }) => stage.key)
  ).toEqual(['edit_media', 'export']);

  const workflow = await page.request.get(
    `/api/v1/sessions/${created.id}/workflow`
  );
  expect(workflow.ok()).toBeTruthy();
  const stages = (await workflow.json()).stages as Array<{
    key: string;
    included: boolean;
    executable: boolean;
  }>;
  expect(stages.find((stage) => stage.key === 'transcribe')?.included).toBe(
    false
  );
  expect(stages.find((stage) => stage.key === 'edit_media')).toMatchObject({
    included: true,
    executable: false
  });

  await expect(page.getByText('optional', { exact: true })).toBeVisible();
  await page
    .getByRole('button', { name: 'Configure & align captions' })
    .click();
  await expect(
    page.getByRole('dialog', { name: 'Transcript or caption alignment' })
  ).toBeVisible();
  await expect(
    page.getByText('Align attached captions', { exact: true })
  ).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Save & align captions' })
  ).toBeVisible();
  await page.getByRole('button', { name: 'Cancel' }).click();
  await page.route('**/api/v1/artifacts/**/waveform**', async (route) => {
    await route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({ points: [0, 0.4, 0.1, 0.3] })
    });
  });
  await page.getByRole('button', { name: 'Open editor' }).click();
  await expect(page).toHaveURL(`/sessions/${created.id}/edit`);
  await expect(page.getByText('Editorial transcript')).toBeVisible();
});

test('correction and translation cards expose independent reasoning levels', async ({
  page
}) => {
  await signIn(page);
  const authStatus = await page.request.get('/api/v1/auth/status');
  const csrfToken = (await authStatus.json()).csrf_token;
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': csrfToken },
    data: {
      name: uniqueName('Task reasoning controls'),
      interface_mode: 'advanced',
      workflow_kind: 'voiceover',
      included_stages: ['correct', 'translate']
    }
  });
  expect(created.ok()).toBeTruthy();
  const session = await created.json();

  const translationSource = {
    artifact_id: 'correction-v1',
    role: 'correction',
    stage: 'correction',
    version: 1,
    document_id: 'document-correction-v1',
    revision_id: 'revision-correction-v1',
    revision: 1,
    reviewed: false,
    language: 'de',
    segment_count: 75,
    state: 'current',
    created_at: '2026-01-01T12:00:00Z'
  };
  await page.route(
    `**/api/v1/sessions/${session.id}/subtitles/catalog`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          session_id: session.id,
          items: [translationSource]
        })
      });
    }
  );

  await page.goto(`/sessions/${session.id}`);
  const correctionCard = page
    .getByRole('heading', { name: 'Correct', exact: true })
    .locator('xpath=ancestor::article');
  let releaseSettings!: () => void;
  let settingsCaptured!: () => void;
  const settingsGate = new Promise<void>((resolve) => {
    releaseSettings = resolve;
  });
  const captured = new Promise<void>((resolve) => {
    settingsCaptured = resolve;
  });
  let heldInitialSettings = false;
  await page.route(
    `**/api/v1/sessions/${session.id}/settings/correction`,
    async (route) => {
      if (route.request().method() !== 'GET' || heldInitialSettings) {
        await route.continue();
        return;
      }
      heldInitialSettings = true;
      const response = await route.fetch();
      settingsCaptured();
      await settingsGate;
      await route.fulfill({ response });
    }
  );
  await correctionCard.getByRole('button', { name: 'Settings' }).click();
  let dialog = page.getByRole('dialog');
  try {
    await captured;
    await expect(
      dialog.getByRole('combobox', { name: 'Reasoning level' })
    ).toBeDisabled();
  } finally {
    releaseSettings();
  }
  await expect(
    dialog.getByRole('combobox', { name: 'Reasoning level' })
  ).toHaveValue('');
  await dialog
    .getByRole('combobox', { name: 'Reasoning level' })
    .selectOption('high');
  await dialog
    .getByLabel('Correction guidance')
    .fill('Keep the acronym IARF unchanged.');
  await dialog.getByRole('button', { name: 'All correction settings' }).click();
  dialog = page.getByRole('dialog', {
    name: 'correction settings',
    exact: true
  });
  await expect(dialog).toBeVisible();
  await expect(
    dialog.getByRole('combobox', { name: 'Reasoning level' })
  ).toHaveValue('high');
  await expect(
    dialog.getByRole('textbox', { name: 'Instructions', exact: true })
  ).toHaveValue('Keep the acronym IARF unchanged.');

  const unsavedCorrectionSettings = await page.request.get(
    `/api/v1/sessions/${session.id}/settings/correction`
  );
  expect(unsavedCorrectionSettings.ok()).toBeTruthy();
  expect(
    (await unsavedCorrectionSettings.json()).override.reasoning_effort
  ).toBeUndefined();

  await dialog.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(dialog.getByText('Saved for this project.')).toBeVisible();
  await dialog.getByRole('button', { name: 'Close settings' }).click();
  dialog = page.getByRole('dialog');
  await expect(
    dialog.getByRole('combobox', { name: 'Reasoning level' })
  ).toHaveValue('high');
  await expect(dialog.getByLabel('Correction guidance')).toHaveValue(
    'Keep the acronym IARF unchanged.'
  );
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(dialog).toHaveCount(0);

  const correctionSettings = await page.request.get(
    `/api/v1/sessions/${session.id}/settings/correction`
  );
  expect(correctionSettings.ok()).toBeTruthy();
  const correctionSettingsBody = await correctionSettings.json();
  expect(correctionSettingsBody.override.reasoning_effort).toBe('high');
  expect(correctionSettingsBody.override.instructions).toBe(
    'Keep the acronym IARF unchanged.'
  );

  const translationCard = page
    .getByRole('heading', { name: 'Translate', exact: true })
    .locator('xpath=ancestor::article');
  await translationCard.getByRole('button', { name: 'Settings' }).click();
  dialog = page.getByRole('dialog');
  await expect(
    dialog.getByRole('combobox', { name: 'Reasoning level' })
  ).toHaveValue('');
  await dialog
    .getByRole('combobox', { name: 'Reasoning level' })
    .selectOption('low');
  await dialog
    .getByLabel('Translate from')
    .selectOption(translationSource.artifact_id);
  await dialog.getByRole('button', { name: 'Save settings' }).click();
  await expect(dialog).toHaveCount(0);

  const translationSettings = await page.request.get(
    `/api/v1/sessions/${session.id}/settings/translation`
  );
  expect(translationSettings.ok()).toBeTruthy();
  expect((await translationSettings.json()).override.reasoning_effort).toBe(
    'low'
  );

  await translationCard.getByRole('button', { name: 'Settings' }).click();
  dialog = page.getByRole('dialog');
  await expect(
    dialog.getByRole('combobox', { name: 'Reasoning level' })
  ).toHaveValue('low');
  await dialog.getByLabel('Translation backend').selectOption('deepl');
  await expect(
    dialog.getByRole('combobox', { name: 'Reasoning level' })
  ).toHaveCount(0);
});

test('workflow history and subtitle review load exact revisions on demand', async ({
  page
}) => {
  await signIn(page);
  const authStatus = await page.request.get('/api/v1/auth/status');
  const csrfToken = (await authStatus.json()).csrf_token;
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': csrfToken },
    data: {
      name: uniqueName('Paginated workflow history'),
      interface_mode: 'advanced',
      workflow_kind: 'voiceover'
    }
  });
  expect(created.ok()).toBeTruthy();
  const session = await created.json();
  const canonicalModel =
    'custom:aff14ed0-c04f-4241-8034-61b6236a190a/google/gemini-3.6-flash';
  const stageArtifact = (version: number) => ({
    id: `artifact-${version}`,
    version,
    kind: 'srt',
    role: 'transcription',
    relative_path: `sessions/history/transcript-${version}.srt`,
    mime_type: 'application/x-subrip',
    size_bytes: version,
    state: version === 15 ? 'current' : 'stale',
    settings_hash: null,
    metadata_json: { model: canonicalModel },
    parent_ids: [],
    created_at: `2026-01-${String(version).padStart(2, '0')}T12:00:00`,
    is_selected: version === 15
  });
  const initialItems = Array.from({ length: 10 }, (_, index) =>
    stageArtifact(15 - index)
  );
  const olderItems = Array.from({ length: 5 }, (_, index) =>
    stageArtifact(5 - index)
  );

  await page.route(
    `**/api/v1/sessions/${session.id}/workflow`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          session_id: session.id,
          workflow_kind: 'voiceover',
          workflow_preset: 'default',
          revision: 1,
          sources: [],
          stages: [
            {
              number: 1,
              key: 'transcribe',
              title: 'Transcribe',
              explanation: 'Create timed subtitles.',
              status: 'completed',
              executable: true,
              included: true,
              artifact: {
                ...initialItems[0],
                path: initialItems[0].relative_path
              },
              artifacts: initialItems,
              selected_artifact_id: initialItems[0].id,
              selection_revision: 15,
              artifact_history_total: 15,
              artifact_history_has_more: true,
              artifact_history_next_before_version: 6,
              job_id: null,
              progress: null,
              detail: null,
              usage: {
                input_tokens: 1200,
                cached_input_tokens: 0,
                output_tokens: 300,
                total_tokens: 1500,
                cost_usd: 0.001,
                model_id: canonicalModel,
                model_ids: [canonicalModel],
                event_count: 1,
                created_at: '2026-01-15T12:00:00Z'
              }
            }
          ]
        })
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/stages/transcribe/artifacts?*`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          stage_key: 'transcribe',
          selected_artifact_id: initialItems[0].id,
          revision: 15,
          items: olderItems,
          total: 15,
          limit: 50,
          before_version: 6,
          has_more: false,
          next_before_version: null
        })
      });
    }
  );
  const trashedArtifactIds: string[] = [];
  await page.route(
    `**/api/v1/sessions/${session.id}/stages/transcribe/artifacts/*`,
    async (route) => {
      const artifactId = new URL(route.request().url()).pathname
        .split('/')
        .at(-1)!;
      trashedArtifactIds.push(artifactId);
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          stage_key: 'transcribe',
          artifact_id: artifactId,
          state: 'deleted',
          file_retained: true
        })
      });
    }
  );
  const reviewCatalog = [15, 14].map((version) => ({
    artifact_id: `artifact-${version}`,
    role: 'transcription',
    stage: 'transcription',
    version,
    document_id: `document-${version}`,
    revision_id: `revision-${version}`,
    revision: version,
    reviewed: false,
    language: 'de',
    segment_count: 1,
    state: version === 15 ? 'current' : 'stale',
    created_at: `2026-01-${version}T12:00:00Z`
  }));
  const reviewRequests: string[][] = [];
  const audioPreviewRequests: string[] = [];
  await page.route(
    /\/api\/v1\/artifacts\/(edited-media|original-media)\/audio-preview$/,
    async (route) => {
      const mediaId = new URL(route.request().url()).pathname.split('/')[4];
      audioPreviewRequests.push(mediaId);
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          status: 'ready',
          content_url: `/api/v1/artifacts/${mediaId}/content`
        })
      });
    }
  );
  const silence = Buffer.alloc(44 + 8000);
  silence.write('RIFF');
  silence.writeUInt32LE(silence.length - 8, 4);
  silence.write('WAVEfmt ', 8);
  silence.writeUInt32LE(16, 16);
  silence.writeUInt16LE(1, 20);
  silence.writeUInt16LE(1, 22);
  silence.writeUInt32LE(4000, 24);
  silence.writeUInt32LE(8000, 28);
  silence.writeUInt16LE(2, 32);
  silence.writeUInt16LE(16, 34);
  silence.write('data', 36);
  silence.writeUInt32LE(8000, 40);
  await page.route(
    /\/api\/v1\/artifacts\/(edited-media|original-media)\/content$/,
    (route) => route.fulfill({ contentType: 'audio/wav', body: silence })
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/subtitles/catalog`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ session_id: session.id, items: reviewCatalog })
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/subtitles/review?*`,
    async (route) => {
      const artifactIds = new URL(route.request().url()).searchParams.getAll(
        'artifact_id'
      );
      reviewRequests.push(artifactIds);
      const segment = (artifactId: string, ordinal: number) => ({
        id: `segment-${artifactId}-${ordinal}`,
        ordinal,
        start_ms: ordinal * 2500,
        end_ms: ordinal * 2500 + 2000,
        text:
          ordinal === 0 && artifactId === 'artifact-15'
            ? 'The newest transcription.'
            : ordinal === 0
              ? 'The alternate transcription.'
              : `${artifactId === 'artifact-15' ? 'Newest' : 'Alternate'} transcription ${ordinal + 1}.`,
        speaker: 'SPEAKER_0',
        edit_capabilities: {
          ownership: 'exact',
          text: true,
          display_timing: true,
          speaker: true,
          start_new_utterance: true,
          split: true,
          merge: true,
          delete: true,
          reason: ''
        }
      });
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          session_id: session.id,
          primary_artifact_id: artifactIds[0],
          columns: artifactIds.map((artifactId) => {
            const item = reviewCatalog.find(
              (candidate) => candidate.artifact_id === artifactId
            )!;
            return {
              artifact_id: artifactId,
              source_media_artifact_id:
                artifactId === 'artifact-15'
                  ? 'edited-media'
                  : 'original-media',
              source_media_error: null,
              role: 'transcription',
              stage: 'transcription',
              document_id: item.document_id,
              revision_id: item.revision_id,
              revision: item.revision,
              reviewed: false,
              language: 'de',
              segments: Array.from({ length: 75 }, (_, ordinal) =>
                segment(artifactId, ordinal)
              )
            };
          }),
          rows: Array.from({ length: 75 }, (_, ordinal) => ({
            start_ms: ordinal * 2500,
            end_ms: ordinal * 2500 + 2000,
            changed: artifactIds.length > 1,
            cells: Object.fromEntries(
              artifactIds.map((artifactId) => [
                artifactId,
                [segment(artifactId, ordinal)]
              ])
            )
          }))
        })
      });
    }
  );

  await page.goto(`/sessions/${session.id}`);
  await page.getByTestId('stage-disclosure-toggle').click();
  await page.getByTestId('stage-usage-details').locator('summary').click();
  await expect(page.getByLabel('Model google/gemini-3.6-flash')).toBeVisible();
  await expect(page.locator('body')).not.toContainText(
    'aff14ed0-c04f-4241-8034-61b6236a190a'
  );
  await expect(page.getByText('15 saved results')).toBeVisible();
  const versionSelect = page.getByLabel('Selected version');
  await expect(versionSelect.locator('option')).toHaveCount(10);
  await page.getByText('Version history', { exact: true }).click();
  await expect(
    page.getByRole('button', { name: 'Trash version 15' })
  ).toBeDisabled();
  page.once('dialog', (dialog) => dialog.accept());
  await page.getByRole('button', { name: 'Trash version 14' }).click();
  await expect.poll(() => trashedArtifactIds).toEqual(['artifact-14']);
  await page.getByRole('button', { name: 'Load earlier versions' }).click();
  await expect(versionSelect.locator('option')).toHaveCount(15);
  await expect(
    page.getByRole('button', { name: 'Load earlier versions' })
  ).toHaveCount(0);

  await page.getByRole('button', { name: 'Preview selected' }).click();
  const review = page.getByRole('dialog', { name: 'Compare and refine' });
  await expect(review).toBeVisible();
  await expect(review.locator('audio')).toHaveAttribute(
    'src',
    '/api/v1/artifacts/edited-media/content'
  );
  expect(audioPreviewRequests).toEqual(['edited-media']);
  await expect(review.getByText('Showing 1–50 of 75 rows')).toBeVisible();
  await expect(review.locator('tbody tr')).toHaveCount(50);
  // The default viewport starts compact subtitle review maximized.
  await expect(
    review.getByRole('button', { name: 'Restore workspace size' })
  ).toHaveAttribute('aria-pressed', 'true');
  await review.getByRole('button', { name: 'Restore workspace size' }).click();
  await expect(
    review.getByRole('button', { name: 'Maximize workspace' })
  ).toHaveAttribute('aria-pressed', 'false');
  await review.getByRole('button', { name: 'Maximize workspace' }).click();
  await expect(
    review.getByRole('button', { name: 'Restore workspace size' })
  ).toBeVisible();
  await review.getByRole('button', { name: 'Restore workspace size' }).click();
  await expect(
    review.getByRole('button', { name: 'Changed only' })
  ).toBeHidden();
  await expect(
    review.getByLabel('Find in transcription segments')
  ).toBeHidden();
  await review.getByRole('button', { name: /^Tools/ }).click();
  await expect(
    review.getByRole('button', { name: 'Changed only' })
  ).toBeVisible();
  await expect(
    review.locator('optgroup[label="Transcriptions"] option')
  ).toHaveCount(1);
  await review.getByLabel('Add a comparison').selectOption('artifact-14');
  await review.getByRole('button', { name: 'Add', exact: true }).click();
  await expect
    .poll(() => reviewRequests)
    .toEqual([['artifact-15'], ['artifact-15', 'artifact-14']]);
  await expect(
    review.getByRole('columnheader').filter({ hasText: 'transcription r15' })
  ).toBeVisible();
  await expect(
    review.getByRole('columnheader').filter({ hasText: 'transcription r14' })
  ).toBeVisible();
  await expect(review.getByText('The alternate transcription.')).toBeVisible();
  await review
    .getByLabel('Subtitle artifact to edit')
    .selectOption('artifact-14');
  await expect(review.locator('audio')).toHaveAttribute(
    'src',
    '/api/v1/artifacts/original-media/content'
  );
  await review
    .getByLabel('Subtitle artifact to edit')
    .selectOption('artifact-15');
  await expect(review.locator('audio')).toHaveAttribute(
    'src',
    '/api/v1/artifacts/edited-media/content'
  );
  expect(audioPreviewRequests).toEqual([
    'edited-media',
    'original-media',
    'edited-media'
  ]);

  await review.getByRole('button', { name: 'Next', exact: true }).click();
  await expect(review.getByText('Showing 51–75 of 75 rows')).toBeVisible();
  await expect(review.locator('tbody tr')).toHaveCount(25);
  await review.getByRole('button', { name: 'Previous', exact: true }).click();
  await expect(review.getByText('Showing 1–50 of 75 rows')).toBeVisible();

  await review.getByRole('button', { name: /^Tools/ }).click();
  await expect(
    review.getByRole('button', { name: 'Delete' }).last()
  ).toBeEnabled();
  await review.getByRole('button', { name: 'Delete' }).last().focus();
  await expect(
    review.getByRole('button', { name: 'Delete' }).last()
  ).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(
    review.getByRole('button', { name: 'Recheck audio' }).last()
  ).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(
    review.getByRole('button', { name: 'Next', exact: true })
  ).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(
    review.getByRole('button', { name: 'Save revision', exact: true })
  ).toBeFocused();
  await expect(
    review.getByRole('button', { name: 'Review tour' })
  ).toBeHidden();
});

test('a selected correction checkpoint can fork a clean project branch', async ({
  page
}) => {
  await signIn(page);
  const authStatus = await page.request.get('/api/v1/auth/status');
  const csrfToken = (await authStatus.json()).csrf_token;
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': csrfToken },
    data: {
      name: uniqueName('Fork checkpoint'),
      interface_mode: 'advanced',
      workflow_kind: 'voiceover',
      included_stages: ['correct']
    }
  });
  expect(created.ok()).toBeTruthy();
  const session = await created.json();
  const artifact = {
    id: 'selected-correction-checkpoint',
    version: 1,
    kind: 'srt',
    role: 'correction',
    relative_path: 'sessions/fork-source/correction.srt',
    path: 'sessions/fork-source/correction.srt',
    mime_type: 'application/x-subrip',
    size_bytes: 128,
    state: 'current',
    settings_hash: 'correction-settings',
    metadata_json: {},
    parent_ids: [],
    created_at: '2026-08-03T12:00:00Z',
    is_selected: true
  };
  await page.route(
    `**/api/v1/sessions/${session.id}/workflow`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          session_id: session.id,
          workflow_kind: 'voiceover',
          workflow_preset: 'default',
          revision: 1,
          sources: [],
          stages: [
            {
              number: 1,
              key: 'correct',
              title: 'Correct',
              explanation: 'Review the source-language subtitles.',
              status: 'completed',
              executable: true,
              included: true,
              artifact,
              artifacts: [artifact],
              selected_artifact_id: artifact.id,
              selection_revision: 1,
              artifact_history_total: 1,
              artifact_history_has_more: false,
              artifact_history_next_before_version: null,
              job_id: null,
              progress: null,
              detail: null,
              usage: null
            }
          ]
        })
      });
    }
  );

  const forkedId = 'forked-session-checkpoint';
  let forkPayload: Record<string, unknown> | null = null;
  await page.route(`**/api/v1/sessions/${session.id}/forks`, async (route) => {
    forkPayload = route.request().postDataJSON() as Record<string, unknown>;
    await route.fulfill({
      status: 201,
      contentType: 'application/json',
      body: JSON.stringify({
        ...session,
        id: forkedId,
        name: 'Polish alternate',
        forked_from_session_id: session.id,
        checkpoint_artifact_id: 'cloned-correction-checkpoint',
        copied_stages: ['correction']
      })
    });
  });

  await page.goto(`/sessions/${session.id}`);
  await page.getByRole('button', { name: 'Show details', exact: true }).click();
  await page.getByRole('button', { name: 'Fork here' }).click();
  const dialog = page.getByRole('dialog', {
    name: 'Fork after correction'
  });
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText(
    'Its translations, voices and exports can then develop independently.'
  );
  await dialog.getByLabel('New project name').fill('Polish alternate');
  await dialog.getByRole('button', { name: 'Create fork' }).click();

  await expect(page).toHaveURL(`/sessions/${forkedId}`);
  expect(forkPayload).toEqual({
    checkpoint_artifact_id: artifact.id,
    name: 'Polish alternate',
    expected_revision: session.revision,
    interface_mode: 'advanced',
    carry_media_assets: true
  });
});

test('provider defaults and restartable tours are keyboard reachable', async ({
  page
}) => {
  await signIn(page);
  await page.getByRole('link', { name: 'Providers & services' }).click();
  await page
    .getByRole('button', { name: 'LLM providers', exact: true })
    .click();
  await expect(
    page.getByRole('heading', { name: 'LLM connections and models' })
  ).toBeVisible();
  await page.getByRole('button', { name: 'Tour' }).click();
  await expect(
    page.getByRole('heading', { name: 'Profiles are editable starting points' })
  ).toBeVisible();
  await page.keyboard.press('Tab');
  await expect(page.locator(':focus')).toBeVisible();
});

test('the theme can be changed on every page', async ({ page }) => {
  await signIn(page);
  await page.getByRole('link', { name: 'Voices', exact: true }).click();
  await page.getByRole('button', { name: /Dark mode|Light mode/ }).click();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
});

test('projects page launches creation and workspace source picker exposes every source mode', async ({
  page
}) => {
  await signIn(page);
  await page.getByRole('link', { name: 'Projects' }).click();
  await page.getByRole('button', { name: 'Add project' }).click();
  await expect(
    page.getByRole('heading', { name: 'What would you like to make?' })
  ).toBeVisible();
  await page.getByRole('button', { name: 'Close', exact: true }).click();

  const authStatus = await page.request.get('/api/v1/auth/status');
  const csrfToken = (await authStatus.json()).csrf_token;
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': csrfToken },
    data: {
      name: uniqueName('Source picker regression'),
      workflow_kind: 'audiobook'
    }
  });
  expect(created.ok()).toBeTruthy();
  const session = await created.json();
  await page.goto(`/sessions/${session.id}`);

  await page.getByRole('button', { name: 'Add source' }).click();
  await expect(page.getByRole('button', { name: 'Upload' })).toBeVisible();
  await expect(page.getByLabel('Source file', { exact: true })).toBeVisible();
  await expect(page.getByLabel('Video file', { exact: true })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Paste text' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Public URL' })).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Source library' })
  ).toBeVisible();
  await page.getByRole('button', { name: 'Paste text' }).click();
  await page.getByLabel('Source name').fill('Pasted source');
  await page
    .getByRole('textbox', { name: 'Text', exact: true })
    .fill(
      'AİB cafe\u0301 cafe. This source source was pasted directly into an existing project.'
    );
  await page.getByLabel('Find in pasted source').fill('İ');
  await page.getByLabel('Replace in pasted source').fill('X');
  await page.getByRole('button', { name: 'Replace all' }).click();
  await expect(
    page.getByRole('textbox', { name: 'Text', exact: true })
  ).toHaveValue(
    'AXB cafe\u0301 cafe. This source source was pasted directly into an existing project.'
  );
  await page.getByLabel('Find in pasted source').fill('cafe');
  await page.getByLabel('Replace in pasted source').fill('bistro');
  await page.getByRole('button', { name: 'Match whole word' }).click();
  await expect(page.getByText('1 / 1', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Replace all' }).click();
  await expect(
    page.getByRole('textbox', { name: 'Text', exact: true })
  ).toHaveValue(
    'AXB cafe\u0301 bistro. This source source was pasted directly into an existing project.'
  );
  await page.getByLabel('Find in pasted source').fill('source');
  await page.getByLabel('Replace in pasted source').fill('asset');
  await page.getByRole('button', { name: 'Replace all' }).click();
  await expect(
    page.getByRole('textbox', { name: 'Text', exact: true })
  ).toHaveValue(
    'AXB cafe\u0301 bistro. This asset asset was pasted directly into an existing project.'
  );
  await page.getByRole('button', { name: 'Add and select' }).click();
  await expect(
    page.getByText('Source added and selected as the current input.')
  ).toBeVisible();
  const attached = await page.request.get(
    `/api/v1/sessions/${session.id}/sources`
  );
  expect((await attached.json()).items).toHaveLength(1);
});

test('voiceover output settings follow the video source and default to a controlled mix', async ({
  page
}) => {
  await signIn(page);
  const authStatus = await page.request.get('/api/v1/auth/status');
  const csrfToken = (await authStatus.json()).csrf_token;
  const headers = { 'X-CSRF-Token': csrfToken };
  const created = await page.request.post('/api/v1/sessions', {
    headers,
    data: {
      name: uniqueName('Video output profile'),
      interface_mode: 'advanced',
      workflow_kind: 'voiceover'
    }
  });
  expect(created.ok()).toBeTruthy();
  const session = await created.json();
  const uploaded = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: session.id,
      purpose: 'source',
      file: {
        name: 'source-video.mp4',
        mimeType: 'video/mp4',
        buffer: Buffer.from('media fixture')
      }
    }
  });
  expect(uploaded.ok()).toBeTruthy();

  await page.goto(`/sessions/${session.id}/output`);
  await expect(
    page.getByRole('heading', { name: 'Voiceover output', exact: true })
  ).toBeVisible();
  await expect(page.getByLabel('Audio result')).toHaveValue('mixed');
  await expect(page.getByText('Soundtrack mix')).toBeVisible();
  await expect(page.getByLabel('Source level (dB)')).toHaveValue('0');
  await expect(page.getByLabel('Maximum start delay (ms)')).toHaveValue('800');
  await expect(page.getByLabel('Album / series')).toHaveCount(0);
  await expect(page.getByLabel('Genre')).toHaveCount(0);
  await expect(page.getByText('Cover artwork')).toHaveCount(0);
});

test('reading mode flows segments together and separates only saved paragraphs', async ({
  page
}) => {
  await signIn(page);
  const first = 'The first segment fills most of this test line.';
  const second = 'The second segment begins in the remaining space.';
  const third = 'This sentence starts a separate paragraph.';
  const sessionId = await createGenerationPlan(page, [
    { text: first },
    { text: second, paragraph_break_after: true },
    { text: third, paragraph_break_after: true }
  ]);

  await page.goto(`/sessions/${sessionId}`);
  await page.getByRole('link', { name: 'Generation', exact: true }).click();
  await page.getByRole('button', { name: 'Display options' }).click();
  await page.getByRole('button', { name: 'Reading view', exact: true }).click();

  const paragraphs = page.locator('.reading-paragraph');
  await expect(paragraphs).toHaveCount(2);
  await expect(paragraphs.nth(0).locator('.reading-sentence')).toHaveText([
    first,
    second
  ]);
  await expect(paragraphs.nth(1).locator('.reading-sentence')).toHaveText([
    third
  ]);
  await paragraphs.nth(0).evaluate((paragraph) => {
    paragraph.style.width = '600px';
    paragraph.style.font = '16px monospace';
    paragraph.style.lineHeight = '24px';
  });

  const segmentRects = await paragraphs
    .nth(0)
    .locator('.reading-sentence')
    .evaluateAll((segments) =>
      segments.map((segment) => ({
        display: getComputedStyle(segment).display,
        rects: Array.from(segment.getClientRects(), ({ x, y, width }) => ({
          x,
          y,
          width
        }))
      }))
    );
  expect(segmentRects[0].display).toBe('inline');
  expect(segmentRects[1].rects).toHaveLength(2);
  expect(segmentRects[1].rects[0].x).toBeGreaterThan(
    segmentRects[0].rects[0].x + 100
  );
});

test('speech-plan history shows repair outcomes in a full dialog without changing selection', async ({
  page
}, testInfo) => {
  await signIn(page);
  const sessionId = await createGenerationPlan(page, [
    { text: 'First complete sentence.' },
    { text: 'Second complete sentence.' }
  ]);
  const endpoint = `/api/v1/sessions/${sessionId}`;
  const plan = await (
    await page.request.get(`${endpoint}/generation-segments`)
  ).json();
  const activeId = plan.plan_revision_id;
  const common = {
    origin: 'automatic',
    segment_count: 2,
    active_segment_count: 2,
    audio_reuse_checked: true,
    reusable_segment_count: 2,
    stale_segment_count: 0,
    source_artifact_id: null,
    summary: 'Repair speech running ahead of its cues',
    source_block_ordinal: 0
  };
  await page.route(`**${endpoint}/generation-plan/history?*`, (route) =>
    route.fulfill({
      json: {
        active_revision_id: activeId,
        next_before_revision_number: null,
        items: [
          {
            ...common,
            id: 'rejected-repair',
            revision_number: 3,
            parent_revision_id: activeId,
            repair_status: 'not_applied',
            repair_reason: 'added_delay'
          },
          {
            ...common,
            id: activeId,
            revision_number: 2,
            parent_revision_id: 'original-plan',
            repair_status: 'applied'
          },
          {
            ...common,
            id: 'original-plan',
            revision_number: 1,
            parent_revision_id: null,
            summary: 'Automatic speech plan',
            repair_status: null
          }
        ]
      }
    })
  );
  await page.route(`**${endpoint}/generation-segments?*`, (route) => {
    if (!route.request().url().includes('plan_revision_id=rejected-repair'))
      return route.continue();
    return route.fulfill({
      json: {
        items: [
          {
            id: 'attempt-child',
            ordinal: 0,
            text: 'Replacement from the rejected attempt.',
            status: 'completed',
            source_segment_ids: [1]
          }
        ],
        next_cursor: null
      }
    });
  });
  await page.goto(`/sessions/${sessionId}`);
  await page.getByRole('link', { name: 'Generation', exact: true }).click();
  await page.getByRole('button', { name: 'Speech plans', exact: true }).click();
  // The plan review bar loads asynchronously inside this menu. Wait for it
  // to settle before clicking a sibling whose position can change.
  await expect(page.getByTestId('drawer-plan-review')).toHaveAttribute(
    'aria-busy',
    'false'
  );
  await page
    .getByRole('button', { name: 'Details & versions…', exact: true })
    .click();
  const dialog = page.getByRole('dialog', { name: 'Versioned speech plans' });
  await expect(dialog).toBeVisible();
  expect(await dialog.evaluate((element) => element.matches(':modal'))).toBe(
    true
  );
  const box = await dialog.boundingBox();
  expect(box!.width).toBeGreaterThan(800);
  expect(box!.height).toBeGreaterThan(350);
  const preview = dialog.getByRole('region', { name: 'Version preview' });
  await expect(
    preview.getByText('Repair: Applied', { exact: true })
  ).toBeVisible();
  await dialog.getByRole('button', { name: /^Version 3:/ }).click();
  await expect(
    preview.getByText('Replacement from the rejected attempt.')
  ).toBeVisible();
  await expect(
    preview.getByText('The replacement audio would have delayed later blocks.')
  ).toBeVisible();
  await page.screenshot({
    path: testInfo.outputPath('speech-plan-history-desktop.png')
  });
  const after = await (
    await page.request.get(`${endpoint}/generation-segments`)
  ).json();
  expect(after.plan_revision_id).toBe(activeId);
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(dialog).toHaveCSS('width', '390px');
  await expect(dialog).toHaveCSS('height', '844px');
  expect(await dialog.boundingBox()).toMatchObject({ x: 0, y: 0 });
  await expect(
    dialog.getByRole('navigation', { name: 'Plan versions' })
  ).toBeVisible();
  await expect(preview).toBeVisible();
  expect(
    await dialog.evaluate(
      (element) => element.scrollWidth <= element.clientWidth
    )
  ).toBe(true);
  await page.screenshot({
    path: testInfo.outputPath('speech-plan-history-mobile.png')
  });
  await page.keyboard.press('Escape');
  await expect(
    page.getByRole('dialog', { name: 'Versions', exact: true })
  ).toBeHidden();
  await dialog
    .getByRole('button', { name: 'Close speech-plan history', exact: true })
    .click();
  await expect(dialog).toBeHidden();
});

test('narrow screens keep dialogs and Generation controls within the viewport', async ({
  page
}, testInfo) => {
  await signIn(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page
    .getByRole('button', { name: /Create subtitles/ })
    .first()
    .click();
  const dialog = page.getByRole('dialog');
  await expect(dialog).toHaveCSS('width', '390px');
  await expect(dialog).toHaveCSS('height', '844px');
  expect(await dialog.boundingBox()).toMatchObject({ x: 0, y: 0 });
  await page.screenshot({
    path: testInfo.outputPath('mobile-session-dialog.png')
  });
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();

  const sessionId = await createGenerationPlan(page, [
    { text: 'Generation should use the available screen space.' },
    { text: 'Its controls and speech blocks must remain reachable.' }
  ]);
  await page.goto(`/sessions/${sessionId}/generation`);
  const workspace = page.getByRole('region', {
    name: 'Generation workspace',
    exact: true
  });
  for (const viewport of [
    { width: 390, height: 844 },
    { width: 700, height: 600 },
    { width: 700, height: 390 }
  ]) {
    await page.setViewportSize(viewport);
    await expect(workspace).toHaveAttribute('data-generation-layout', 'full');
    await expect(workspace.locator('tbody tr[data-segment-id]')).toHaveCount(2);
    const bounds = await workspace.boundingBox();
    expect(bounds).not.toBeNull();
    expect(bounds!.x).toBeGreaterThanOrEqual(0);
    expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(viewport.width);
    await workspace
      .getByRole('button', { name: 'Play playlist', exact: true })
      .scrollIntoViewIfNeeded();
    await expect(
      workspace.getByRole('button', { name: 'Play playlist', exact: true })
    ).toBeInViewport();
    await expect(
      workspace.getByRole('button', { name: 'Display options', exact: true })
    ).toBeVisible();
    expect(
      await page
        .locator('body')
        .evaluate((body) => body.scrollWidth <= window.innerWidth)
    ).toBe(true);
    await page.screenshot({
      path: testInfo.outputPath(
        `generation-${viewport.width}-${viewport.height}.png`
      )
    });
  }
  await page.goto(`/sessions/${sessionId}`);
  await expect(workspace).toHaveCount(0);
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.getByRole('link', { name: 'Generation', exact: true }).click();
  await expect(workspace).toHaveAttribute('data-generation-layout', 'full');
  await expect(workspace.locator('tbody tr[data-segment-id]')).toHaveCount(2);
});

test('speech-block boundaries expose evidence and cursor edits are reversible', async ({
  page
}) => {
  await signIn(page);
  const sessionId = await createGenerationPlan(
    page,
    [
      { text: 'A🙂 B' },
      { text: 'A second block.', paragraph_break_after: true }
    ],
    'voiceover'
  );
  const topologyRequests: Array<Record<string, unknown>> = [];
  page.on('request', (request) => {
    if (
      request.method() === 'POST' &&
      request.url().endsWith(`/sessions/${sessionId}/generation-plan/topology`)
    ) {
      topologyRequests.push(request.postDataJSON() as Record<string, unknown>);
    }
  });

  await page.goto(`/sessions/${sessionId}`);
  await page.getByRole('link', { name: 'Generation', exact: true }).click();
  const rows = page.locator('tbody tr[data-segment-id]');
  await expect(rows).toHaveCount(2);

  await showGenerationTextLayer(page, 'display');
  await editGenerationWords(page, 1);
  const text = rows.nth(0).locator('textarea').first();
  await text.evaluate((node: HTMLTextAreaElement) => {
    // Browser offsets are UTF-16 code units; this lands after the emoji.
    node.setSelectionRange(3, 3);
    node.dispatchEvent(new Event('select', { bubbles: true }));
  });
  const split = rows
    .nth(0)
    .getByRole('button', { name: 'Split segment 1 at text cursor' });
  await expect(split).toBeEnabled();
  await split.click();

  await expect(rows).toHaveCount(3);
  await expect
    .poll(() => topologyRequests.at(0))
    .toMatchObject({
      action: 'split',
      cursor: 2,
      text_layer: 'display'
    });

  const firstBoundary = page
    .getByRole('button', { name: /^Boundary before segment 2:/ })
    .first();
  await firstBoundary.focus();
  const details = page
    .getByRole('group', { name: 'Speech block boundary details' })
    .first();
  await expect(details).toBeVisible();
  await expect(details).toContainText('Join blocks 1–2');
  expect(
    await details.evaluate((element) => {
      const rect = element.getBoundingClientRect();
      return (
        element.matches(':popover-open') &&
        rect.top >= 0 &&
        rect.bottom <= innerHeight &&
        element.contains(
          document.elementFromPoint(
            rect.left + rect.width / 2,
            rect.top + rect.height / 2
          )
        )
      );
    })
  ).toBe(true);
  await details.getByRole('button', { name: 'Join blocks 1–2' }).click();

  await expect(rows).toHaveCount(2);
  await expect.poll(() => topologyRequests.at(1)?.action).toBe('merge');
  await page
    .getByRole('button', { name: 'Undo the latest speech-block edit' })
    .click();
  await expect(rows).toHaveCount(3);
  await expect.poll(() => topologyRequests.at(2)?.action).toBe('restore');
});

test('running generation controls stay on one drawer header row', async ({
  page
}) => {
  await page.setViewportSize({ width: 1186, height: 698 });
  await signIn(page);
  const sessionId = await createGenerationPlan(page, [
    { text: 'A queued generation segment.' }
  ]);
  const run = {
    id: 'running-generation',
    session_id: sessionId,
    plan_revision_id: 'generation-plan',
    sequence_number: 1,
    operation: 'generate',
    label: 'Run 1: Chatterbox · chatterbox-multilingual',
    job_id: 'generation-job',
    status: 'running',
    progress: 0.4
  };
  await page.route(
    `**/api/v1/sessions/${sessionId}/generation-runs*`,
    (route) =>
      route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ items: [run] })
      })
  );
  await page.route(
    `**/api/v1/sessions/${sessionId}/generation-segments?*`,
    (route) =>
      route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          items: [
            {
              id: 'queued-segment',
              ordinal: 0,
              node_kind: 'paragraph',
              paragraph_break_after: true,
              text: 'A queued generation segment.',
              optimized_text: null,
              speech_plan: {},
              optimization_status: 'not_requested',
              optimization_reviewed: false,
              marked: false,
              removed: false,
              status: 'queued',
              revision: 1,
              takes: []
            }
          ],
          total: 1,
          next_cursor: null,
          plan_revision_id: 'generation-plan'
        })
      })
  );

  await page.goto(`/sessions/${sessionId}`);
  await page.getByRole('link', { name: 'Generation', exact: true }).click();
  await expect(
    page.getByRole('button', {
      name: 'Stop safely after the current segment'
    })
  ).toBeVisible();
  await expect(page.getByText('Stop safely', { exact: true })).toHaveCount(0);

  const rowCenters = await page
    .locator('.generation-workspace > header')
    .evaluate((header) =>
      Array.from(header.children, (element) => {
        const bounds = element.getBoundingClientRect();
        return bounds.top + bounds.height / 2;
      })
    );
  expect(Math.max(...rowCenters) - Math.min(...rowCenters)).toBeLessThan(2);
});

test('generation segments support Ctrl and Shift multi-selection in both review views', async ({
  page
}) => {
  await signIn(page);
  const sessionId = await createGenerationPlan(page, [
    { text: 'Segment one.', node_kind: 'heading' },
    { text: 'Segment two.' },
    { text: 'Segment three.' },
    { text: 'Segment four.', paragraph_break_after: true }
  ]);

  await page.goto(`/sessions/${sessionId}`);
  await page.getByRole('link', { name: 'Generation', exact: true }).click();

  const rows = page.locator('tbody tr[data-segment-id]');
  await rows
    .nth(0)
    .locator('td')
    .nth(2)
    .click({ position: { x: 2, y: 2 } });
  await rows
    .nth(2)
    .locator('td')
    .nth(2)
    .dispatchEvent('click', { ctrlKey: true });
  await expect(page.locator('tbody tr[data-segment-id].selected')).toHaveCount(
    2
  );
  await rows
    .nth(3)
    .locator('td')
    .nth(2)
    .dispatchEvent('click', { shiftKey: true });
  await expect(rows.nth(0)).not.toHaveClass(/selected/);
  await expect(rows.nth(1)).not.toHaveClass(/selected/);
  await expect(rows.nth(2)).toHaveClass(/selected/);
  await expect(rows.nth(3)).toHaveClass(/selected/);
  await page
    .getByRole('button', { name: 'Settings and speech services' })
    .click();
  await page.getByRole('button', { name: 'RVC conversion…' }).click();
  await expect(
    page.getByRole('button', { name: 'Selected (2)' })
  ).toBeVisible();
  await page
    .getByRole('dialog', { name: 'RVC conversion' })
    .getByRole('button', { name: 'Close' })
    .click();

  await page.getByRole('button', { name: 'Display options' }).click();
  await page.getByRole('button', { name: 'Reading view', exact: true }).click();
  const sentences = page.locator('.reading-sentence');
  const heading = page.locator('.reading-heading button');
  await heading.click();
  await sentences.nth(0).dispatchEvent('click', { ctrlKey: true });
  await expect(page.locator('.reading-heading.selected-heading')).toHaveCount(
    1
  );
  await expect(page.locator('.reading-segment.selected-sentence')).toHaveCount(
    1
  );
  await sentences.nth(2).dispatchEvent('click', { shiftKey: true });
  await expect(page.locator('.reading-heading.selected-heading')).toHaveCount(
    0
  );
  await expect(page.locator('.reading-segment.selected-sentence')).toHaveCount(
    3
  );
  await sentences.nth(0).dispatchEvent('click', { ctrlKey: true });
  await expect(page.locator('.reading-segment.selected-sentence')).toHaveCount(
    2
  );
  await page
    .getByRole('button', { name: 'Settings and speech services' })
    .click();
  await page.getByRole('button', { name: 'RVC conversion…' }).click();
  await expect(
    page.getByRole('button', { name: 'Selected (2)' })
  ).toBeVisible();
});

test('generation segment search and replace preserves partial words and saves every edit', async ({
  page
}) => {
  await signIn(page);
  const sessionId = await createGenerationPlan(page, [
    { text: 'A cat waits.' },
    { text: 'A catfish and cat.' }
  ]);

  await page.goto(`/sessions/${sessionId}`);
  await page.getByRole('link', { name: 'Generation', exact: true }).click();
  await showGenerationTextLayer(page, 'display');
  await page.getByRole('button', { name: 'Search and replace' }).click();
  await page.getByLabel('Find in generation segments').fill('cat');
  await page.getByLabel('Replace in generation segments').fill('dog');
  await page.getByRole('button', { name: 'Match whole word' }).click();
  await expect(page.getByText('1 / 2', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Replace all' }).click();
  // The open search lists only matching rows, so once it refreshes after the
  // replace it lists none. Check the fields in the full list instead.
  await expect(page.getByText('No matches')).toBeVisible();
  const fields = page.locator('tbody tr[data-segment-id] .speech-editing-text');
  await expect(fields).toHaveCount(0);
  const saved = await page.request.get(
    `/api/v1/sessions/${sessionId}/generation-segments`
  );
  const savedBody = (await saved.json()) as { items: { text: string }[] };
  expect(savedBody.items.map((item) => item.text)).toEqual([
    'A dog waits.',
    'A catfish and dog.'
  ]);
  await page.getByLabel('Find in generation segments').fill('');
  await expect(fields.nth(0)).toHaveText('A dog waits.');
  await expect(fields.nth(1)).toHaveText('A catfish and dog.');
});

test('Generation layout and menus survive segment regeneration refreshes', async ({
  page
}) => {
  let phase: 'completed' | 'running' = 'completed';
  let revision = 0;
  let failNextRegeneration = false;
  const runId = 'layout-run';
  await page.route('**/api/v1/events?after=*', (route) => route.abort());
  await signIn(page);
  const sessionId = await createGenerationPlan(page, [
    { text: 'Synthetic generation segment.' }
  ]);
  const run = () => ({
    id: runId,
    session_id: sessionId,
    plan_revision_id: 'layout-plan',
    sequence_number: 1,
    operation: 'regenerate',
    label: 'Layout test run',
    job_id: 'layout-job',
    status: phase,
    progress: phase === 'completed' ? 1 : 0.5
  });
  await mockGenerationRuns(page, sessionId, async (route) => {
    if (route.request().method() === 'POST') {
      if (failNextRegeneration) {
        failNextRegeneration = false;
        await route.fulfill({
          status: 500,
          contentType: 'application/json',
          body: JSON.stringify({ detail: 'Synthetic regeneration failure.' })
        });
        return;
      }
      phase = 'running';
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify(run())
      });
      setTimeout(() => {
        revision += 1;
        phase = 'completed';
      }, 100);
      return;
    }
    await route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({ items: [run()] })
    });
  });
  await page.route('**/api/v1/generation-runs/layout-run', async (route) => {
    if (route.request().method() !== 'GET') return route.fallback();
    await route.fulfill({ json: run() });
  });
  await page.route(
    `**/api/v1/sessions/${sessionId}/output-assemblies/latest`,
    (route) =>
      route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ item: null })
      })
  );
  await page.route(
    `**/api/v1/sessions/${sessionId}/generation-segments?*`,
    (route) =>
      route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          items: [
            {
              id: 'synthetic-segment',
              ordinal: 0,
              node_kind: 'paragraph',
              paragraph_break_after: false,
              text: `Synthetic generation segment revision ${revision}.`,
              optimized_text: null,
              speech_plan: {},
              optimization_status: 'not_requested',
              optimization_reviewed: false,
              marked: false,
              removed: false,
              status: 'completed',
              revision,
              takes: []
            }
          ],
          total: 1,
          next_cursor: null,
          plan_revision_id: 'layout-plan'
        })
      })
  );

  await page.goto(`/sessions/${sessionId}`);
  const drawer = page.locator('[data-generation-layout]');
  await expect(drawer).toHaveCount(0);
  await page.getByRole('link', { name: 'Generation', exact: true }).click();
  await expect(drawer).toHaveAttribute('data-generation-layout', 'full');

  const regenerate = page.getByRole('button', {
    name: 'Regenerate segment 1',
    exact: true
  });
  const segmentText = page.locator(
    'tr[data-segment-id="synthetic-segment"] .speech-editing-text'
  );
  await regenerate.click();
  const regenerateAction = page.getByRole('menuitem', {
    name: 'Regenerate',
    exact: true
  });
  const alternateAction = page.getByRole('menuitem', {
    name: 'Regenerate with different settings…',
    exact: true
  });
  await expect(regenerateAction).toBeFocused();
  await expect(alternateAction).toBeVisible();
  expect(revision).toBe(0);
  await page.screenshot({
    path: test.info().outputPath('pandrator-regeneration-table.png')
  });
  await page.keyboard.press('ArrowDown');
  await expect(alternateAction).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(regenerateAction).toBeHidden();
  await expect(regenerate).toBeFocused();
  await regenerate.click();
  await page.keyboard.press('Escape');
  await expect(regenerateAction).toBeHidden();
  await regenerate.click();
  await page.getByRole('menuitem', { name: 'Regenerate', exact: true }).click();
  await expect(drawer).toHaveAttribute('data-generation-layout', 'full');
  await expect(segmentText).toHaveText(
    'Synthetic generation segment revision 1.',
    { timeout: 10_000 }
  );
  await expect(drawer).toHaveAttribute('data-generation-layout', 'full');

  await page.setViewportSize({ width: 900, height: 700 });
  await expect(drawer).toHaveAttribute('data-generation-layout', 'full');
  await regenerate.click();
  await page.getByRole('menuitem', { name: 'Regenerate', exact: true }).click();
  await expect(drawer).toHaveAttribute('data-generation-layout', 'full');
  await expect(segmentText).toHaveText(
    'Synthetic generation segment revision 2.',
    { timeout: 10_000 }
  );
  await expect(drawer).toHaveAttribute('data-generation-layout', 'full');

  await page.setViewportSize({ width: 1280, height: 720 });
  failNextRegeneration = true;
  await regenerate.click();
  await page.getByRole('menuitem', { name: 'Regenerate', exact: true }).click();
  await expect.poll(() => failNextRegeneration).toBeFalsy();
  await expect(drawer).toHaveAttribute('data-generation-layout', 'full');

  await page
    .getByRole('button', { name: 'Display options', exact: true })
    .click();
  await page.getByRole('button', { name: 'Reading view', exact: true }).click();
  // Reading view shows a segment's actions while the segment is hovered or
  // holds focus. A retried click scrolls before it moves the pointer, so a
  // hover reveal is lost when the segment slides out from under the pointer,
  // and actions that no longer take pointer events cannot be hovered back.
  // Focus keeps them open through any scroll; waiting out the reveal
  // transition lets the first click attempt find the trigger stable.
  const readingActions = page.locator('.reading-actions');
  const revealReadingActions = async () => {
    await page.locator('.reading-sentence').focus();
    await expect(readingActions).toHaveCSS('opacity', '1');
  };
  await revealReadingActions();
  await regenerate.click();
  await expect(alternateAction).toBeVisible();
  const menu = page.getByRole('menu', {
    name: 'Regeneration options for segment 1'
  });
  const menuBounds = await menu.boundingBox();
  expect(menuBounds).not.toBeNull();
  expect(menuBounds!.y).toBeGreaterThanOrEqual(0);
  expect(menuBounds!.y + menuBounds!.height).toBeLessThanOrEqual(
    page.viewportSize()!.height
  );
  await page.screenshot({
    path: test.info().outputPath('pandrator-regeneration-reading.png')
  });
  await alternateAction.click();
  await expect(
    page.getByRole('heading', { name: 'Regenerate 1 selected segment with…' })
  ).toBeVisible();
  await page
    .getByRole('button', { name: 'Close alternate regeneration' })
    .click();
  await revealReadingActions();
  await regenerate.click();
  await regenerateAction.click();
  await expect(page.locator('.reading-sentence')).toHaveText(
    'Synthetic generation segment revision 3.'
  );

  const unrelatedSessionId = await createGenerationPlan(page, [
    { text: 'Unrelated synthetic segment.' }
  ]);
  await page.goto(`/sessions/${unrelatedSessionId}`);
  await expect(drawer).toHaveCount(0);
  await page.getByRole('link', { name: 'Generation', exact: true }).click();
  await expect(drawer).toHaveAttribute('data-generation-layout', 'full');
});

test('selecting a take from history returns to Active mix without changing another row', async ({
  page
}) => {
  await page.route('**/api/v1/events?after=*', (route) => route.abort());
  await signIn(page);
  const sessionId = await createGenerationPlan(page, [
    { text: 'History take one.' },
    { text: 'History take two.' }
  ]);
  const firstRunId = 'history-run-one';
  const secondRunId = 'history-run-two';
  const runs = [
    {
      id: 'failed-redo-task',
      output_generation_run_id: secondRunId,
      source_generation_run_id: secondRunId,
      session_id: sessionId,
      plan_revision_id: 'history-plan',
      sequence_number: 4,
      operation: 'regenerate',
      label: 'Run 2: newer preset',
      status: 'failed',
      error_message: 'Reference audio is unavailable.',
      progress: 0
    },
    {
      id: 'alternate-redo-task',
      output_generation_run_id: secondRunId,
      source_generation_run_id: secondRunId,
      session_id: sessionId,
      plan_revision_id: 'history-plan',
      sequence_number: 3,
      operation: 'regenerate',
      label: 'Run 2: newer preset',
      status: 'completed',
      progress: 1,
      settings_snapshot: {
        tts: { service: 'audio.cpp', model: 'VoxCPM', voice: 'alternate-voice' }
      }
    },
    {
      id: secondRunId,
      session_id: sessionId,
      plan_revision_id: 'history-plan',
      sequence_number: 2,
      operation: 'regenerate',
      label: 'Run 2: newer preset',
      status: 'completed',
      progress: 1,
      take_count: 1
    },
    {
      id: firstRunId,
      session_id: sessionId,
      plan_revision_id: 'history-plan',
      sequence_number: 1,
      operation: 'generate',
      label: 'Run 1: original preset',
      status: 'completed',
      progress: 1,
      take_count: 2
    }
  ];
  const take = (id: string, generationRunId: string, isActive: boolean) => ({
    id,
    generation_run_id: generationRunId,
    generation_task_run_id: id === 'take-1-new' ? 'alternate-redo-task' : null,
    artifact_id: `artifact-${id}`,
    kind: 'tts',
    status: 'completed',
    is_active: isActive,
    revision: 1,
    created_at: '2026-08-20T00:00:00Z'
  });
  let activeFirstTakeId = 'take-1-old';
  const selectedTakeRequests: string[] = [];
  await page.route(
    `**/api/v1/sessions/${sessionId}/generation-runs*`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ items: runs })
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${sessionId}/output-assemblies/latest`,
    (route) =>
      route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ item: null })
      })
  );
  await page.route(
    `**/api/v1/sessions/${sessionId}/generation-segments?*`,
    async (route) => {
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          items: [
            {
              id: 'history-segment-one',
              ordinal: 0,
              node_kind: 'paragraph',
              paragraph_break_after: false,
              text: 'History take one.',
              marked: false,
              removed: false,
              status: 'completed',
              revision: 1,
              takes: [
                take(
                  'take-1-old',
                  firstRunId,
                  activeFirstTakeId === 'take-1-old'
                ),
                take(
                  'take-1-new',
                  secondRunId,
                  activeFirstTakeId === 'take-1-new'
                )
              ].filter((item) =>
                runs.some((run) => run.id === item.generation_run_id)
              )
            },
            {
              id: 'history-segment-two',
              ordinal: 1,
              node_kind: 'paragraph',
              paragraph_break_after: true,
              text: 'History take two.',
              marked: false,
              removed: false,
              status: 'completed',
              revision: 1,
              takes: [take('take-2-old', firstRunId, true)]
            }
          ],
          total: 2,
          next_cursor: null,
          plan_revision_id: 'history-plan'
        })
      });
    }
  );
  await page.route(
    '**/api/v1/generation-segments/history-segment-one/takes/*/select',
    async (route) => {
      const takeId = route.request().url().split('/').at(-2) ?? '';
      selectedTakeRequests.push(takeId);
      activeFirstTakeId = takeId;
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ revision: 2 })
      });
    }
  );

  const deletedRuns: string[] = [];
  await page.route(
    `**/api/v1/generation-runs/${secondRunId}`,
    async (route) => {
      if (route.request().method() === 'GET') {
        await route.fulfill({
          json: runs.find((run) => run.id === secondRunId)
        });
        return;
      }
      expect(route.request().method()).toBe('DELETE');
      deletedRuns.push(secondRunId);
      for (let index = runs.length - 1; index >= 0; index -= 1) {
        if (
          runs[index].id === secondRunId ||
          runs[index].output_generation_run_id === secondRunId
        )
          runs.splice(index, 1);
      }
      activeFirstTakeId = 'take-1-old';
      await route.fulfill({ status: 204 });
    }
  );

  await page.goto(`/sessions/${sessionId}`);
  await page.getByRole('link', { name: 'Generation', exact: true }).click();
  const picker = page.locator('label.run-picker select');
  await expect(picker).toHaveValue('');
  await expect(picker.locator('option')).toHaveCount(3);
  await expect(
    page.getByText('Generation failed: Reference audio is unavailable.')
  ).toBeVisible();
  await picker.selectOption(firstRunId);
  await expect(picker).toHaveValue(firstRunId);

  const rows = page.locator('tbody tr[data-segment-id]');
  const firstAudioTake = rows.nth(0).locator('td').nth(3).locator('select');
  const secondAudioTake = rows.nth(1).locator('td').nth(3).locator('select');
  await expect(
    firstAudioTake.locator('option[value="take-1-new"]')
  ).toContainText('VoxCPM · alternate-voice · Take 2');
  await expect(firstAudioTake).toHaveValue('take-1-old');
  await expect(secondAudioTake).toHaveValue('take-2-old');

  await firstAudioTake.selectOption('take-1-new');
  await expect(picker).toHaveValue('');
  await expect(firstAudioTake).toHaveValue('take-1-new');
  await expect(secondAudioTake).toHaveValue('take-2-old');
  expect(selectedTakeRequests).toEqual(['take-1-new']);
  const deleteRun = page.getByRole('button', {
    name: 'Delete run',
    exact: true
  });
  await expect(deleteRun).toBeDisabled();
  await picker.selectOption(secondRunId);
  await expect(deleteRun).toBeEnabled();
  page.once('dialog', async (dialog) => {
    expect(dialog.message()).toContain(
      'assembled audio, timing repairs, regeneration history and the audio takes it made'
    );
    // Shared takes stay: the confirmation says so before anything is deleted.
    expect(dialog.message()).toContain(
      'Takes that a later speech plan or another run uses are kept.'
    );
    await dialog.dismiss();
  });
  await deleteRun.click();
  expect(deletedRuns).toEqual([]);
  page.once('dialog', (dialog) => dialog.accept());
  await deleteRun.click();
  await expect.poll(() => deletedRuns).toEqual([secondRunId]);
  await expect(picker).toHaveValue('');
  await expect(picker.locator('option')).toHaveCount(2);
  await expect(firstAudioTake).toHaveValue('take-1-old');
  await expect(secondAudioTake).toHaveValue('take-2-old');
  await expect(
    page.getByText('Generation failed: Reference audio is unavailable.')
  ).toBeHidden();
});

test('generated segments return to the current filtered page after repeated regeneration', async ({
  page
}) => {
  test.setTimeout(180_000);
  let phase: 'completed' | 'running' = 'completed';
  let generatedRefreshes = 0;
  let generatedRunningRefreshes = 0;
  let regeneratedRevision = 0;
  const runId = 'generation-run';
  const planRevisionId = 'generation-plan';
  const completed = Array.from({ length: 102 }, (_, ordinal) => ({
    id: `segment-${ordinal}`,
    ordinal,
    node_kind: 'paragraph',
    paragraph_break_after: false,
    text: `Generated segment ${ordinal + 1}.`,
    optimized_text: null,
    speech_plan: {},
    optimization_status: 'not_requested',
    optimization_reviewed: false,
    marked: false,
    removed: false,
    status: 'completed',
    revision: 1,
    takes: []
  }));
  const failed = {
    ...completed[0],
    id: 'failed-segment',
    ordinal: 102,
    text: 'This failed segment must remain excluded.',
    status: 'failed'
  };
  const run = () => ({
    id: runId,
    session_id: 'mock-session',
    plan_revision_id: planRevisionId,
    sequence_number: 1,
    operation: 'generate',
    label: 'Run 1: test',
    job_id: 'generation-job',
    status: phase,
    progress: phase === 'completed' ? 1 : 0.5
  });

  await page.route('**/api/v1/events?after=*', (route) => route.abort());
  await signIn(page);
  const sessionId = await createGenerationPlan(page, [
    { text: 'Placeholder.' }
  ]);
  await mockGenerationRuns(page, sessionId, async (route) => {
    if (route.request().method() === 'POST') {
      phase = 'running';
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify(run())
      });
      return;
    }
    await route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({ items: [run()] })
    });
  });
  await page.route(`**/api/v1/generation-runs/${runId}`, async (route) => {
    if (route.request().method() !== 'GET') return route.fallback();
    await route.fulfill({ json: run() });
  });
  await page.route(
    `**/api/v1/sessions/${sessionId}/output-assemblies/latest`,
    (route) =>
      route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ item: null })
      })
  );
  await page.route(
    `**/api/v1/sessions/${sessionId}/generation-segments?*`,
    async (route) => {
      const query = new URL(route.request().url()).searchParams;
      const authoritative = completed.map((item) =>
        item.ordinal === 100 && regeneratedRevision
          ? {
              ...item,
              text: `Regenerated segment 101 · revision ${regeneratedRevision}.`,
              revision: item.revision + regeneratedRevision,
              takes: [
                {
                  id: `take-${regeneratedRevision}`,
                  generation_run_id: runId,
                  artifact_id: `artifact-${regeneratedRevision}`,
                  kind: 'tts',
                  status: 'completed',
                  is_active: true,
                  revision: regeneratedRevision,
                  created_at: `2026-01-01T00:00:0${regeneratedRevision}Z`
                }
              ]
            }
          : item
      );
      const visible =
        query.get('status') === 'completed'
          ? authoritative.filter(
              (item) => phase === 'completed' || item.ordinal !== 100
            )
          : [...authoritative, failed];
      if (query.get('status') === 'completed') {
        generatedRefreshes += 1;
        if (phase === 'running') generatedRunningRefreshes += 1;
      }
      const cursor = Number(query.get('cursor') ?? 0);
      const limit = Number(query.get('limit') ?? 100);
      const items = visible
        .filter((item) => item.ordinal >= cursor)
        .slice(0, limit);
      const hasMore = visible.some(
        (item) => item.ordinal > (items.at(-1)?.ordinal ?? -1)
      );
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          items,
          total: visible.length,
          next_cursor: hasMore ? (items.at(-1)?.ordinal ?? 0) + 1 : null,
          plan_revision_id: planRevisionId
        })
      });
    }
  );

  await page.goto(`/sessions/${sessionId}`);
  await page.getByRole('link', { name: 'Generation', exact: true }).click();
  const filter = page.getByLabel('Segments to display');
  const displayOptions = page.getByRole('button', {
    name: 'Display options',
    exact: true
  });
  const assertFilter = async (value: string) => {
    await displayOptions.click();
    await expect(filter).toHaveValue(value);
    await page.getByRole('button', { name: 'Close menu', exact: true }).click();
  };
  await expect(
    page.getByRole('button', { name: 'Speech plans', exact: true })
  ).toBeEnabled();
  const regeneratedRow = page.locator('tr[data-segment-id="segment-100"]');
  const regenerateSegment101 = regeneratedRow.locator(
    'button[aria-label="Regenerate segment 101"]'
  );
  const waitForRegeneratedSegment = async () => {
    await expect
      .poll(
        async () => {
          await page.getByTestId('generation-scroll-root').evaluate((root) => {
            root.scrollTop = root.scrollHeight;
          });
          return regeneratedRow.count();
        },
        { timeout: 30_000 }
      )
      .toBe(1);
    await expect(regenerateSegment101).toBeVisible({ timeout: 10_000 });
  };
  // Scrolling to the next-page sentinel now loads more rows automatically.
  await waitForRegeneratedSegment();
  await expect(
    regeneratedRow.getByRole('button', { name: 'Play' })
  ).toHaveCount(0);
  await regenerateSegment101.click();
  await page.getByRole('menuitem', { name: 'Regenerate', exact: true }).click();
  await waitForRegeneratedSegment();
  await assertFilter('all');
  regeneratedRevision += 1;
  phase = 'completed';
  await expect(regeneratedRow.locator('.speech-editing-text')).toHaveText(
    `Regenerated segment 101 · revision ${regeneratedRevision}.`,
    { timeout: 30_000 }
  );
  await expect(
    regeneratedRow.getByRole('button', { name: 'Play' })
  ).toBeVisible();
  await assertFilter('all');

  const completedRefreshesBeforeFilter = generatedRefreshes;
  await displayOptions.click();
  await filter.selectOption('completed');
  await expect
    .poll(() => generatedRefreshes)
    .toBeGreaterThan(completedRefreshesBeforeFilter);
  await waitForRegeneratedSegment();
  await expect
    .poll(() => generatedRefreshes)
    .toBeGreaterThan(completedRefreshesBeforeFilter + 1);
  await waitForRegeneratedSegment();
  const versionPicker = page.locator('label.run-picker select');
  await expect(versionPicker).toHaveValue('');

  for (let attempt = 0; attempt < 2; attempt += 1) {
    await regenerateSegment101.click();
    await page
      .getByRole('menuitem', { name: 'Regenerate', exact: true })
      .click();
    await expect.poll(() => generatedRunningRefreshes).toBeGreaterThan(attempt);
    regeneratedRevision += 1;
    const completedRefreshesBeforeReconciliation = generatedRefreshes;
    phase = 'completed';
    await expect
      .poll(() => generatedRefreshes, { timeout: 30_000 })
      .toBeGreaterThan(completedRefreshesBeforeReconciliation);
    await waitForRegeneratedSegment();
    await expect(regeneratedRow.locator('.speech-editing-text')).toHaveText(
      `Regenerated segment 101 · revision ${regeneratedRevision}.`,
      { timeout: 20_000 }
    );
    await assertFilter('completed');
    await expect(versionPicker).toHaveValue('');
    await expect(regenerateSegment101).toHaveCount(1);
    await expect(
      page.getByText('This failed segment must remain excluded.')
    ).toHaveCount(0);
  }
});

test('alternate regeneration sends one selected-only setting set and returns to Active mix', async ({
  page
}) => {
  const posted: Array<Record<string, unknown>> = [];
  const runId = 'source-run';
  let generationStarted = false;
  await page.route('**/api/v1/events?after=*', (route) => route.abort());
  await signIn(page);
  const sessionId = await createGenerationPlan(page, [
    { text: 'First alternate sentence.' },
    { text: 'Keep this active take.' }
  ]);
  const plan = await page.request.get(
    `/api/v1/sessions/${sessionId}/generation-segments`
  );
  const planPayload = await plan.json();
  const segments = planPayload.items as Array<{ id: string }>;
  const planRevisionId = planPayload.plan_revision_id as string;
  const sourceRun = {
    id: runId,
    session_id: sessionId,
    plan_revision_id: planRevisionId,
    sequence_number: 1,
    operation: 'generate',
    label: 'Run 1: XTTS · base · stored-voice',
    status: 'completed',
    progress: 1,
    settings_snapshot: {
      tts: {
        service: 'XTTS',
        model: 'base',
        voice: 'stored-voice',
        language: 'de'
      },
      rvc: { enabled: false }
    }
  };
  const rows = [
    {
      id: segments[0].id,
      ordinal: 0,
      node_kind: 'paragraph',
      paragraph_break_after: false,
      text: 'First alternate sentence.',
      optimized_text: null,
      speech_plan: {},
      optimization_status: 'not_requested',
      optimization_reviewed: false,
      voice: 'stored-first',
      language: 'de',
      marked: false,
      removed: false,
      status: generationStarted ? 'completed' : 'ready',
      revision: 1,
      takes: generationStarted
        ? [
            {
              id: 'alternate-take',
              generation_run_id: 'alternate-run',
              artifact_id: 'alternate-artifact',
              kind: 'tts_rvc',
              status: 'completed',
              is_active: true,
              revision: 1
            }
          ]
        : []
    },
    {
      id: segments[1].id,
      ordinal: 1,
      node_kind: 'paragraph',
      paragraph_break_after: false,
      text: 'Keep this active take.',
      optimized_text: null,
      speech_plan: {},
      optimization_status: 'completed',
      optimization_reviewed: false,
      voice: 'stored-second',
      language: 'it',
      marked: false,
      removed: false,
      status: 'completed',
      revision: 1,
      takes: [
        {
          id: 'preserved-take',
          generation_run_id: runId,
          artifact_id: 'preserved-artifact',
          kind: 'tts',
          status: 'completed',
          is_active: true,
          revision: 1
        }
      ]
    }
  ];
  await page.route(`**/api/v1/sessions/${sessionId}/settings/tts`, (route) =>
    route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({
        effective: {
          service: 'XTTS',
          model: 'base',
          voice: 'stored-voice',
          language: 'de'
        }
      })
    })
  );
  await page.route(/\/api\/v1\/services\/tts(?:\?.*)?$/, (route) =>
    route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({
        default_service: 'XTTS',
        services: [
          {
            id: 'XTTS',
            name: 'XTTS',
            online: true,
            models: ['base'],
            voices: ['stored-voice']
          },
          {
            id: 'Chatterbox',
            name: 'Chatterbox',
            online: true,
            models: ['chatterbox-alt', 'chatterbox-second'],
            voices: ['alternate-reference']
          }
        ]
      })
    })
  );
  await page.route('**/api/v1/voices{,?*}', (route) =>
    route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({ items: [] })
    })
  );
  await page.route('**/api/v1/rvc/models', (route) =>
    route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({ available: true, items: ['alternate-rvc'] })
    })
  );
  await mockGenerationRuns(page, sessionId, async (route) => {
    if (route.request().method() === 'POST') {
      posted.push(route.request().postDataJSON() as Record<string, unknown>);
      generationStarted = true;
      await route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          ...sourceRun,
          id: 'alternate-run',
          sequence_number: 2,
          status: 'running'
        })
      });
      return;
    }
    await route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({ items: [sourceRun] })
    });
  });
  await page.route(
    `**/api/v1/sessions/${sessionId}/output-assemblies/latest`,
    (route) =>
      route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ item: null })
      })
  );
  const savedMarks = new Map<string, { marked: boolean; revision: number }>();
  await page.route(
    `**/api/v1/sessions/${sessionId}/generation-segments?*`,
    (route) => {
      // Marks are saved through the real API. Keep refreshes consistent with
      // those writes while supplying synthetic takes for this no-inference test.
      return route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({
          items: rows.map((row) => {
            const saved = savedMarks.get(row.id);
            return {
              ...row,
              marked: saved?.marked ?? row.marked,
              revision: saved?.revision ?? row.revision
            };
          }),
          total: rows.length,
          next_cursor: null,
          plan_revision_id: planRevisionId
        })
      });
    }
  );

  await page.goto(`/sessions/${sessionId}`);
  await page.getByRole('link', { name: 'Generation', exact: true }).click();
  const picker = page.locator('label.run-picker select');
  const regenerationOptions = page.getByRole('button', {
    name: 'Regeneration options'
  });
  // The arriving plan review bar shifts the rows. Wait for initial plan/row
  // loading to finish before clicking a row action.
  await expect(
    page.getByRole('button', { name: 'Speech plans', exact: true })
  ).toBeEnabled();
  await page
    .getByRole('button', { name: 'Regenerate segment 1', exact: true })
    .click();
  await page
    .getByRole('menuitem', {
      name: 'Regenerate with different settings…',
      exact: true
    })
    .click();
  await expect(
    page.getByRole('heading', { name: 'Regenerate 1 selected segment with…' })
  ).toBeVisible();
  expect(posted).toHaveLength(0);
  await page
    .getByRole('button', { name: 'Close alternate regeneration' })
    .click();
  await page.route(
    new RegExp(`/api/v1/generation-segments/${segments[0].id}(\\?.*)?$`),
    async (route) => {
      const response = await route.fetch();
      const saved = await response.json();
      savedMarks.set(segments[0].id, saved);
      await route.fulfill({ response });
    }
  );
  await page.getByRole('checkbox', { name: 'Mark segment 1' }).check();
  await expect(regenerationOptions).toBeEnabled();

  let releaseMarkSave!: () => void;
  const markSaveGate = new Promise<void>((resolve) => {
    releaseMarkSave = resolve;
  });
  await page.route(
    new RegExp(`/api/v1/generation-segments/${segments[1].id}(\\?.*)?$`),
    async (route) => {
      const response = await route.fetch();
      const saved = await response.json();
      savedMarks.set(segments[1].id, saved);
      await markSaveGate;
      await route.fulfill({ response });
    }
  );
  try {
    await page.getByRole('checkbox', { name: 'Mark segment 2' }).check();
    await expect(regenerationOptions).toBeDisabled();
  } finally {
    releaseMarkSave();
  }
  await regenerationOptions.click();
  await page
    .getByRole('button', {
      name: 'Different settings / provider…'
    })
    .click();
  const dialog = page.getByRole('dialog');
  await expect(
    dialog.getByRole('heading', {
      name: 'Regenerate 2 selected segments with…'
    })
  ).toBeVisible();
  await expect(dialog.getByText('current project settings')).toBeVisible();
  await dialog.getByLabel('Speech service').selectOption('Chatterbox');
  await expect(dialog.getByLabel('Voice / managed reference')).toHaveValue('');
  await dialog.getByLabel('Model').selectOption('chatterbox-second');
  await expect(dialog.getByLabel('Voice / managed reference')).toHaveValue('');
  await dialog.getByLabel('Model').selectOption('chatterbox-alt');
  await dialog
    .getByLabel('Voice / managed reference')
    .selectOption('alternate-reference');
  await dialog
    .getByRole('combobox', { name: 'Speech language', exact: true })
    .selectOption('fr');
  await dialog
    .getByLabel('Generation prompt / instructions')
    .fill('Warm, quiet delivery.');
  await dialog
    .getByRole('checkbox', { name: 'Convert the new take with RVC' })
    .check();
  await dialog.getByLabel('RVC model').selectOption('alternate-rvc');
  await dialog.getByRole('button', { name: 'Create alternate takes' }).click();

  await expect.poll(() => posted.length).toBe(1);
  expect(posted[0]).toMatchObject({
    operation: 'regenerate',
    segment_ids: [segments[0].id, segments[1].id],
    generation_run_id: null,
    selected_segment_override: {
      tts: {
        service: 'Chatterbox',
        model: 'chatterbox-alt',
        voice: 'alternate-reference',
        language: 'fr',
        generation_prompt: 'Warm, quiet delivery.'
      },
      rvc: { enabled: true, model: 'alternate-rvc' }
    }
  });
  await expect(picker).toHaveValue('');
  await expect(
    page.locator(`tr[data-segment-id="${segments[1].id}"] select`).last()
  ).toHaveValue('preserved-take');
});

test('editorial workspace visual smoke', async ({ page }) => {
  const isWindows = process.platform === 'win32';
  test.skip(
    isWindows,
    'The visual baseline is captured on Linux to avoid platform font-metric differences.'
  );
  await page.route('**/api/v1/events/snapshot*', (route) =>
    route.fulfill({
      json: {
        cursor: 0,
        retained_after: 0,
        sessions: {
          items: [
            {
              id: 'visual-project',
              name: 'A sample audiobook',
              workflow_kind: 'audiobook',
              status: 'idle'
            }
          ],
          total: 1
        },
        jobs: { items: [], total: 0 },
        capabilities: { application: { version: '0.12.0' } }
      }
    })
  );
  await page.route('**/api/v1/readiness*', (route) => {
    const ready = { state: 'ready', by: [] };
    return route.fulfill({
      json: {
        speech: ready,
        transcription: ready,
        language_model: ready,
        manager: { configured: true },
        workspace_id: 'workspace',
        can_manage: true,
        can_refresh: true
      }
    });
  });
  await page.route('**/api/v1/events?after=*', (route) => route.abort());
  await signIn(page);
  await expect(
    page.getByText('A sample audiobook', { exact: true })
  ).toBeVisible();
  await expect(page).toHaveScreenshot('workspace.png', {
    // The window alone: the height of the whole page follows the fonts.
    animations: 'disabled',
    maxDiffPixelRatio: 0.12
  });
});

test('voice recording can be previewed, normalized, saved, and played', async ({
  page,
  browserName
}) => {
  test.skip(
    browserName !== 'chromium',
    'Chromium provides a deterministic fake microphone for this media integration test.'
  );
  const voiceName = uniqueName('Browser recorder');
  await signIn(page);
  await page.getByRole('link', { name: 'Voices' }).click();
  await page
    .getByRole('button', { name: 'Add reference', exact: true })
    .click();
  await page.getByLabel('New voice name').fill(voiceName);
  await page.getByRole('button', { name: 'Add voice' }).click();
  await expect(page.getByRole('heading', { name: voiceName })).toBeVisible();

  await page.getByRole('button', { name: 'Enable microphone' }).click();
  await expect(
    page.getByRole('button', { name: 'Record', exact: true })
  ).toBeEnabled();
  await page.getByRole('button', { name: 'Record', exact: true }).click();
  await page.waitForTimeout(1_000);
  await page.getByRole('button', { name: /Stop ·/ }).click();
  await expect(
    page.getByRole('button', { name: 'Play recording' })
  ).toBeVisible();

  // The clip lasts a second. Loop it, so that only Stop ends the playback and a
  // slow machine cannot reach the end of the clip first.
  await page
    .locator('audio')
    .evaluateAll((players) =>
      players.forEach((player) => ((player as HTMLAudioElement).loop = true))
    );
  await page.getByRole('button', { name: 'Play recording' }).click();
  await expect(
    page.getByRole('button', { name: 'Stop recording playback' })
  ).toBeVisible();
  await page.getByRole('button', { name: 'Stop recording playback' }).click();
  await page.getByRole('button', { name: 'Save sample' }).click();

  await expect(page.getByRole('button', { name: 'Play sample' })).toBeVisible({
    timeout: 20_000
  });
  await page.getByRole('button', { name: 'Play sample' }).click();
  await expect(
    page.getByRole('button', { name: 'Stop sample playback' })
  ).toBeVisible();
  await expect(page.getByRole('alert')).toHaveCount(0);
});

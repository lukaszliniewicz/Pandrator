import { expect, test, type Page } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

async function signIn(page: Page) {
  // The installation of these tests has no engine; what the page says then
  // is tested in readiness-summary.spec.ts.
  await page.route('**/api/v1/transcription-readiness*', (route) =>
    route.fulfill({
      json: {
        state: 'ready',
        code: '',
        message: '',
        engine: 'auto',
        engine_name: '',
        download: false,
        alternatives: []
      }
    })
  );
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  await page
    .getByRole('link', { name: 'Quick Transcribe', exact: true })
    .click();
  await expect(
    page.getByRole('heading', { name: 'Quick Transcribe' })
  ).toBeVisible();
}

async function mockTranscription(
  page: Page,
  options: { warnings?: string[] } = {}
) {
  let starts = 0;
  let removed = false;
  const requestedFormats: string[] = [];
  const uploadedBodies: string[] = [];
  const texts: Record<string, string> = {
    txt: 'Hello from a temporary transcription.',
    srt: '1\n00:00:00,000 --> 00:00:02,000\nHello from a temporary transcription.\n',
    json: JSON.stringify(
      {
        schema: 'pandrator.transcript.v1',
        text: 'Hello from a temporary transcription.',
        segments: []
      },
      null,
      2
    )
  };
  const status = {
    id: 'quick-ui-test',
    job_id: 'quick-job',
    status: 'succeeded',
    progress: 1,
    progress_detail: 'Transcript ready',
    expires_at: new Date(Date.now() + 3600000).toISOString(),
    format: 'txt',
    result_available: true,
    inline_result: true,
    result_url: '/api/v1/transcriptions/quick-ui-test/result?format=txt',
    warnings: options.warnings ?? []
  };
  await page.route('**/api/v1/transcriptions**', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (request.method() === 'DELETE') {
      removed = true;
      return route.fulfill({ json: { ...status, status: 'deleted' } });
    }
    if (request.method() === 'POST') {
      starts += 1;
      uploadedBodies.push(request.postData() || '');
      expect(request.headers()['idempotency-key']).toBeTruthy();
      expect(request.headers()['content-type']).toContain(
        'multipart/form-data'
      );
      expect(request.postDataBuffer()?.byteLength).toBeGreaterThan(0);
      return route.fulfill({
        status: 202,
        json: {
          ...status,
          status: 'queued',
          result_available: false,
          warnings: []
        }
      });
    }
    if (url.pathname.endsWith('/result')) {
      const format = url.searchParams.get('format') || 'txt';
      requestedFormats.push(format);
      return route.fulfill({
        json: {
          format,
          content: texts[format],
          offset: 0,
          total_chars: texts[format].length,
          next_offset: null
        }
      });
    }
    return route.fulfill({ json: status });
  });
  return {
    starts: () => starts,
    removed: () => removed,
    requestedFormats,
    uploadedBodies
  };
}

// Holds the saved STT defaults until the test releases them, as a slow server
// would. The saved vocal isolation model shows whether defaults were applied.
async function holdSttDefaults(page: Page) {
  let release = () => {};
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route('**/api/v1/defaults/stt*', async (route) => {
    const response = await route.fetch();
    const payload = await response.json();
    await held;
    await route.fulfill({
      response,
      json: {
        ...payload,
        effective: {
          ...payload.effective,
          qwen_asr_model: 'qwen3_asr_0_6b',
          qwen_asr_backend: 'auto',
          transcription_vocal_isolation: 'htdemucs'
        }
      }
    });
  });
  return release;
}

async function chooseQwenSample(page: Page) {
  await page.getByLabel('Audio or video file', { exact: true }).setInputFiles({
    name: 'qwen-sample.wav',
    mimeType: 'audio/wav',
    buffer: Buffer.from('fixture audio')
  });
  await page
    .getByRole('combobox', { name: 'Transcription service', exact: true })
    .selectOption('qwen3');
  return page.getByRole('region', { name: 'Qwen3 transcription options' });
}

for (const outcome of ['arrive', 'fail'] as const) {
  test(`Transcribe waits for the language check's capabilities to ${outcome}`, async ({
    page
  }) => {
    await mockTranscription(page);
    let release = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    await page.route('**/api/v1/capabilities', async (route) => {
      await held;
      if (outcome === 'fail') await route.abort();
      else await route.fallback();
    });
    await signIn(page);
    await page
      .getByLabel('Audio or video file', { exact: true })
      .setInputFiles({
        name: 'meeting.wav',
        mimeType: 'audio/wav',
        buffer: Buffer.from('fixture audio')
      });
    const checking = page.getByRole('status').filter({
      hasText: 'Checking which languages the recognizers support'
    });
    const transcribe = page.getByRole('button', {
      name: 'Transcribe',
      exact: true
    });
    await expect(checking).toBeVisible();
    await expect(transcribe).toBeDisabled();
    release();
    // Without capabilities the server's own checks still apply.
    await expect(checking).toBeHidden();
    await expect(transcribe).toBeEnabled();
  });
}

test('Qwen quick transcription explains timing limits and submits local model and isolation choices', async ({
  page
}, testInfo) => {
  const mock = await mockTranscription(page);
  await signIn(page);
  await page.getByLabel('Audio or video file', { exact: true }).setInputFiles({
    name: 'qwen-sample.wav',
    mimeType: 'audio/wav',
    buffer: Buffer.from('fixture audio')
  });
  // Transcribe waits for the recognizers' language coverage; the server's
  // first capability probe can take a while on a loaded machine.
  await expect(
    page.getByText('Checking which languages the recognizers support')
  ).toBeHidden({ timeout: 60_000 });
  await page
    .getByRole('combobox', { name: 'Transcription service', exact: true })
    .selectOption('qwen3');
  const qwen = page.getByRole('region', {
    name: 'Qwen3 transcription options'
  });
  await expect(qwen).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Transcribe', exact: true })
  ).toBeEnabled();
  await qwen
    .getByRole('combobox', { name: 'Source language', exact: true })
    .selectOption('ar');
  await expect(
    page.getByRole('button', { name: 'Transcribe', exact: true })
  ).toBeEnabled();
  await page
    .getByRole('combobox', { name: 'Output format', exact: true })
    .selectOption('srt');
  await expect(page.getByRole('alert')).toContainText('word alignment');
  await expect(
    page.getByRole('button', { name: 'Transcribe', exact: true })
  ).toBeDisabled();
  await page
    .getByRole('combobox', { name: 'Output format', exact: true })
    .selectOption('txt');
  await qwen
    .getByRole('combobox', { name: 'Source language', exact: true })
    .selectOption('pl');
  await page
    .getByRole('combobox', { name: 'Output format', exact: true })
    .selectOption('srt');
  await expect(qwen.getByTestId('qwen-timing-explanation')).toContainText(
    'Canary CTC'
  );
  await page
    .getByRole('combobox', { name: 'Output format', exact: true })
    .selectOption('txt');
  await expect(qwen.getByTestId('qwen-timing-explanation')).toContainText(
    'No forced aligner is downloaded'
  );
  await qwen.getByLabel('Qwen model size').selectOption('qwen3_asr_1_7b');
  await qwen.getByText('Local processing settings', { exact: true }).click();
  await qwen.getByLabel('Compute backend').selectOption('cpu');
  await page
    .getByText('Audio preprocessing · optional', { exact: true })
    .click();
  await page
    .getByRole('combobox', { name: 'Vocal isolation', exact: true })
    .selectOption('mel_band_roformer');
  expect(mock.starts()).toBe(0);
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth
    )
  ).toBe(true);
  await page.screenshot({
    path: testInfo.outputPath('quick-qwen-mobile.png'),
    fullPage: true
  });
  await page.getByRole('button', { name: 'Transcribe', exact: true }).click();
  await expect(page.getByLabel('Transcript', { exact: true })).toHaveValue(
    'Hello from a temporary transcription.'
  );
  expect(mock.starts()).toBe(1);
  expect(mock.uploadedBodies[0]).toContain('"engine":"qwen3"');
  expect(mock.uploadedBodies[0]).toContain('"language":"pl"');
  expect(mock.uploadedBodies[0]).toContain('"qwen_asr_model":"qwen3_asr_1_7b"');
  expect(mock.uploadedBodies[0]).toContain('"compute_backend":"cpu"');
  expect(mock.uploadedBodies[0]).toContain(
    '"transcription_vocal_isolation":"mel_band_roformer"'
  );
});

test('late saved defaults keep Qwen choices made while they load', async ({
  page
}) => {
  const mock = await mockTranscription(page);
  const releaseDefaults = await holdSttDefaults(page);
  await signIn(page);
  const qwen = await chooseQwenSample(page);
  await qwen.getByLabel('Qwen model size').selectOption('qwen3_asr_1_7b');
  await qwen.getByText('Local processing settings', { exact: true }).click();
  await qwen.getByLabel('Compute backend').selectOption('cpu');
  releaseDefaults();
  // The untouched vocal isolation setting still takes the saved default.
  await expect(
    page.getByText('Audio preprocessing · vocal isolation enabled', {
      exact: true
    })
  ).toBeVisible();
  await expect(qwen.getByLabel('Qwen model size')).toHaveValue(
    'qwen3_asr_1_7b'
  );
  await expect(qwen.getByLabel('Compute backend')).toHaveValue('cpu');
  await page.getByRole('button', { name: 'Transcribe', exact: true }).click();
  await expect(page.getByLabel('Transcript', { exact: true })).toHaveValue(
    'Hello from a temporary transcription.'
  );
  expect(mock.starts()).toBe(1);
  expect(mock.uploadedBodies[0]).toContain('"qwen_asr_model":"qwen3_asr_1_7b"');
  expect(mock.uploadedBodies[0]).toContain('"compute_backend":"cpu"');
  expect(mock.uploadedBodies[0]).toContain(
    '"transcription_vocal_isolation":"htdemucs"'
  );
});

test('an upload before saved defaults load leaves untouched options to the server', async ({
  page
}) => {
  const mock = await mockTranscription(page);
  const releaseDefaults = await holdSttDefaults(page);
  await signIn(page);
  const qwen = await chooseQwenSample(page);
  // Untouched controls claim no setting until the saved defaults arrive.
  await expect(qwen.getByLabel('Qwen model size')).toHaveValue('');
  await expect(qwen.getByLabel('Compute backend')).toHaveValue('');
  await page
    .getByText('Audio preprocessing · optional', { exact: true })
    .click();
  await expect(
    page.getByRole('combobox', { name: 'Vocal isolation', exact: true })
  ).toHaveValue('');
  await qwen.getByLabel('Qwen model size').selectOption('qwen3_asr_1_7b');
  await page.getByRole('button', { name: 'Transcribe', exact: true }).click();
  await expect(page.getByLabel('Transcript', { exact: true })).toHaveValue(
    'Hello from a temporary transcription.'
  );
  expect(mock.starts()).toBe(1);
  expect(mock.uploadedBodies[0]).toContain('"qwen_asr_model":"qwen3_asr_1_7b"');
  expect(mock.uploadedBodies[0]).not.toContain('compute_backend');
  expect(mock.uploadedBodies[0]).not.toContain('transcription_vocal_isolation');
  releaseDefaults();
  await expect(
    page.getByText('Audio preprocessing · vocal isolation enabled', {
      exact: true
    })
  ).toBeVisible();
  await expect(qwen.getByLabel('Qwen model size')).toHaveValue(
    'qwen3_asr_1_7b'
  );
});

test('a retry resends the failed attempt unchanged when saved defaults arrive meanwhile', async ({
  page
}) => {
  const mock = await mockTranscription(page);
  const releaseDefaults = await holdSttDefaults(page);
  const attempts: { key: string; options: string }[] = [];
  let failNext = true;
  await page.route('**/api/v1/transcriptions**', async (route) => {
    const request = route.request();
    if (request.method() !== 'POST') return route.fallback();
    attempts.push({
      key: request.headers()['idempotency-key'] ?? '',
      options: /\{"format"[^}]*\}/.exec(request.postData() || '')?.[0] ?? ''
    });
    if (!failNext) return route.fallback();
    failNext = false;
    return route.abort('failed');
  });
  await signIn(page);
  await chooseQwenSample(page);
  await page.getByRole('button', { name: 'Transcribe', exact: true }).click();
  await expect(
    page.getByText(/Retry with the same file and options/)
  ).toBeVisible();
  // The controls now show the saved values; the retry must not send them.
  releaseDefaults();
  await expect(
    page.getByText('Audio preprocessing · vocal isolation enabled', {
      exact: true
    })
  ).toBeVisible();
  await page.getByRole('button', { name: 'Transcribe', exact: true }).click();
  await expect(page.getByLabel('Transcript', { exact: true })).toHaveValue(
    'Hello from a temporary transcription.'
  );
  expect(mock.starts()).toBe(1);
  expect(attempts).toHaveLength(2);
  expect(attempts[1]).toEqual(attempts[0]);
  expect(attempts[0].key).toBeTruthy();
  expect(attempts[0].options).toContain('"engine":"qwen3"');
  expect(attempts[0].options).not.toContain('transcription_vocal_isolation');
});

test('changing the format after a result starts a new transcription request', async ({
  page
}) => {
  const mock = await mockTranscription(page);
  const keys: string[] = [];
  await page.route('**/api/v1/transcriptions**', async (route) => {
    const request = route.request();
    if (request.method() === 'POST')
      keys.push(request.headers()['idempotency-key'] ?? '');
    return route.fallback();
  });
  await signIn(page);
  await page.getByLabel('Audio or video file', { exact: true }).setInputFiles({
    name: 'sample.wav',
    mimeType: 'audio/wav',
    buffer: Buffer.from('fixture audio')
  });
  const transcribe = page.getByRole('button', {
    name: 'Transcribe',
    exact: true
  });
  const transcript = page.getByLabel('Transcript', { exact: true });
  await transcribe.click();
  await expect(transcript).toHaveValue('Hello from a temporary transcription.');
  await page.getByLabel('Output format').selectOption('json');
  await expect(transcript).toHaveValue(/pandrator.transcript.v1/);
  await transcribe.click();
  await expect.poll(() => mock.starts()).toBe(2);
  expect(keys).toHaveLength(2);
  expect(keys[1]).not.toBe(keys[0]);
  expect(mock.uploadedBodies[0]).toContain('"format":"txt"');
  expect(mock.uploadedBodies[1]).toContain('"format":"json"');
});

test('a failed upload still supersedes restoring an earlier transcription', async ({
  page
}) => {
  await mockTranscription(page);
  await signIn(page);
  let releaseRestore = () => {};
  const restoreHeld = new Promise<void>((resolve) => {
    releaseRestore = resolve;
  });
  await page.route('**/api/v1/transcriptions/earlier-job**', async (route) => {
    await restoreHeld;
    await route.fulfill({
      json: {
        id: 'earlier-job',
        job_id: 'earlier',
        status: 'running',
        progress: 0.4,
        progress_detail: 'Earlier transcription running',
        expires_at: new Date(Date.now() + 3600000).toISOString(),
        format: 'txt',
        result_available: false
      }
    });
  });
  await page.route('**/api/v1/transcriptions', (route) =>
    route.request().method() === 'POST'
      ? route.abort('failed')
      : route.fallback()
  );
  await page.goto('/transcribe?id=earlier-job');
  await page.getByLabel('Audio or video file', { exact: true }).setInputFiles({
    name: 'sample.wav',
    mimeType: 'audio/wav',
    buffer: Buffer.from('fixture audio')
  });
  await page.getByRole('button', { name: 'Transcribe', exact: true }).click();
  await expect(
    page.getByText(/Retry with the same file and options/)
  ).toBeVisible();
  const restored = page.waitForResponse((response) =>
    response.url().includes('/api/v1/transcriptions/earlier-job')
  );
  releaseRestore();
  await restored;
  // Allow a stale restore time to apply before checking that it did not.
  await page.waitForTimeout(500);
  await expect(page.getByText('Earlier transcription running')).toHaveCount(0);
  await expect(
    page.getByRole('button', { name: 'Transcribe', exact: true })
  ).toBeEnabled();
});

test('coming back before an upload has ended still shows its transcript', async ({
  page
}) => {
  await mockTranscription(page);
  await signIn(page);
  let finishUpload = () => {};
  const uploadHeld = new Promise<void>((resolve) => {
    finishUpload = resolve;
  });
  await page.route('**/api/v1/transcriptions', async (route) => {
    if (route.request().method() === 'POST') await uploadHeld;
    await route.fallback();
  });
  await page.getByLabel('Audio or video file', { exact: true }).setInputFiles({
    name: 'sample.wav',
    mimeType: 'audio/wav',
    buffer: Buffer.from('fixture audio')
  });
  await page.getByRole('button', { name: 'Transcribe', exact: true }).click();
  await page.getByRole('link', { name: 'Home', exact: true }).click();
  await page
    .getByRole('alertdialog', { name: 'Leave during the upload?' })
    .getByRole('button', { name: 'Leave' })
    .click();
  await expect(page).not.toHaveURL(/transcribe/);
  await page
    .getByRole('link', { name: 'Quick Transcribe', exact: true })
    .click();
  const transcript = page.getByRole('textbox', { name: 'Transcript' });
  await expect(transcript).toHaveCount(0);
  finishUpload();
  await expect(transcript).toHaveValue('Hello from a temporary transcription.');
});

test('upload, switch formats, reload result and delete without a project', async ({
  page
}) => {
  const mock = await mockTranscription(page);
  await signIn(page);
  await page.getByLabel('Audio or video file', { exact: true }).setInputFiles({
    name: 'sample.wav',
    mimeType: 'audio/wav',
    buffer: Buffer.from('fixture audio')
  });
  await page.getByRole('button', { name: 'Transcribe', exact: true }).click();
  await expect(page.getByLabel('Transcript', { exact: true })).toHaveValue(
    'Hello from a temporary transcription.'
  );
  await expect(page).toHaveURL(/id=quick-ui-test/);
  await page.getByLabel('Output format').selectOption('srt');
  await expect(page.getByLabel('Transcript', { exact: true })).toHaveValue(
    /00:00:00,000/
  );
  await expect(
    page.getByRole('link', { name: 'Download .srt' })
  ).toHaveAttribute('href', /format=srt/);
  await page.getByLabel('Output format').selectOption('json');
  await expect(page.getByLabel('Transcript', { exact: true })).toHaveValue(
    /pandrator.transcript.v1/
  );
  expect(mock.starts()).toBe(1);
  expect(mock.requestedFormats).toEqual(['txt', 'srt', 'json']);
  const scan = await new AxeBuilder({ page }).include('main').analyze();
  expect(scan.violations).toEqual([]);
  await page.screenshot({
    path: test.info().outputPath('pandrator-quick-transcribe-desktop.png'),
    fullPage: true
  });
  await page.reload();
  await expect(page.getByLabel('Transcript', { exact: true })).toHaveValue(
    'Hello from a temporary transcription.'
  );
  expect(mock.starts()).toBe(1);
  await page.getByRole('button', { name: 'Delete now' }).click();
  await expect(
    page.getByText('Temporary transcription deleted.')
  ).toBeVisible();
  expect(mock.removed()).toBe(true);
  await expect(page).not.toHaveURL(/id=/);
});

test('a mixed-language warning is announced with the finished transcript', async ({
  page
}) => {
  const warning =
    'Parts of this recording seem to be in English and parts in Polish, but it was transcribed as one language, so the Polish parts may be wrong.';
  await mockTranscription(page, { warnings: [warning] });
  await signIn(page);
  // The region is on the page, empty, before anything is transcribed, so
  // a screen reader announces the warning when it arrives.
  const warnings = page.getByRole('status', {
    name: 'Transcription warnings'
  });
  await expect(warnings).toBeAttached();
  await expect(warnings).toBeEmpty();
  await page.getByLabel('Audio or video file', { exact: true }).setInputFiles({
    name: 'sample.wav',
    mimeType: 'audio/wav',
    buffer: Buffer.from('fixture audio')
  });
  await page.getByRole('button', { name: 'Transcribe', exact: true }).click();
  await expect(page.getByLabel('Transcript', { exact: true })).toHaveValue(
    'Hello from a temporary transcription.'
  );
  await expect(warnings).toContainText(warning);
  const scan = await new AxeBuilder({ page }).include('main').analyze();
  expect(scan.violations).toEqual([]);
  // Reopening the finished transcription fills the same region after load.
  await page.reload();
  await expect(warnings).toContainText(warning);
});

test('record, preview and transcribe on a narrow screen', async ({ page }) => {
  const mock = await mockTranscription(page);
  await signIn(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole('button', { name: 'Record audio', exact: true }).click();
  await page
    .getByRole('button', { name: 'Record audio', exact: true })
    .last()
    .click();
  await expect(
    page.getByRole('button', { name: 'Stop recording' })
  ).toBeVisible();
  await page.waitForTimeout(600);
  await page.getByRole('button', { name: 'Stop recording' }).click();
  await expect(page.getByLabel('Preview source recording')).toBeVisible();
  expect(mock.starts()).toBe(0);
  await page.getByRole('button', { name: 'Transcribe', exact: true }).click();
  await expect(page.getByLabel('Transcript', { exact: true })).toHaveValue(
    'Hello from a temporary transcription.'
  );
  expect(mock.starts()).toBe(1);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth
    )
  ).toBe(true);
  await page.screenshot({
    path: test.info().outputPath('pandrator-quick-transcribe-mobile.png'),
    fullPage: true
  });
});

test('microphone denial leaves file upload usable', async ({ page }) => {
  await signIn(page);
  await page.evaluate(() => {
    navigator.mediaDevices.getUserMedia = async () => {
      throw new DOMException('Microphone permission denied', 'NotAllowedError');
    };
  });
  await page.getByRole('button', { name: 'Record audio', exact: true }).click();
  await page
    .getByRole('button', { name: 'Record audio', exact: true })
    .last()
    .click();
  await expect(page.getByRole('alert')).toContainText(
    'Microphone permission denied'
  );
  await page.getByRole('button', { name: 'Upload a file' }).click();
  await expect(
    page.getByLabel('Audio or video file', { exact: true })
  ).toBeEnabled();
});

async function recordClip(page: Page) {
  await page.getByRole('button', { name: 'Record audio', exact: true }).click();
  await page
    .getByRole('button', { name: 'Record audio', exact: true })
    .last()
    .click();
  await expect(
    page.getByRole('button', { name: 'Stop recording' })
  ).toBeVisible();
}

test('leaving asks while a recording runs or waits, and not after it was transcribed', async ({
  page
}) => {
  await mockTranscription(page);
  await signIn(page);
  await recordClip(page);
  const home = page.getByRole('link', { name: 'Home', exact: true }).first();
  await home.click();
  const question = page.getByRole('alertdialog', {
    name: 'Discard this recording?'
  });
  await expect(question).toContainText('You are still recording');
  await question.getByRole('button', { name: 'Stay here' }).click();
  await page.waitForTimeout(400);
  await page.getByRole('button', { name: 'Stop recording' }).click();
  await expect(page.getByLabel('Preview source recording')).toBeVisible();

  await home.click();
  await expect(question).toContainText('has not been transcribed yet');
  await question.getByRole('button', { name: 'Stay here' }).click();
  await expect(page).toHaveURL(/\/transcribe/);
  await expect(page.getByLabel('Preview source recording')).toBeVisible();

  await page.getByRole('button', { name: 'Transcribe', exact: true }).click();
  await expect(page.getByLabel('Transcript', { exact: true })).toHaveValue(
    'Hello from a temporary transcription.'
  );
  await home.click();
  await expect(question).toHaveCount(0);
  await expect(page).not.toHaveURL(/\/transcribe/);

  // The menu entry has no address of a job, and still leads back to it.
  await page
    .getByRole('link', { name: 'Quick Transcribe', exact: true })
    .click();
  await expect(page.getByLabel('Transcript', { exact: true })).toHaveValue(
    'Hello from a temporary transcription.'
  );
  await expect(page).toHaveURL(/id=quick-ui-test/);
});

test('a recording can be discarded on leaving', async ({ page }) => {
  await mockTranscription(page);
  await signIn(page);
  await recordClip(page);
  await page.waitForTimeout(400);
  await page.getByRole('button', { name: 'Stop recording' }).click();
  await expect(page.getByLabel('Preview source recording')).toBeVisible();
  await page.getByRole('link', { name: 'Home', exact: true }).first().click();
  await page
    .getByRole('alertdialog')
    .getByRole('button', { name: 'Leave and discard' })
    .click();
  await expect(page).not.toHaveURL(/\/transcribe/);
});

test('a new file puts the earlier transcript aside, and the same file can be done again', async ({
  page
}) => {
  const mock = await mockTranscription(page);
  const keys: string[] = [];
  await page.route('**/api/v1/transcriptions', (route) => {
    if (route.request().method() === 'POST')
      keys.push(route.request().headers()['idempotency-key'] ?? '');
    return route.fallback();
  });
  await signIn(page);
  const source = page.getByLabel('Audio or video file', { exact: true });
  const pick = (name: string) =>
    source.setInputFiles({
      name,
      mimeType: 'audio/wav',
      buffer: Buffer.from('fixture audio')
    });
  const transcribe = page.getByRole('button', {
    name: 'Transcribe',
    exact: true
  });
  const transcript = page.getByLabel('Transcript', { exact: true });
  await pick('first.wav');
  await transcribe.click();
  await expect(transcript).toHaveValue('Hello from a temporary transcription.');
  await transcribe.click();
  await expect.poll(() => mock.starts()).toBe(2);
  await expect(transcript).toHaveValue('Hello from a temporary transcription.');
  expect(keys[1]).not.toBe(keys[0]);

  await pick('second.wav');
  await expect(transcript).toHaveCount(0);
  await expect(page.getByText('second.wav')).toBeVisible();
  await page.getByRole('button', { name: 'Open it' }).click();
  await expect(transcript).toHaveValue('Hello from a temporary transcription.');
  await expect(page.getByText('second.wav')).toHaveCount(0);
});

test('an earlier transcript does not count as the one of a new recording', async ({
  page
}) => {
  await mockTranscription(page);
  await signIn(page);
  await recordClip(page);
  await page.waitForTimeout(400);
  await page.getByRole('button', { name: 'Stop recording' }).click();
  await page.getByRole('button', { name: 'Transcribe', exact: true }).click();
  await expect(page.getByLabel('Transcript', { exact: true })).toHaveValue(
    'Hello from a temporary transcription.'
  );

  await page.route('**/api/v1/transcriptions', (route) =>
    route.request().method() === 'POST'
      ? route.abort('failed')
      : route.fallback()
  );
  await page
    .getByRole('button', { name: 'Record audio', exact: true })
    .last()
    .click();
  await page.waitForTimeout(400);
  await page.getByRole('button', { name: 'Stop recording' }).click();
  await page.getByRole('button', { name: 'Transcribe', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('Retry with the same');
  await expect(page.getByText('Your earlier transcript')).toHaveCount(0);
  await page.getByRole('link', { name: 'Home', exact: true }).first().click();
  await expect(
    page.getByRole('alertdialog', { name: 'Discard this recording?' })
  ).toBeVisible();
});

import { Buffer } from 'node:buffer';
import { expect, test, type Page } from '@playwright/test';

type Summary = {
  state: 'ready' | 'missing' | 'unknown';
  by: { id: string; name: string; place: string }[];
};
const missing: Summary = { state: 'missing', by: [] };
const account: Summary = {
  state: 'ready',
  by: [{ id: 'elevenlabs', name: 'ElevenLabs', place: 'account' }]
};

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(
    page.getByRole('heading', { name: 'Create a project' })
  ).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
}

/** What the server says about the setup; change it and load a page again. */
async function answerWith(page: Page) {
  const setup = {
    speech: missing,
    transcription: missing,
    language_model: missing,
    manager: { configured: true },
    workspace_id: 'workspace',
    can_manage: true,
    can_refresh: true
  };
  await page.route('**/api/v1/readiness*', (route) =>
    route.fulfill({ json: setup })
  );
  return setup;
}

for (const width of [1280, 390]) {
  test(`Home asks who will read until something can, at ${width}px`, async ({
    page
  }) => {
    await page.setViewportSize({ width, height: 844 });
    const setup = await answerWith(page);
    await signIn(page);
    const question = page.getByRole('region', {
      name: 'Choose who will read'
    });
    await expect(question.getByRole('link')).toHaveCount(3);
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= window.innerWidth
      )
    ).toBeTruthy();

    // One connected service answers the question, whatever is installed here.
    setup.speech = account;
    await page.reload();
    await expect(
      page.getByRole('heading', { name: 'Recent projects' })
    ).toBeVisible();
    await expect(question).toHaveCount(0);

    // A Manager that has not answered yet is no reason to ask.
    setup.speech = { state: 'unknown', by: [] };
    const asked = page.waitForResponse('**/api/v1/readiness*');
    await page.reload();
    await asked;
    await expect(question).toHaveCount(0);
  });
}

test('somebody who may not connect a service is told whom to ask', async ({
  page
}) => {
  const setup = await answerWith(page);
  setup.can_manage = false;
  await signIn(page);
  const question = page.getByRole('region', { name: 'Choose who will read' });
  await expect(
    question.getByText('or an Administrator can add one')
  ).toBeVisible();
  await expect(question.getByRole('link')).toHaveCount(0);
});

test('the setup list says what is ready and leads to what is not', async ({
  page
}) => {
  const setup = await answerWith(page);
  setup.speech = account;
  await signIn(page);
  await page.goto('/?setup=1');
  const list = page.getByRole('dialog', { name: 'Set up Pandrator' });
  await expect(list.getByText('ElevenLabs with your account')).toBeVisible();
  await expect(
    list.getByRole('region', { name: 'Who transcribes' }).getByRole('link')
  ).toHaveCount(2);

  await list
    .getByRole('link', { name: /An account with a transcription service/ })
    .click();
  await expect(page).toHaveURL(/tab=external&service=stt/);
  await expect(
    page.getByText('Return to setup', { exact: true })
  ).toBeVisible();
  await page.getByRole('link', { name: 'Continue setup' }).click();
  await expect(list).toBeVisible();
  await list.getByRole('button', { name: 'Close setup checklist' }).click();
  await expect(list).toBeHidden();
  await expect(page).toHaveURL(/\/$/);
});

test('the services page follows its address, and writes the open tab there', async ({
  page
}) => {
  await signIn(page);
  await page.goto('/providers?tab=external');
  await expect(
    page.getByRole('heading', { name: 'Other speech services' })
  ).toBeVisible();
  await page
    .getByRole('button', { name: 'LLM providers', exact: true })
    .click();
  await expect(page).toHaveURL(/tab=llm/);
  await page.reload();
  await expect(
    page.getByRole('heading', { name: 'LLM connections and models' })
  ).toBeVisible();
  // A link on this page to another of its tabs, as in the banner of an installation.
  await page.evaluate(() => {
    const link = document.createElement('a');
    link.href = '/providers?tab=local';
    link.textContent = 'View details';
    document.querySelector('main')!.append(link);
  });
  await page.getByRole('link', { name: 'View details' }).click();
  await expect(
    page.getByRole('heading', { name: 'Install and run speech providers' })
  ).toBeVisible();
});

test('a failed first load says so instead of showing an empty library', async ({
  page
}) => {
  let failing = true;
  await signIn(page);
  // It works from the press on, not before: the page also loads again by itself.
  await page.exposeFunction('pressed', () => {
    failing = false;
  });
  await page.addInitScript(() =>
    document.addEventListener(
      'pointerdown',
      () => (window as unknown as { pressed: () => void }).pressed(),
      true
    )
  );
  await page.route('**/api/v1/events/snapshot*', (route) =>
    failing
      ? route.fulfill({
          status: 500,
          json: { error: { code: 'internal', message: 'The disk is busy.' } }
        })
      : route.fallback()
  );
  await page.reload();
  const again = page.getByRole('main').getByRole('button', {
    name: 'Try again'
  });
  await expect(again.first()).toBeVisible();
  await expect(page.getByText('No projects yet')).toHaveCount(0);
  const loaded = page.waitForResponse(
    (response) =>
      response.url().includes('/api/v1/events/snapshot') && response.ok()
  );
  await again.first().click();
  await loaded;
  await expect(again).toHaveCount(0);
  await expect(page.getByText(/could not be loaded/)).toHaveCount(0);
});

test('Transcribe says before the upload that nothing can transcribe', async ({
  page
}) => {
  await signIn(page);
  const answer = {
    state: 'missing',
    code: 'engine_missing',
    message: 'No transcription engine is installed on this computer yet.',
    engine: 'auto',
    engine_name: '',
    download: false,
    alternatives: [
      {
        id: 'azure_mai_transcribe_2_5',
        name: 'Azure Speech',
        place: 'account'
      }
    ]
  };
  await page.route('**/api/v1/transcription-readiness*', (route) => {
    const { settings } = route.request().postDataJSON();
    return route.fulfill({
      json: settings.stt_engine
        ? { ...answer, state: 'ready', code: '', alternatives: [] }
        : answer
    });
  });
  await page.goto('/transcribe');
  await page.locator('input[type=file]').setInputFiles({
    name: 'talk.wav',
    mimeType: 'audio/wav',
    buffer: Buffer.from('RIFF')
  });
  const check = page.getByRole('status', { name: 'Transcription check' });
  await expect(check.getByText(/No transcription engine/)).toBeVisible();
  await expect(
    check.getByRole('link', { name: 'Install an engine' })
  ).toHaveAttribute('href', '/providers?tab=local#component-crispasr');
  const start = page.getByRole('button', { name: 'Transcribe', exact: true });
  await expect(start).toBeDisabled();

  // A paid service is used only when somebody presses for it.
  await check
    .getByRole('button', { name: /Use Azure Speech \(your recording is sent/ })
    .click();
  await expect(start).toBeEnabled();
});

test('nothing is uploaded before the check has answered, or because it failed', async ({
  page
}) => {
  await signIn(page);
  let answer = () => {};
  const held = new Promise<void>((resolve) => (answer = resolve));
  await page.route('**/api/v1/transcription-readiness*', async (route) => {
    await held;
    await route.fulfill({ status: 500, json: { error: { message: 'Busy.' } } });
  });
  await page.goto('/transcribe');
  await page.locator('input[type=file]').setInputFiles({
    name: 'talk.wav',
    mimeType: 'audio/wav',
    buffer: Buffer.from('RIFF')
  });
  const start = page.getByRole('button', { name: 'Transcribe', exact: true });
  await expect(page.getByText(/Checking which languages/)).toHaveCount(0);
  await expect(start).toBeDisabled();
  // The start itself is checked too, so a check that failed holds nothing up.
  answer();
  await expect(start).toBeEnabled();
  await expect(
    page.getByText(
      'could not find out whether everything for the transcription'
    )
  ).toBeVisible();
});

test('a new project and its overview offer an engine that is ready', async ({
  page
}) => {
  await signIn(page);
  let engine = '';
  const answer = () => ({
    state: engine ? 'ready' : 'missing',
    code: engine ? '' : 'engine_missing',
    message: engine
      ? ''
      : 'No transcription engine is installed on this computer yet.',
    engine: engine || 'auto',
    engine_name: engine ? 'Azure Speech' : '',
    download: false,
    alternatives: engine
      ? []
      : [
          {
            id: 'azure_mai_transcribe_2_5',
            name: 'Azure Speech',
            place: 'account'
          }
        ]
  });
  await page.route('**/api/v1/transcription-readiness*', (route) =>
    route.fulfill({ json: answer() })
  );
  await page.goto('/');
  await page.getByRole('button', { name: /^Create subtitles/ }).click();
  const wizard = page.getByRole('dialog');
  await expect(
    wizard.getByText(/A subtitle file \(SRT or WebVTT\) needs none/)
  ).toBeVisible();
  await wizard.getByRole('button', { name: /Use Azure Speech/ }).click();
  await expect(
    wizard.getByText('Azure Speech will transcribe this project.')
  ).toBeVisible();
  await page.keyboard.press('Escape');

  const csrf = (await (await page.request.get('/api/v1/auth/status')).json())
    .csrf_token;
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': csrf },
    data: {
      name: `Engine offer ${crypto.randomUUID()}`,
      workflow_kind: 'subtitles',
      included_stages: ['transcribe', 'export']
    }
  });
  expect(created.ok()).toBeTruthy();
  const session = await created.json();
  await page.route(
    `**/api/v1/sessions/${session.id}/transcription-readiness`,
    (route) => route.fulfill({ json: { answer: answer() } })
  );
  await page.goto(`/sessions/${session.id}`);
  const check = page.getByRole('status', { name: 'Transcription check' });
  await expect(check.getByText(/No transcription engine/)).toBeVisible();
  const saved = page.waitForResponse(
    (response) =>
      response.url().includes(`/sessions/${session.id}/settings/stt`) &&
      response.request().method() !== 'GET'
  );
  engine = 'azure_mai_transcribe_2_5';
  await check.getByRole('button', { name: /Use Azure Speech/ }).click();
  expect((await saved).request().postData()).toContain(engine);
  await expect(check.getByText(/No transcription engine/)).toHaveCount(0);
});

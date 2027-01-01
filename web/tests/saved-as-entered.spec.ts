import { expect, test, type Page } from '@playwright/test';

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
}

async function mutationHeaders(page: Page) {
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  return { 'X-CSRF-Token': auth.csrf_token };
}

test('the price of a language model is saved, and can be taken out again', async ({
  page
}) => {
  await signIn(page);
  const headers = await mutationHeaders(page);
  const label = `Prices ${crypto.randomUUID()}`;
  const created = await page.request.post('/api/v1/providers', {
    headers,
    data: {
      provider_key: 'openai',
      label,
      base_url: 'http://127.0.0.1:9/v1'
    }
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const provider = await created.json();
  const added = await page.request.post(
    `/api/v1/providers/${provider.id}/models`,
    { headers, data: { model_id: 'priced-model' } }
  );
  expect(added.ok(), await added.text()).toBeTruthy();
  const stored = async () =>
    (
      await (
        await page.request.get(`/api/v1/providers/${provider.id}/models`)
      ).json()
    ).items[0];

  await page.goto('/providers?tab=llm');
  const card = page.locator('section').filter({ hasText: label }).last();
  const open = card.getByRole('button', { name: 'Settings for priced-model' });
  await card.locator('.provider-summary').click();
  await open.click();
  const dialog = page.getByRole('dialog');
  await dialog
    .getByLabel('Input USD / million', { exact: false })
    .first()
    .fill('1.25');
  await dialog.getByLabel('Temperature').fill('0.7');
  await dialog.getByRole('button', { name: 'Save model defaults' }).click();
  await expect(page.getByText('Model defaults saved.')).toBeVisible();
  expect(await stored()).toMatchObject({
    input_cost_per_million: 1.25,
    default_temperature: 0.7
  });

  await open.click();
  await dialog.getByLabel('Temperature').fill('');
  await dialog.getByRole('button', { name: 'Save model defaults' }).click();
  await expect(dialog).toHaveCount(0);
  await expect
    .poll(async () => (await stored()).default_temperature)
    .toBeNull();
  expect((await stored()).input_cost_per_million).toBe(1.25);
});

test('folders for assistants cannot be saved before they were read', async ({
  page
}) => {
  await signIn(page);
  let working = false;
  let saves = 0;
  await page.route('**/api/v1/automation/local-paths', (route) => {
    if (route.request().method() !== 'GET') saves += 1;
    return working
      ? route.fulfill({
          json: {
            source_roots: [{ name: 'home', path: '/home/reader' }],
            output_root: null
          }
        })
      : route.fulfill({
          status: 503,
          json: { error: { code: 'manager_away', message: 'Not reachable' } }
        });
  });
  await page.route('**/api/v1/automation/assistants', (route) =>
    route.fulfill({
      json: {
        here: true,
        ready: false,
        reason: 'Start Pandrator once.',
        programs: [],
        remote: null,
        calls: [],
        folders: true
      }
    })
  );
  await page.goto('/settings/assistants');
  const save = page.getByRole('button', { name: 'Save folders' });
  await save.scrollIntoViewIfNeeded();
  const retry = page.getByRole('button', { name: 'Try again' });
  await expect(retry).toBeVisible();
  await expect(save).toBeDisabled();
  working = true;
  await retry.click();
  await expect(page.getByPlaceholder('home', { exact: true })).toHaveValue(
    'home'
  );
  await expect(save).toBeEnabled();
  expect(saves).toBe(0);
});

test('an audiobook has a language from both entrances, a subtitle project none', async ({
  page
}) => {
  await signIn(page);
  const dialog = page.getByRole('dialog');
  const language = dialog.getByLabel('Narration language');
  const captions = '1\n00:00:01,000 --> 00:00:03,000\nEs war einmal.\n';
  const toPlan = async (text = 'Es war einmal.') => {
    await dialog.getByRole('button', { name: /^Paste/ }).click();
    await dialog.getByPlaceholder('Paste text here…').fill(text);
    await dialog.getByRole('button', { name: 'Continue' }).click();
  };
  await page
    .locator('main')
    .getByRole('button', { name: /audiobook/i })
    .first()
    .click();
  await toPlan();
  await expect(language).toHaveValue('en');

  await page.goto('/');
  await page.getByRole('button', { name: 'New project' }).first().click();
  await dialog.getByRole('button', { name: /Generate an audiobook/ }).click();
  await toPlan();
  await expect(language).toHaveValue('en');

  await page.goto('/');
  await page.getByRole('button', { name: 'New project' }).first().click();
  await dialog
    .getByRole('button', { name: /subtitles/i })
    .first()
    .click();
  await toPlan(captions);
  const source = dialog.getByRole('combobox', {
    name: 'Source language',
    exact: true
  });
  await expect(source).toHaveValue('auto');
  await source.selectOption('en');
  await dialog.getByLabel('Translation workflow').selectOption('single');
  await expect(dialog.getByRole('alert')).toContainText(
    'already in this language'
  );
  await expect(dialog.getByRole('button', { name: 'Review' })).toBeDisabled();
  await dialog.getByLabel('Target language').selectOption('de');
  await expect(dialog.getByRole('button', { name: 'Review' })).toBeEnabled();

  // English was chosen here, so another kind of project keeps it.
  const kinds = dialog.getByRole('button', { name: /Create a voiceover/ });
  while (!(await kinds.isVisible()))
    await dialog.getByRole('button', { name: 'Back', exact: true }).click();
  await kinds.click();
  await toPlan(captions);
  await expect(source).toHaveValue('en');
});

test('Translate asks for the language that nobody chose', async ({ page }) => {
  await signIn(page);
  const headers = await mutationHeaders(page);
  const created = await page.request.post('/api/v1/sessions', {
    headers,
    data: {
      name: `Ask for the language ${crypto.randomUUID()}`,
      interface_mode: 'simple',
      workflow_kind: 'subtitles',
      source_language: 'en',
      included_stages: ['export']
    }
  });
  expect(created.ok()).toBeTruthy();
  const session = await created.json();
  const srt = '1\n00:00:00,000 --> 00:00:02,000\nThe door stays shut.\n';
  const uploaded = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: session.id,
      purpose: 'source',
      file: {
        name: 'captions.srt',
        mimeType: 'application/x-subrip',
        buffer: Buffer.from(srt)
      }
    }
  });
  expect(uploaded.ok(), await uploaded.text()).toBeTruthy();
  const started: Record<string, unknown>[] = [];
  await page.route(
    `**/api/v1/sessions/${session.id}/stages/translate/run*`,
    (route) => {
      started.push(route.request().postDataJSON());
      return route.fulfill({
        status: 202,
        json: { id: 'job', status: 'queued' }
      });
    }
  );
  await page.goto(`/sessions/${session.id}`);
  const card = page.locator('[data-simple-stage="translate"]');
  await card.getByRole('button', { name: 'Continue' }).click();
  const dialog = page.getByRole('dialog', { name: 'Translate into' });
  await expect(dialog).toContainText('The source is in English');
  const go = dialog.getByRole('button', { name: 'Translate', exact: true });
  await expect(go).toBeDisabled();
  await dialog
    .getByLabel('Target language', { exact: true })
    .selectOption('en');
  await expect(dialog.getByRole('alert')).toContainText(
    'already in this language'
  );
  await expect(go).toBeDisabled();
  expect(started).toHaveLength(0);
  await dialog
    .getByLabel('Target language', { exact: true })
    .selectOption('de');
  await go.click();
  await expect(dialog).toHaveCount(0);
  await expect.poll(() => started.length).toBe(1);
  // The run takes what is saved, and that is the language chosen here.
  const saved = await (
    await page.request.get(
      `/api/v1/sessions/${session.id}/settings/translation`
    )
  ).json();
  expect(saved.override.target_language).toBe('de');
});

test('a pronunciation is kept for one project and found again', async ({
  page
}) => {
  await signIn(page);
  const headers = await mutationHeaders(page);
  const mark = crypto.randomUUID().slice(0, 8);
  const created = await page.request.post('/api/v1/sessions', {
    headers,
    data: { name: `Book ${mark}`, workflow_kind: 'audiobook' }
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  await page.goto('/pronunciations');
  const editor = page.getByRole('dialog');
  const add = async (phonetic: string) => {
    await page.getByRole('button', { name: 'Add pronunciation' }).click();
    await editor.getByLabel('Written form').fill(`Imaoka ${mark}`);
    await editor.getByLabel('Structured pronunciation').fill(phonetic);
    await editor.getByLabel('Scope').selectOption({ label: 'One project' });
    await editor.getByRole('combobox', { name: 'Project' }).selectOption({
      label: `Book ${mark}`
    });
    await editor.getByRole('button', { name: 'Save pronunciation' }).click();
  };
  await add('ee-mah-oh-kah');
  await expect(editor).toHaveCount(0);

  await page.getByLabel('Scope filter').selectOption({ label: 'Project' });
  await page.getByRole('button', { name: 'Filter' }).click();
  const entry = page.locator('article').filter({ hasText: `Imaoka ${mark}` });
  await expect(entry).toContainText(`Book ${mark}`);

  // The reason for a refusal stands in the dialog, not behind it.
  await add('ee-ma');
  await expect(editor.getByRole('alert')).toBeVisible();
  await expect(editor.getByLabel('Structured pronunciation')).toHaveValue(
    'ee-ma'
  );
  await editor.getByRole('button', { name: 'Cancel' }).click();

  await entry.getByRole('button', { name: `Edit Imaoka ${mark}` }).click();
  await editor.getByLabel('Structured pronunciation').fill('ee-mao-kah');
  await editor.getByRole('button', { name: 'Save pronunciation' }).click();
  await expect(editor).toHaveCount(0);
  await expect(entry).toContainText('ee-mao-kah');
});

test('pronunciations belong to the workspace chosen in the sidebar', async ({
  page
}) => {
  await signIn(page);
  await page.route('**/api/v1/auth/status', async (route) => {
    const response = await route.fetch();
    const json = await response.json();
    json.installation = { ...json.installation, collaboration_enabled: true };
    await route.fulfill({ response, json });
  });
  const workspace = (id: string, kind: string, name: string) => ({
    id,
    kind,
    name,
    state: 'active',
    revision: 1,
    role: 'member',
    allowed_actions: ['read', 'edit'],
    created_at: '2026-12-28T08:00:00+00:00',
    updated_at: '2026-12-28T08:00:00+00:00'
  });
  await page.route(/\/api\/v1\/workspaces(\?.*)?$/, (route) =>
    route.fulfill({
      json: {
        items: [
          workspace('own', 'personal', 'Workspace of Ada'),
          workspace('team', 'team', 'Radio team')
        ]
      }
    })
  );
  const entry = {
    id: 'entry',
    scope: 'global',
    session_id: null,
    session_name: null,
    source_form: 'Imaoka',
    language: 'und',
    phonetic: 'ee-mah-oh-kah',
    backend: '*',
    status: 'reviewed',
    source: 'user',
    notes: null,
    metadata: {},
    revision: 1,
    updated_at: '2026-12-28T08:00:00+00:00'
  };
  const asked: string[] = [];
  let canEdit = true;
  await page.route(/\/api\/v1\/pronunciations(\/|\?|$)/, async (route) => {
    const request = route.request();
    const asks =
      request.method() === 'GET' || request.method() === 'DELETE'
        ? new URL(request.url()).searchParams.get('workspace_id')
        : request.postDataJSON().workspace_id;
    asked.push(`${request.method()} ${asks}`);
    await route.fulfill({
      json:
        request.method() === 'GET'
          ? { items: [entry], workspace_id: asks, can_edit: canEdit }
          : entry
    });
  });
  await page.goto('/sessions');
  const sidebar = page.getByLabel('Workspace', { exact: true });
  await sidebar.selectOption({ label: 'Radio team' });
  await expect(sidebar).toHaveValue('team');
  await page.goto('/pronunciations');
  await expect(page.getByText('These entries belong to')).toContainText(
    'Radio team'
  );
  await page.getByRole('button', { name: 'Disable', exact: true }).click();
  await expect.poll(() => asked).toContain('PATCH team');
  page.once('dialog', (dialog) => dialog.accept());
  await page.getByRole('button', { name: 'Delete Imaoka' }).click();
  await expect.poll(() => asked).toContain('DELETE team');
  expect(asked.every((item) => item.endsWith(' team'))).toBe(true);

  canEdit = false;
  await page.getByRole('button', { name: 'Filter' }).click();
  await expect(page.getByRole('button', { name: 'Delete Imaoka' })).toHaveCount(
    0
  );
  await expect(
    page.getByRole('button', { name: 'Add pronunciation' })
  ).toHaveCount(0);
});

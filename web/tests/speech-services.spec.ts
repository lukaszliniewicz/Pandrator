import {
  expect,
  test,
  type Locator,
  type Page,
  type Route
} from '@playwright/test';

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
}

type Service = Record<string, unknown> & { id: string };
const refuse = (status: number, code: string, message: string) => ({
  status,
  json: { error: { code, message } }
});
const answered = (service: Service) => ({
  ...service,
  online: true,
  available: true,
  health_checked_at: '2026-12-28T10:00:00+00:00',
  catalogue: {
    source: 'runtime',
    scope: 'service',
    service_id: service.id,
    checked_at: '2026-12-28T10:00:00+00:00',
    complete: true,
    error: null
  }
});

const HOME = {
  id: 'home_speech',
  name: 'Home speech',
  kind: 'custom',
  adapter: 'openai_compatible',
  api_base: 'http://speech.test:9000',
  connection_mode: 'external',
  models: ['tiny'],
  voices: ['Ada'],
  default_model: 'tiny'
} satisfies Service;

const ELEVENLABS = {
  id: 'elevenlabs',
  name: 'ElevenLabs',
  kind: 'commercial',
  api_base: 'https://api.elevenlabs.io',
  models: ['eleven_v3', 'eleven_flash'],
  model_catalog: [{ id: 'eleven_v3' }, { id: 'eleven_flash' }],
  voice_metadata: { Rachel: { language: 'en' } },
  default_model: 'eleven_v3',
  credential_required: true,
  credential_configured: true,
  credential_source: 'database',
  settings: {}
} satisfies Service;

/** The services of one workspace, kept by the test and saved like the server saves them. */
async function services(page: Page, saved: Service[], builtIn: Service[] = []) {
  const state = {
    saved,
    revision: 4,
    writes: [] as Service[][],
    revisions: [] as string[],
    refuseNext: null as null | ReturnType<typeof refuse>,
    default: 'audio_cpp',
    test: (async (route, service) =>
      route.fulfill({
        json: { service: answered(service), revision: 1 }
      })) as (route: Route, service: Service) => Promise<void>
  };
  const all = () => [
    ...builtIn.map((item) => ({
      ...item,
      ...state.saved.find((record) => record.id === item.id)
    })),
    ...state.saved.filter(
      (record) => !builtIn.some((item) => item.id === record.id)
    )
  ];
  await page.route(/\/api\/v1\/services\/tts(\?.*)?$/, (route) =>
    route.fulfill({
      json: {
        services: all(),
        profiles: [
          { ...HOME, description: 'A server at home.', source_url: '' }
        ],
        value: { provider_configs: state.saved },
        revision: state.revision,
        default_value: {},
        default_revision: 0,
        default_service: state.default,
        builtin_defaults: {},
        can_manage: true,
        can_refresh: true
      }
    })
  );
  await page.route(/\/api\/v1\/settings\/services\.tts/, async (route) => {
    if (route.request().method() !== 'PUT') return route.fallback();
    state.revisions.push(route.request().headers()['if-match']);
    if (state.refuseNext) {
      const refusal = state.refuseNext;
      state.refuseNext = null;
      return route.fulfill(refusal);
    }
    const { value } = route.request().postDataJSON();
    state.writes.push(value.provider_configs);
    state.saved = value.provider_configs;
    state.revision += 1;
    return route.fulfill({ json: { value, revision: state.revision } });
  });
  await page.route(/\/api\/v1\/settings\/defaults\.tts/, (route) => {
    const { value } = route.request().postDataJSON();
    state.default = value.service;
    return route.fulfill({ json: { value, revision: 1 } });
  });
  await page.route(/\/api\/v1\/services\/tts\/[^/]+\/refresh/, (route) => {
    const id = decodeURIComponent(
      new URL(route.request().url()).pathname.split('/').at(-2)!
    );
    return state.test(
      route,
      all().find((item) => item.id === id)!
    );
  });
  await signIn(page);
  await page.goto('/providers?tab=external');
  await expect(
    page.getByRole('heading', { name: 'Other speech services' })
  ).toBeVisible();
  return state;
}

test('a speech server is tried, heard and added, and its card says what the test showed', async ({
  page
}) => {
  const state = await services(page, []);
  let release = () => {};
  const held = new Promise<void>((resolve) => (release = resolve));
  state.test = async (route, service) => {
    await held;
    await route.fulfill({ json: { service: answered(service), revision: 1 } });
  };
  await page.route('**/api/v1/services/tts/discover?*', (route) =>
    route.fulfill({
      json: { ...HOME, success: true, id: undefined, route_assumed: true }
    })
  );
  await page.route('**/api/v1/services/tts/discover', (route) =>
    route.fulfill({
      json: { ...HOME, success: true, id: undefined, route_assumed: true }
    })
  );
  let asked: Record<string, unknown> = {};
  await page.route('**/api/v1/services/tts/discover/sample*', (route) => {
    asked = route.request().postDataJSON();
    return route.fulfill({ contentType: 'audio/wav', body: 'RIFF' });
  });

  await page.getByRole('button', { name: 'Add a speech service' }).click();
  const dialog = page.getByRole('dialog', { name: 'Add a speech service' });
  await expect(dialog.getByRole('button', { name: /^Add/ })).toBeDisabled();
  await dialog.getByLabel('Address').fill('http://speech.test:9000');
  await dialog.getByLabel(/API key/).fill('test-key');
  await dialog.getByRole('button', { name: 'Try it' }).click();
  await expect(
    dialog.getByRole('heading', { name: 'Found Home speech' })
  ).toBeVisible();
  await expect(dialog.getByText('1 model, 1 voice.')).toBeVisible();
  await expect(
    dialog.getByText('did not say how to ask it for speech')
  ).toBeVisible();
  await expect(
    dialog.getByRole('button', { name: 'Add as OpenAI-compatible' })
  ).toBeEnabled();

  await dialog.getByRole('button', { name: 'Hear a sample' }).click();
  await expect(dialog.getByLabel('Sample', { exact: true })).toBeVisible();
  expect(asked).toMatchObject({
    base_url: 'http://speech.test:9000',
    api_key: 'test-key',
    model: 'tiny',
    voice: 'Ada'
  });

  await dialog.getByLabel('Name').fill('The one in the study');
  await dialog.getByRole('button', { name: 'Add', exact: true }).click();
  await expect(dialog).toBeHidden();
  const card = page.getByRole('article', { name: 'The one in the study' });
  await expect(card.getByText('Testing…')).toBeVisible();
  release();
  await expect(card.getByText(/Answered at/)).toBeVisible();
  expect(state.writes.at(-1)).toMatchObject([
    { name: 'The one in the study', api_key: 'test-key', default_model: 'tiny' }
  ]);
});

test('what is not a speech server is refused in the dialog, and another address starts afresh', async ({
  page
}) => {
  await services(page, []);
  let speaks = false;
  await page.route('**/api/v1/services/tts/discover*', (route) =>
    route.fulfill(
      speaks
        ? { json: { ...HOME, success: true } }
        : refuse(
            422,
            'speech_service_not_found',
            'Something answers here, but it does not speak.'
          )
    )
  );
  await page.getByRole('button', { name: 'Add a speech service' }).click();
  const dialog = page.getByRole('dialog', { name: 'Add a speech service' });
  await dialog.getByRole('button', { name: 'Try it' }).click();
  await expect(dialog.getByRole('alert')).toHaveText(
    'Something answers here, but it does not speak.'
  );
  await expect(dialog.getByRole('button', { name: 'Add' })).toBeDisabled();
  speaks = true;
  await dialog.getByRole('button', { name: 'Try it' }).click();
  await expect(dialog.getByRole('alert')).toHaveCount(0);
  await expect(dialog.getByRole('button', { name: 'Add' })).toBeEnabled();
  await dialog.getByLabel('Address').fill('http://elsewhere.test');
  await expect(dialog.getByRole('button', { name: 'Add' })).toBeDisabled();
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
});

test('a service that does not answer says so with its reason, and only a test that passed gets a tick', async ({
  page
}) => {
  const state = await services(page, [HOME]);
  const card = page.getByRole('article', { name: 'Home speech' });
  await expect(card.getByText('Not tested')).toBeVisible();
  state.test = (route, service) =>
    route.fulfill({
      json: {
        service: {
          ...service,
          online: false,
          available: false,
          availability_reason: 'Connection refused at speech.test:9000.'
        },
        revision: 1
      }
    });
  await card.getByRole('button', { name: 'Test' }).click();
  await expect(card.getByText('Does not answer')).toBeVisible();
  await expect(
    card.getByText('Connection refused at speech.test:9000.')
  ).toBeVisible();
  // What a list read earlier complained of is no longer the reason.
  state.saved = [
    {
      ...HOME,
      catalogue: { ...answered(HOME).catalogue, error: 'Timed out earlier.' }
    }
  ];
  await page.reload();
  await expect(card.getByText('Timed out earlier.')).toBeVisible();
  state.test = (route) =>
    route.fulfill(refuse(500, 'internal_error', 'The server stumbled.'));
  await card.getByRole('button', { name: 'Test' }).click();
  await expect(card.getByText('The server stumbled.')).toBeVisible();
});

test('settings send only what was changed, and a refused save keeps what was typed', async ({
  page
}) => {
  const state = await services(page, [], [ELEVENLABS]);
  const card = page.getByRole('article', { name: 'ElevenLabs' });
  await card.getByRole('button', { name: 'Settings' }).click();
  const dialog = page.getByRole('dialog', { name: 'ElevenLabs' });
  await dialog
    .getByLabel('Default model')
    .selectOption({ label: 'eleven_flash' });
  await dialog.getByLabel(/^Further models/).fill('eleven_next');

  state.revision = 7;
  state.refuseNext = refuse(409, 'revision_conflict', 'Stale revision.');
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(dialog.getByRole('alert')).toContainText(
    'changed somewhere else meanwhile'
  );
  await expect(dialog.getByLabel(/^Further models/)).toHaveValue('eleven_next');
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(dialog).toBeHidden();
  expect(state.revisions).toEqual(['"4"', '"7"']);
  expect(state.writes).toHaveLength(1);
  const [record] = state.writes[0];
  expect(record).toMatchObject({
    id: 'elevenlabs',
    default_model: 'eleven_flash',
    models: ['eleven_next']
  });
  for (const copied of ['model_catalog', 'voice_metadata', 'settings'])
    expect(record).not.toHaveProperty(copied);
});

test('a value of XTTS can be set and given back to XTTS', async ({ page }) => {
  const state = await services(page, [
    {
      ...HOME,
      id: 'xtts',
      name: 'XTTS',
      kind: 'local',
      settings: { temperature: 0.7, do_sample: false },
      credential_source: 'none'
    }
  ]);
  const card = page.getByRole('article', { name: 'XTTS' });
  await card.getByRole('button', { name: 'Settings' }).click();
  const dialog = page.getByRole('dialog', { name: 'XTTS' });
  const temperature = dialog.getByRole('spinbutton', { name: 'Temperature' });
  const beams = dialog.getByRole('spinbutton', { name: 'Num Beams' });
  const sampling = dialog.getByRole('combobox', { name: 'Do Sample' });
  await expect(temperature).toHaveValue('0.7');
  await expect(sampling).toHaveValue('false');
  // Nothing is set here, and the field says who decides.
  await expect(beams).toHaveValue('');
  await expect(beams).toHaveAttribute('placeholder', 'As XTTS does');
  await temperature.fill('');
  await beams.fill('3');
  await sampling.selectOption('As XTTS does');
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(dialog).toBeHidden();
  expect(state.writes[0][0].settings).toEqual({
    temperature: null,
    num_beams: 3,
    do_sample: null
  });
});

test('saving again after somebody else has saved changes only what was changed here', async ({
  page
}) => {
  const own = {
    ...HOME,
    id: 'xtts',
    name: 'XTTS',
    kind: 'local',
    models: ['tiny', 'old'],
    settings: { temperature: 0.7, top_p: 0.8 },
    credential_source: 'none'
  };
  const state = await services(page, [own]);
  const card = page.getByRole('article', { name: 'XTTS' });
  await card.getByRole('button', { name: 'Settings' }).click();
  const dialog = page.getByRole('dialog', { name: 'XTTS' });
  await dialog.getByRole('spinbutton', { name: 'Temperature' }).fill('0.9');
  await dialog.getByLabel(/^Models/).fill('tiny\nnew');

  state.saved = [
    {
      ...own,
      api_base: 'http://moved.test:9000',
      models: ['tiny', 'old', 'theirs'],
      settings: { temperature: 0.7, top_p: 0.5 },
      secret_ref: 'env:MOVED_KEY'
    }
  ];
  state.revision = 7;
  state.refuseNext = refuse(409, 'revision_conflict', 'Stale revision.');
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(dialog.getByRole('alert')).toBeVisible();
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(dialog).toBeHidden();
  const [record] = state.writes[0];
  expect(record).toMatchObject({
    api_base: 'http://moved.test:9000',
    models: ['tiny', 'theirs', 'new'],
    settings: { temperature: 0.9, top_p: 0.5 },
    secret_ref: 'env:MOVED_KEY'
  });
  for (const key of [
    'credential_backend',
    'credential_reference',
    'delete_previous_credential'
  ])
    expect(record).not.toHaveProperty(key);
});

test('an answer to an earlier test says nothing about the settings saved since', async ({
  page
}) => {
  const state = await services(page, [HOME]);
  const card = page.getByRole('article', { name: 'Home speech' });
  let release = () => {};
  const held = new Promise<void>((resolve) => (release = resolve));
  let asked = 0;
  state.test = async (route, service) => {
    asked += 1;
    if (asked > 1)
      return route.fulfill({
        json: { service: answered(service), revision: 1 }
      });
    await held;
    return route.fulfill(refuse(500, 'internal_error', 'The old address.'));
  };
  await card.getByRole('button', { name: 'Test' }).click();
  await expect.poll(() => asked).toBe(1);
  await card.getByRole('button', { name: 'Settings' }).click();
  const dialog = page.getByRole('dialog', { name: 'Home speech' });
  await dialog.getByLabel('Address').fill('http://speech.test:9001');
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(dialog).toBeHidden();
  await expect.poll(() => asked).toBe(2);
  await expect(card.getByText('Not tested')).toBeHidden();
  const old = page.waitForResponse((response) => response.status() === 500);
  release();
  await old;
  await expect(card.getByText('speech.test:9001')).toBeVisible();
  await expect(page.getByText('The old address.')).toHaveCount(0);
});

test('removing asks first and says in the question why it did not work', async ({
  page
}) => {
  const state = await services(page, [HOME]);
  const card = page.getByRole('article', { name: 'Home speech' });
  await card.getByRole('button', { name: 'Remove' }).click();
  const question = page.getByRole('alertdialog', {
    name: 'Remove Home speech?'
  });
  state.refuseNext = refuse(500, 'internal_error', 'The disk is full.');
  await question.getByRole('button', { name: 'Remove' }).click();
  await expect(question.getByRole('alert')).toHaveText('The disk is full.');
  await expect(card).toBeAttached();
  await question.getByRole('button', { name: 'Remove' }).click();
  await expect(question).toBeHidden();
  await expect(card).toHaveCount(0);
  expect(state.saved).toEqual([]);
});

test('a known service that is set up already is reset only after a question', async ({
  page
}) => {
  const moved = {
    ...HOME,
    api_base: 'http://moved.test',
    secret_ref: 'database:tts:home_speech'
  };
  const state = await services(page, [moved]);
  await page.getByText('Services Pandrator already knows').click();
  await page.getByRole('button', { name: 'Reset', exact: true }).click();
  const question = page.getByRole('alertdialog', {
    name: 'Reset Home speech?'
  });
  await question.getByRole('button', { name: 'Reset' }).click();
  await expect(question).toBeHidden();
  expect(state.saved).toMatchObject([
    {
      api_base: HOME.api_base,
      secret_ref: 'database:tts:home_speech'
    }
  ]);
});

test('from a team project the services of that team are opened, not your own', async ({
  page
}) => {
  await signIn(page);
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': auth.csrf_token },
    data: {
      name: `Team speech ${crypto.randomUUID()}`,
      workflow_kind: 'audiobook',
      interface_mode: 'advanced'
    }
  });
  const { id } = await created.json();
  await page.route('**/api/v1/auth/status', async (route) => {
    const response = await route.fetch();
    const json = await response.json();
    json.installation = { ...json.installation, collaboration_enabled: true };
    await route.fulfill({ response, json });
  });
  await page.route(/\/api\/v1\/workspaces(\?.*)?$/, (route) =>
    route.fulfill({
      json: {
        items: ['own', 'team'].map((workspace) => ({
          id: workspace,
          kind: workspace === 'own' ? 'personal' : 'team',
          name: workspace === 'own' ? 'Workspace of Ada' : 'Radio team',
          state: 'active',
          revision: 1,
          role: 'manager',
          allowed_actions: ['read', 'edit', 'manage'],
          created_at: '2026-12-28T08:00:00+00:00',
          updated_at: '2026-12-28T08:00:00+00:00'
        }))
      }
    })
  );
  // The project as a member of its team is given it.
  await page.route(
    new RegExp(`/api/v1/sessions/${id}(/workspace-state)?(\\?.*)?$`),
    async (route) => {
      const response = await route.fetch();
      const json = await response.json();
      const session = json.session ?? json;
      session.workspace_id = 'team';
      await route.fulfill({ response, json });
    }
  );
  const asked: string[] = [];
  await page.route(/\/api\/v1\/services\/tts(\?.*)?$/, async (route) => {
    const url = new URL(route.request().url());
    asked.push(url.search);
    url.search = '';
    const json = await (await route.fetch({ url: url.href })).json();
    await route.fulfill({ json: { ...json, workspace_id: 'team' } });
  });
  await page.goto(`/sessions/${id}/generation`);
  await page
    .getByRole('button', { name: 'Settings and speech services' })
    .click();
  asked.length = 0;
  await page
    .getByRole('button', { name: 'Speech services & catalogue', exact: true })
    .click();
  const dialog = page.getByRole('dialog', {
    name: 'Speech services of Radio team'
  });
  await expect(dialog.getByText('for Radio team.')).toBeVisible();
  expect(asked).toEqual(['?workspace_id=team']);
});

test('a service run by the Manager can be the default, have another address and come back', async ({
  page
}) => {
  const installed = {
    kind: 'local',
    connection_mode: 'managed_local',
    models: ['small'],
    default_model: 'small',
    manager_available: true,
    manager_component_state: 'present',
    manager_supported_actions: ['install', 'remove'],
    manager_service: { process: { pid: 1 }, health: { state: 'healthy' } }
  };
  const state = await services(
    page,
    [HOME],
    [
      {
        ...installed,
        id: 'xtts',
        name: 'XTTS',
        api_base: 'http://manager.test:8020',
        manager_component_id: 'xtts',
        managed_service_id: 'xtts'
      },
      {
        ...installed,
        id: 'fishs2',
        name: 'FishS2',
        api_base: 'http://manager.test:8021',
        manager_component_id: 'fishs2',
        manager_component_state: 'absent',
        manager_service: null
      }
    ]
  );
  const group = (name: string) => page.getByRole('region', { name });
  const byManager = group('Run by the Manager');
  const card = (where: Locator) => where.getByRole('article', { name: 'XTTS' });
  await expect(card(byManager)).toContainText('http://manager.test:8020');
  // What is not installed is offered under Local only.
  await expect(page.getByRole('article', { name: 'FishS2' })).toHaveCount(0);

  await card(byManager).getByRole('button', { name: 'Make default' }).click();
  await expect(card(byManager)).toContainText('Default');
  expect(state.default).toBe('xtts');

  await card(byManager)
    .getByRole('button', { name: 'Use another address…' })
    .click();
  const dialog = page.getByRole('dialog', { name: 'XTTS' });
  await expect(dialog.getByLabel('Address', { exact: true })).toHaveValue('');
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(dialog.getByRole('alert')).toHaveText(
    'Enter the address of the service.'
  );
  await dialog
    .getByLabel('Address', { exact: true })
    .fill('http://workshop.test:8020');
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(dialog).toBeHidden();
  const own = card(group('Your services'));
  await expect(own).toContainText('http://workshop.test:8020');
  await expect(byManager).toHaveCount(0);
  const saved = () => state.saved.find((record) => record.id === 'xtts');
  expect(saved()).toMatchObject({
    connection_mode: 'external',
    api_base: 'http://workshop.test:8020'
  });

  await own.getByRole('button', { name: "Use the Manager's again" }).click();
  await expect(card(byManager)).toBeVisible();
  expect(saved()).toMatchObject({
    connection_mode: 'managed_local',
    managed_service_id: 'xtts'
  });
  await expect(
    card(byManager).getByRole('button', { name: 'Use another address…' })
  ).toBeVisible();
});

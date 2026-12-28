import AxeBuilder from '@axe-core/playwright';
import { expect, test, type Page, type Route } from '@playwright/test';
import { resolve } from 'node:path';
import type { AudioCppModelInfo } from '../src/lib/audio-cpp-catalogue';

type RuntimeService = {
  id: string;
  component_id: string;
  desired_running: boolean;
  endpoint: string;
  process: { pid: number } | null;
  health: {
    state: string;
    service_id: string;
    details?: Record<string, string>;
  };
  last_unrequested_restart?: { at: string; reason: string };
};

type InstallOption = {
  key: string;
  label: string;
  state_field: 'options' | 'quantization';
  default: string;
  choices: Array<{
    value: string;
    label: string;
    requires?: Record<string, string[]>;
  }>;
};

type ManagerComponent = {
  definition: {
    id: string;
    label: string;
    description: string;
    guidance: string;
    section: string;
    service_key: string | null;
    catalogue_role?: 'primary' | 'compatibility';
    supported_actions: string[];
    compute_variants: string[];
    install_options: InstallOption[];
    capabilities: string[];
    models: Array<{
      id: string;
      label: string;
      description?: string;
      license_name?: string | null;
      license_url?: string | null;
      usage_note?: string;
      estimated_download_bytes?: number | null;
      model_info?: AudioCppModelInfo;
    }>;
    languages: string[];
    estimated_download_bytes: number;
    estimated_installed_bytes: number;
    size_provenance: string;
    size_note: string;
  };
  desired: {
    present: boolean;
    compute: string;
    quantization?: string;
    options: Record<string, unknown>;
  };
  inspection: {
    component_id: string;
    state: string;
    installed_version?: string | null;
    installed_revision?: string | null;
    installed_model_ids?: string[];
    problems: string[];
    evidence: string[];
    resolved: {
      compute: string;
      platform: string;
      quantization?: string;
      options: Record<string, unknown>;
    };
  };
  compute_choices: Array<{
    value: string;
    label: string;
    available: boolean;
    resolved?: string;
  }>;
};

const GIB = 1024 ** 3;
const managerStatic = resolve(
  process.cwd(),
  '..',
  'pandrator_manager',
  'recovery_ui',
  'static'
);

const definition = (
  id: string,
  label: string,
  serviceKey: string | null
): ManagerComponent['definition'] => ({
  id,
  label,
  description:
    id === 'pandrator'
      ? 'The Pandrator browser application.'
      : 'Fast local text to speech.',
  guidance: '',
  section: id === 'pandrator' ? 'core' : 'text_to_speech',
  service_key: serviceKey,
  supported_actions: ['install', 'update', 'repair', 'remove', 'start', 'stop'],
  compute_variants: ['cpu'],
  install_options: [],
  capabilities: [],
  models: [],
  languages: [],
  estimated_download_bytes: 0,
  estimated_installed_bytes: 0,
  size_provenance: 'unknown',
  size_note: ''
});

const component = (
  id: string,
  label: string,
  serviceKey: string | null
): ManagerComponent => ({
  definition: definition(id, label, serviceKey),
  desired: { present: true, compute: 'cpu', options: {} },
  inspection: {
    component_id: id,
    state: 'present',
    problems: [],
    evidence: [],
    resolved: { compute: 'cpu', platform: 'test', options: {} }
  },
  compute_choices: [{ value: 'cpu', label: 'CPU', available: true }]
});

const audioModel = (
  id: string,
  label: string,
  info: {
    capabilities: string[];
    languages?: string[];
    recommended?: string;
    measured?: Record<string, number | string[]>;
  }
): ManagerComponent['definition']['models'][number] => ({
  id,
  label,
  estimated_download_bytes: GIB,
  model_info: {
    id,
    label,
    category: 'tts',
    family: id.split('_').slice(0, 2).join('_'),
    capabilities: info.capabilities,
    supported_languages: info.languages ?? ['en'],
    recommended_for: info.recommended ?? '',
    license: { name: 'Apache-2.0', commercial_use: 'permitted' },
    measured: info.measured
  } as AudioCppModelInfo
});

async function fulfillJson(route: Route, body: unknown) {
  await route.fulfill({
    contentType: 'application/json',
    body: JSON.stringify(body)
  });
}

async function installManagerFixture(page: Page) {
  let service: RuntimeService = {
    id: 'tts.kokoro',
    component_id: 'kokoro',
    desired_running: true,
    endpoint: 'http://127.0.0.1:8880',
    process: { pid: 8123 },
    health: { state: 'healthy', service_id: 'tts.kokoro' }
  };
  const runtimeRequests: Array<{
    action: string;
    idempotencyKey: string | undefined;
  }> = [];

  await page.route('**/recovery', (route) =>
    route.fulfill({
      contentType: 'text/html',
      path: resolve(managerStatic, 'index.html')
    })
  );
  await page.route('**/recovery/styles.css', (route) =>
    route.fulfill({
      contentType: 'text/css',
      path: resolve(managerStatic, 'styles.css')
    })
  );
  for (const script of [
    'app.js',
    'model-groups.js',
    'models.js',
    'operations.js',
    'request.js',
    'store.js'
  ]) {
    await page.route(`**/recovery/${script}`, (route) =>
      route.fulfill({
        contentType: 'text/javascript',
        path: resolve(managerStatic, script)
      })
    );
  }
  await page.route('**/v1/**', async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === '/v1/session') {
      await fulfillJson(route, {
        csrf_token: 'manager-test-csrf',
        session: {
          remembered: false,
          expires_at: '2026-07-31T12:00:00Z',
          absolute_expires_at: '2026-07-31T12:00:00Z'
        },
        active_session_count: 1,
        policy: { remembered_idle_ttl_seconds: 86400 }
      });
    } else if (path === '/v1/status') {
      await fulfillJson(route, {
        ready: true,
        manager_version: 'test',
        configuration_revision: 1,
        active_operation_id: null
      });
    } else if (path === '/v1/application') {
      await fulfillJson(route, {
        installed: true,
        component_state: 'present',
        running: true,
        healthy: true
      });
    } else if (path === '/v1/network') {
      await fulfillJson(route, {
        application: {
          mode: 'local',
          bind_host: '127.0.0.1',
          port: 8097,
          remote_enabled: false,
          browser_url: 'http://127.0.0.1:8097',
          trusted_hosts: [],
          proxy_hops: 0,
          private_network_candidates: []
        },
        manager: {
          remote_enabled: false,
          browser_url: 'http://127.0.0.1:8098'
        }
      });
    } else if (path === '/v1/components') {
      await fulfillJson(route, {
        items: [
          component('pandrator', 'Pandrator', null),
          component('kokoro', 'Kokoro', 'tts.kokoro')
        ]
      });
    } else if (path === '/v1/computer') {
      await fulfillJson(route, {
        computer: {
          graphics: [
            { name: 'Test card', memory_bytes: 24 * GIB, integrated: false }
          ],
          processor_threads: 8,
          free_bytes: 100 * GIB
        },
        measurements: { graphics_card: 'NVIDIA GeForce RTX 3090' }
      });
    } else if (path === '/v1/services') {
      await fulfillJson(route, { items: [service] });
    } else if (path === '/v1/operations') {
      await fulfillJson(route, { items: [] });
    } else if (path === '/v1/activity') {
      await fulfillJson(route, { items: [] });
    } else if (path === '/v1/releases') {
      await fulfillJson(route, { items: [], current: {} });
    } else if (path.startsWith('/v1/runtime/')) {
      const action = path.split('/').at(-1) ?? '';
      runtimeRequests.push({
        action,
        idempotencyKey: request.headers()['idempotency-key']
      });
      service =
        action === 'stop'
          ? {
              ...service,
              desired_running: false,
              process: null,
              health: { ...service.health, state: 'stopped' }
            }
          : {
              ...service,
              desired_running: true,
              process: { pid: 8456 },
              health: { ...service.health, state: 'healthy' }
            };
      await fulfillJson(route, { items: [service] });
    } else {
      await fulfillJson(route, {});
    }
  });

  return { runtimeRequests };
}

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const closeTour = page.getByRole('button', { name: 'Close tour' });
  if (await closeTour.isVisible()) await closeTour.click();
}

test('manager shows and controls a running optional engine', async ({
  page
}) => {
  const fixture = await installManagerFixture(page);
  await page.goto('/recovery');

  const textToSpeech = page.locator(
    'details.component-section[data-section="text_to_speech"]'
  );
  if (
    !(await textToSpeech.evaluate((section) => section.hasAttribute('open')))
  ) {
    await textToSpeech.locator('summary').click();
  }
  await page
    .locator('#provider-catalogue')
    .evaluate((element: HTMLDetailsElement) => {
      element.open = true;
    });
  const card = page.locator('[data-component-id="kokoro"]');
  await expect(card.getByText('Running', { exact: true })).toBeVisible();
  await card.getByRole('button', { name: 'Stop Kokoro' }).click();

  await expect(card.getByText('Stopped', { exact: true })).toBeVisible();
  await expect(
    card.getByRole('button', { name: 'Start Kokoro' })
  ).toBeVisible();
  expect(fixture.runtimeRequests).toHaveLength(1);
  expect(fixture.runtimeRequests[0].action).toBe('stop');
  expect(fixture.runtimeRequests[0].idempotencyKey).toMatch(
    /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/
  );

  await page.getByRole('tab', { name: 'Activity' }).click();
  await page.getByText('Advanced service details', { exact: true }).click();
  const serviceRow = page.locator('.service-row').filter({ hasText: 'Kokoro' });
  await expect(serviceRow.getByText('Stopped', { exact: true })).toBeVisible();
  await expect(
    serviceRow.getByRole('button', { name: 'Start Kokoro' })
  ).toBeVisible();
});

for (const [memory, runtime, model, verdict] of [
  [0, 'cpu', 'Kokoro 82M', 'no graphics card needed'],
  [8, 'vulkan', 'Qwen3-TTS CustomVoice', 'Runs well here'],
  // A card without a driver that audio.cpp can use.
  [8, 'cpu', 'Kokoro 82M', 'no graphics card needed']
] as const) {
  test(`first setup narrates with a model that keeps up with ${memory} GB of graphics memory on ${runtime}`, async ({
    page
  }) => {
    await installManagerFixture(page);
    const audio = component('audio_cpp', 'audio.cpp', 'tts.audio_cpp');
    audio.desired = { present: false, compute: 'auto', options: {} };
    audio.inspection.state = 'absent';
    audio.definition.models = [
      audioModel('qwen3_tts_1_7b_customvoice_q8_0', 'Qwen3-TTS CustomVoice', {
        capabilities: ['prebuilt_voices'],
        measured: {
          graphics_memory_bytes: 4 * GIB,
          graphics_speed: 9,
          processor_speed: 0.4
        }
      }),
      audioModel('kokoro_82m_q8_0', 'Kokoro 82M', {
        capabilities: ['prebuilt_voices'],
        measured: {
          graphics_memory_bytes: GIB,
          graphics_speed: 60,
          processor_speed: 6
        }
      })
    ];
    audio.compute_choices = [
      { value: 'auto', label: 'Automatic', available: true, resolved: runtime }
    ];
    await page.route('**/v1/components', (route) =>
      fulfillJson(route, {
        items: [component('pandrator', 'Pandrator', null), audio]
      })
    );
    await page.route('**/v1/application', (route) =>
      fulfillJson(route, {
        installed: false,
        component_state: 'absent',
        running: false,
        healthy: false
      })
    );
    await page.route('**/v1/computer', (route) =>
      fulfillJson(route, {
        computer: {
          graphics: memory
            ? [
                {
                  name: 'Small card',
                  memory_bytes: memory * GIB,
                  integrated: false
                }
              ]
            : [],
          processor_threads: 8
        }
      })
    );
    const plans: Array<Record<string, unknown>> = [];
    await page.route('**/v1/plans', async (route) => {
      plans.push(route.request().postDataJSON());
      await fulfillJson(route, {
        id: 'first-plan',
        digest: 'first-digest',
        kind: 'install',
        tasks: [{ id: 'install', label: 'Install' }]
      });
    });
    await page.goto('/recovery');
    // Nothing is chosen for the person before they say what they want.
    await expect(
      page.locator('#model-rows input[type="checkbox"]:checked')
    ).toHaveCount(0);
    const narrate = page.locator('.setup-goal[data-goal="narrate"]');
    await expect(narrate).toContainText(model);
    await expect(narrate).toContainText(verdict);
    await narrate.click();
    await expect(narrate).toHaveAttribute('aria-pressed', 'true');
    await expect(
      page.getByRole('checkbox', { name: new RegExp(model) })
    ).toBeChecked();
    await page.getByRole('button', { name: 'Review', exact: true }).click();
    await expect.poll(() => plans.length).toBe(1);
    expect(plans[0]).toMatchObject({
      desired: {
        audio_cpp: {
          options: {
            models: [
              runtime === 'cpu'
                ? 'kokoro_82m_q8_0'
                : 'qwen3_tts_1_7b_customvoice_q8_0'
            ]
          }
        }
      }
    });
    await expect(
      page.locator('#plan-dialog').getByRole('button', { name: 'Install' })
    ).toBeEnabled();
  });
}

test('Manager offers an update only when there is a newer version', async ({
  page
}) => {
  await installManagerFixture(page);
  let newer = false;
  await page.route('**/v1/updates', (route) =>
    fulfillJson(route, {
      pandrator: {
        installed: '0.20.8',
        available: newer ? '0.21.0' : '0.20.8',
        newer,
        recent: true
      },
      // The last answer is too old to call the installed version current.
      manager: {
        installed: '0.9.37',
        available: '0.9.37',
        newer: false,
        recent: false
      },
      components: {}
    })
  );
  await page.goto('/recovery');
  const version = page.locator('#application-version');
  await expect(version).toHaveText('Version 0.20.8, up to date.');
  await page.getByRole('tab', { name: 'Maintenance' }).click();
  const actions = page.locator('#application-maintenance-actions');
  await expect(
    actions.getByRole('button', { name: 'Check for an update' })
  ).toBeVisible();
  // Nothing recent is known for the Manager: its version stands alone.
  await expect(page.locator('#manager-update-status')).toContainText(
    'Version 0.9.37.'
  );

  newer = true;
  await page.reload();
  await expect(version).toContainText(
    'Version 0.21.0 is available. You have 0.20.8.'
  );
  await expect(
    version.getByRole('link', { name: 'What is new' })
  ).toHaveAttribute('href', /github\.com\/lukaszliniewicz\/Pandrator/);
  await page.getByRole('tab', { name: 'Maintenance' }).click();
  await expect(
    actions.getByRole('button', { name: 'Review update' })
  ).toBeVisible();
});

test('audio.cpp needs a model of its own before a plan is offered', async ({
  page
}) => {
  await installManagerFixture(page);
  const audio = component('audio_cpp', 'audio.cpp', 'tts.audio_cpp');
  audio.inspection.state = 'absent';
  audio.desired = { present: false, compute: 'cpu', options: {} };
  audio.definition.models = [
    audioModel('kokoro_82m_q8_0', 'Kokoro 82M', { capabilities: [] })
  ];
  const crispasr = component('crispasr', 'CrispASR', 'stt.crispasr');
  crispasr.inspection.state = 'absent';
  crispasr.desired = {
    present: false,
    compute: 'cpu',
    options: { engine: 'parakeet-tdt-0.6b-v3' }
  };
  crispasr.definition.models = [
    audioModel('parakeet-tdt-0.6b-v3', 'Parakeet', { capabilities: [] })
  ];
  await page.route('**/v1/components', (route) =>
    fulfillJson(route, {
      items: [component('pandrator', 'Pandrator', null), audio, crispasr]
    })
  );
  await page.goto('/recovery');
  await expect(page.locator('[data-component-id="crispasr"]')).toBeAttached();
  const ready = (models: string[]) =>
    page.evaluate(async (selectedModels) => {
      const load = (name: string) => import(`/recovery/${name}`);
      const [app, modelsModule, store] = await Promise.all([
        load('app.js'),
        load('models.js'),
        load('store.js')
      ]);
      for (const id of ['audio_cpp', 'crispasr'])
        app.controlsFor(
          store.snapshot.components.find(
            (item: { definition: { id: string } }) => item.definition.id === id
          )
        ).selected = true;
      app.controlsFor(modelsModule.audioComponent()).options.models =
        selectedModels;
      return app.pendingSelection().ready;
    }, models);
  expect(await ready([])).toBe(false);
  expect(await ready(['kokoro_82m_q8_0'])).toBe(true);
});

test('clearing a model clears every version of it', async ({ page }) => {
  await installManagerFixture(page);
  const audio = component('audio_cpp', 'audio.cpp', 'tts.audio_cpp');
  // An older Manager let people install two versions of one model.
  const versions = ['kitten_tts2_q4_k', 'kitten_tts2_q8_0'];
  audio.desired.options = { models: [...versions, 'kokoro_82m_q8_0'] };
  audio.definition.models = [
    ...versions.map((id) =>
      audioModel(id, 'KittenTTS 2', { capabilities: [] })
    ),
    audioModel('kokoro_82m_q8_0', 'Kokoro 82M', { capabilities: [] })
  ];
  await page.route('**/v1/components', (route) =>
    fulfillJson(route, {
      items: [component('pandrator', 'Pandrator', null), audio]
    })
  );
  await page.goto('/recovery');
  await expect(page.locator('#model-rows')).toContainText('KittenTTS 2');
  const left = await page.evaluate(async () => {
    const load = (name: string) => import(`/recovery/${name}`);
    const [app, modelsModule] = await Promise.all([
      load('app.js'),
      load('models.js')
    ]);
    modelsModule.setModelSelected('kitten_tts2_q8_0', false);
    return app.controlsFor(modelsModule.audioComponent()).options.models;
  });
  expect(left).toEqual(['kokoro_82m_q8_0']);
});

test('a first installation says which extra it went on without', async ({
  page
}) => {
  await installManagerFixture(page);
  const operation = {
    id: 'op-first-install',
    kind: 'install',
    state: 'succeeded',
    progress: 1,
    error_message: null,
    created_at: '2026-12-25T12:00:00Z',
    recovery: {
      left_out: {
        kokoro: {
          code: 'runtimeerror',
          message: 'Kokoro stopped while it was being set up (exit code 1).',
          explanation: 'The connection was interrupted during the download.'
        }
      }
    }
  };
  await page.route('**/v1/operations', (route) =>
    fulfillJson(route, { items: [operation] })
  );
  // The first answer gets lost: the page asks for the same start again.
  const launches: Array<string | undefined> = [];
  await page.route('**/v1/application/launch', (route) => {
    launches.push(route.request().headers()['idempotency-key']);
    return launches.length === 1
      ? route.abort('connectionreset')
      : fulfillJson(route, { launch_url: 'http://127.0.0.1:9/launched' });
  });
  let retried = '';
  await page.route('**/v1/operations/*/retry', async (route) => {
    retried = new URL(route.request().url()).pathname;
    await fulfillJson(route, {
      id: 'retry-plan',
      digest: 'retry-digest',
      kind: 'install',
      tasks: [],
      warnings: [],
      confirmations: [],
      estimated_download_bytes: 0,
      estimated_disk_bytes: 0
    });
  });
  await page.goto('/recovery');
  await expect(page.locator('[data-component-id="kokoro"]')).toBeAttached();

  // As if this page had started that installation.
  await page.evaluate(async (operationId) => {
    const load = (name: string) => import(`/recovery/${name}`);
    const app = await load('app.js');
    void app.finishPendingInstall(operationId);
  }, operation.id);
  const message = page.locator('#message');
  await expect(message).toContainText('Starting Pandrator.');
  await expect(message).toContainText('Pandrator is installed and running.');
  expect(launches).toHaveLength(2);
  expect(launches[1]).toBe(launches[0]);
  const failure = page.locator('#operation-failure');
  await expect(failure).toContainText('Kokoro was not installed');
  await expect(failure).toContainText(
    'Everything else is installed. The connection was interrupted'
  );
  await expect(
    failure.getByRole('button', { name: 'Download diagnostics' })
  ).toBeVisible();
  expect(new URL(page.url()).pathname).toBe('/recovery');
  await failure.getByRole('button', { name: 'Try again' }).click();
  await expect
    .poll(() => retried)
    .toBe('/v1/operations/op-first-install/retry');
  // The answer comes after the request: before it there is nothing to close.
  const plan = page.locator('#plan-dialog');
  await expect(plan).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(plan).toBeHidden();

  await page.getByRole('tab', { name: 'Activity' }).click();
  await expect(page.locator('#activity')).toContainText(
    'Kokoro was not installed'
  );
});

test('a cancelled installation says so and can be tried again', async ({
  page
}) => {
  await installManagerFixture(page);
  const operation = {
    id: 'op-cancelled',
    kind: 'install',
    state: 'running',
    progress: 0.4,
    error_message: null as string | null,
    created_at: '2026-12-25T12:00:00Z',
    recovery: {
      detail: 'Kokoro is setting itself up at its first start: 508 MB written'
    } as Record<string, unknown>
  };
  await page.route('**/v1/operations', (route) =>
    fulfillJson(route, { items: [operation] })
  );
  let asked = 0;
  await page.route('**/v1/operations/*/cancel', async (route) => {
    asked += 1;
    await fulfillJson(route, { cancel_requested: true });
  });
  await page.goto('/recovery');
  const panel = page.locator('#active-operation');
  await expect(panel).toContainText('Installing');
  const cancel = panel.getByRole('button', { name: 'Cancel safely' });
  await cancel.click();
  await expect(panel.locator('#operation-title')).toHaveText('Cancelling');
  await expect(cancel).toBeDisabled();
  expect(asked).toBe(1);

  operation.state = 'rolling_back';
  await expect(panel).toContainText('Putting back what was there before.');
  operation.state = 'cancelled';
  operation.error_message = 'The operation was cancelled.';
  operation.recovery = {
    failure: {
      explanation:
        'This was stopped before it finished. You can start it again; finished downloads are kept.',
      retry: true
    }
  };
  const failure = page.locator('#operation-failure');
  await expect(failure).toContainText('The installation was cancelled');
  await expect(failure).toContainText('finished downloads are kept');
  await expect(
    failure.getByRole('button', { name: 'Try again' })
  ).toBeEnabled();
  await expect(panel).toBeHidden();
});

test('the page says what happens when Pandrator is removed', async ({
  page
}) => {
  await installManagerFixture(page);
  const uninstall = {
    id: 'op-uninstall',
    kind: 'uninstall',
    state: 'failed',
    progress: 0,
    error_message: '[WinError 32] The process cannot access the file',
    created_at: '2026-12-25T12:00:00Z',
    recovery: {
      failure: {
        explanation: "Another program is using a file in Pandrator's folder.",
        retry: true
      }
    }
  };
  await page.route('**/v1/operations', (route) =>
    route.request().method() === 'POST'
      ? fulfillJson(route, { ...uninstall, state: 'queued', recovery: {} })
      : fulfillJson(route, { items: [uninstall] })
  );
  await page.goto('/recovery');
  const failure = page.locator('#operation-failure');
  await expect(failure).toContainText('Pandrator was not uninstalled');
  await expect(failure).toContainText('Another program is using a file');

  await page.evaluate(async () => {
    const load = (name: string) => import(`/recovery/${name}`);
    const app = await load('app.js');
    app.showPlan(
      {
        id: 'plan',
        digest: 'digest',
        kind: 'uninstall',
        tasks: [{ id: 'stop', label: 'Stop' }],
        warnings: [],
        confirmations: [],
        estimated_download_bytes: 0,
        estimated_disk_bytes: 0,
        impacts: { uninstall: { purge_data: false } }
      },
      'Uninstall Pandrator'
    );
  });
  await page
    .locator('#plan-dialog')
    .getByRole('button', { name: 'Uninstall Pandrator' })
    .click();
  const panel = page.locator('#active-operation');
  await expect(panel).toContainText('Pandrator is being removed');
  await expect(panel).toContainText('open the Manager again');
  await expect(
    panel.getByRole('button', { name: 'Cancel safely' })
  ).toBeHidden();
  await expect(failure).toBeHidden();
  await expect(page.locator('#manager-health')).toHaveAttribute(
    'aria-label',
    'Pandrator is being removed'
  );
});

test('the Manager page goes on when a part of it gets no answer', async ({
  page
}) => {
  await installManagerFixture(page);
  const operation = {
    id: 'op-running',
    kind: 'install',
    state: 'running',
    progress: 0.4,
    error_message: null,
    created_at: '2026-12-25T12:00:00Z',
    recovery: { detail: 'Downloading Kokoro (10 of 80 MB)' }
  };
  let lost: 'nothing' | 'services' | 'everything' = 'nothing';
  await page.route('**/v1/services', (route) =>
    lost === 'nothing'
      ? fulfillJson(route, { items: [] })
      : route.abort('connectionreset')
  );
  await page.route('**/v1/operations', (route) =>
    lost === 'everything'
      ? route.abort('connectionreset')
      : fulfillJson(route, { items: [operation] })
  );
  await page.goto('/recovery');
  const detail = page.locator('#operation-detail');
  await expect(detail).toHaveText('Downloading Kokoro (10 of 80 MB)');

  lost = 'services';
  operation.recovery.detail = 'Downloading Kokoro (70 of 80 MB)';
  await expect(detail).toHaveText('Downloading Kokoro (70 of 80 MB)');

  lost = 'everything';
  const message = page.locator('#message');
  await expect(message).toHaveText(
    'The Manager is not answering. Trying again every few seconds.'
  );
  await expect(page.locator('#manager-health-text')).toHaveText(
    'Manager unavailable'
  );

  lost = 'nothing';
  await expect(message).toBeHidden();
  await expect(page.locator('#manager-health-text')).toHaveText(
    'Manager ready'
  );
});

test('Pandrator refreshes and controls the same engine state', async ({
  page
}) => {
  let service: RuntimeService = {
    id: 'tts.kokoro',
    component_id: 'kokoro',
    desired_running: true,
    endpoint: 'http://127.0.0.1:8880',
    process: { pid: 8123 },
    health: { state: 'healthy', service_id: 'tts.kokoro' }
  };
  const runtimeRequests: Array<{
    action: string;
    idempotencyKey: string | undefined;
  }> = [];
  await page.route('**/api/v1/manager/**', async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === '/api/v1/manager/status') {
      await fulfillJson(route, {
        available: true,
        configured: true,
        status: {
          configuration_revision: 1,
          active_operation_id: null
        }
      });
    } else if (path === '/api/v1/manager/components') {
      await fulfillJson(route, {
        items: [component('kokoro', 'Kokoro', 'tts.kokoro')]
      });
    } else if (path === '/api/v1/manager/services') {
      await fulfillJson(route, { items: [service] });
    } else if (path === '/api/v1/manager/releases') {
      await fulfillJson(route, { current: {}, items: [] });
    } else if (path.startsWith('/api/v1/manager/runtime/')) {
      const action = path.split('/').at(-1) ?? '';
      runtimeRequests.push({
        action,
        idempotencyKey: request.headers()['idempotency-key']
      });
      service = {
        ...service,
        desired_running: false,
        process: null,
        health: { ...service.health, state: 'stopped' }
      };
      await fulfillJson(route, { items: [service] });
    } else {
      await fulfillJson(route, {});
    }
  });

  await signIn(page);
  await page.goto('/providers?tab=local');
  const card = page.locator('#component-kokoro');
  await expect(card.getByText('Running', { exact: true })).toBeVisible();
  await card.getByRole('button', { name: 'Stop' }).click();

  await expect(card.getByText('Stopped', { exact: true })).toBeVisible();
  await expect(card.getByRole('button', { name: 'Start' })).toBeVisible();
  expect(runtimeRequests).toHaveLength(1);
  expect(runtimeRequests[0].action).toBe('stop');
  expect(runtimeRequests[0].idempotencyKey).toMatch(
    /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/
  );
});

test('A slow engine is shown as slow, with its last automatic restart', async ({
  page
}) => {
  const since = '2026-12-24T14:03:00+00:00';
  const service: RuntimeService = {
    id: 'tts.kokoro',
    component_id: 'kokoro',
    desired_running: true,
    endpoint: 'http://127.0.0.1:8880',
    process: { pid: 8123 },
    health: {
      state: 'degraded',
      service_id: 'tts.kokoro',
      details: { failure: 'timeout', since }
    },
    last_unrequested_restart: {
      at: '2026-12-23T09:30:00+00:00',
      reason: 'No answer for 120 seconds.'
    }
  };
  await page.route('**/api/v1/manager/**', async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/v1/manager/status') {
      await fulfillJson(route, {
        available: true,
        configured: true,
        status: { configuration_revision: 1, active_operation_id: null }
      });
    } else if (path === '/api/v1/manager/components') {
      await fulfillJson(route, {
        items: [component('kokoro', 'Kokoro', 'tts.kokoro')]
      });
    } else if (path === '/api/v1/manager/services') {
      await fulfillJson(route, { items: [service] });
    } else if (path === '/api/v1/manager/releases') {
      await fulfillJson(route, { current: {}, items: [] });
    } else {
      await fulfillJson(route, {});
    }
  });

  await signIn(page);
  await page.goto('/providers?tab=local');
  const card = page.locator('#component-kokoro');
  const time = await page.evaluate(
    (value) => new Date(value).toLocaleTimeString([], { timeStyle: 'short' }),
    since
  );
  await expect(card.getByText(`Slow to answer since ${time}`)).toBeVisible();
  await expect(
    card.getByText(/Restarted automatically on .*2026/)
  ).toContainText('No answer for 120 seconds.');
  // It is running, so it can be stopped; there is nothing to start.
  await expect(card.getByRole('button', { name: 'Stop' })).toBeVisible();
});

test('Pandrator sends selected Qwen and Fish install options to the manager', async ({
  page
}) => {
  const qwen = component('qwen3_tts', 'Qwen3-TTS', 'tts.qwen3');
  qwen.definition.install_options = [
    {
      key: 'initial_model',
      label: 'Initial voice mode',
      state_field: 'options',
      default: 'base',
      choices: [
        { value: 'base', label: 'Prebuilt voices' },
        { value: 'customvoice', label: 'Voice cloning' }
      ]
    },
    {
      key: 'model_size',
      label: 'Model size',
      state_field: 'options',
      default: '0.6b',
      choices: [
        { value: '0.6b', label: '0.6B' },
        { value: '1.7b', label: '1.7B' }
      ]
    },
    {
      key: 'precision',
      label: 'Precision',
      state_field: 'quantization',
      default: 'q8_0',
      choices: [
        { value: 'q8_0', label: 'Q8' },
        { value: 'f16', label: 'F16' }
      ]
    }
  ];
  qwen.desired.options = { initial_model: 'base', model_size: '0.6b' };
  qwen.desired.quantization = 'q8_0';
  qwen.inspection.resolved.options = {
    initial_model: 'base',
    model_size: '0.6b'
  };
  qwen.inspection.resolved.quantization = 'q8_0';

  const fish = component('fish_s2', 'Fish Speech S2 Pro', 'tts.fish_s2');
  fish.definition.install_options = [
    {
      key: 'precision',
      label: 'Model quantization',
      state_field: 'quantization',
      default: 'q8_0',
      choices: [
        { value: 'q8_0', label: 'Q8' },
        { value: 'q4_k_m', label: 'Q4 K M' }
      ]
    }
  ];
  fish.desired.present = false;
  fish.inspection.state = 'absent';

  const planRequests: Array<Record<string, unknown>> = [];
  await page.route('**/api/v1/manager/**', async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === '/api/v1/manager/status') {
      await fulfillJson(route, {
        available: true,
        configured: true,
        status: { configuration_revision: 7, active_operation_id: null }
      });
    } else if (path === '/api/v1/manager/components') {
      await fulfillJson(route, { items: [qwen, fish] });
    } else if (path === '/api/v1/manager/services') {
      await fulfillJson(route, { items: [] });
    } else if (path === '/api/v1/manager/releases') {
      await fulfillJson(route, { current: {}, items: [] });
    } else if (path === '/api/v1/manager/plans') {
      planRequests.push(request.postDataJSON() as Record<string, unknown>);
      await fulfillJson(route, {
        id: `plan-${planRequests.length}`,
        digest: `digest-${planRequests.length}`,
        kind: planRequests.length === 1 ? 'update' : 'install',
        tasks: [],
        warnings: [],
        confirmations: [],
        estimated_download_bytes: 0,
        estimated_disk_bytes: 0
      });
    } else {
      await fulfillJson(route, {});
    }
  });

  await signIn(page);
  await page.goto('/providers?tab=local');

  const qwenCard = page.locator('#component-qwen3_tts');
  await qwenCard.getByLabel('Initial voice mode').selectOption('customvoice');
  await qwenCard.getByLabel('Model size').selectOption('1.7b');
  await qwenCard.getByLabel('Precision').selectOption('f16');
  await qwenCard.getByRole('button', { name: 'Apply configuration' }).click();
  await expect.poll(() => planRequests.length).toBe(1);
  expect(planRequests[0]).toMatchObject({
    kind: 'update',
    desired: {
      qwen3_tts: {
        present: true,
        compute: 'cpu',
        quantization: 'f16',
        options: { initial_model: 'customvoice', model_size: '1.7b' }
      }
    },
    expected_revision: 7
  });
  await page.getByRole('button', { name: 'Close plan' }).click();

  const fishCard = page.locator('#component-fish_s2');
  await fishCard.getByLabel('Model quantization').selectOption('q4_k_m');
  await fishCard.getByRole('button', { name: 'Install locally' }).click();
  await expect.poll(() => planRequests.length).toBe(2);
  expect(planRequests[1]).toMatchObject({
    kind: 'install',
    desired: {
      fish_s2: {
        present: true,
        compute: 'cpu',
        quantization: 'q4_k_m',
        options: {}
      }
    },
    expected_revision: 7
  });
});

test('Pandrator installs selected audio.cpp models and mutes absent compatibility engines', async ({
  page
}, testInfo) => {
  const audioCpp = component('audio_cpp', 'audio.cpp', 'tts.audio_cpp');
  audioCpp.desired.present = false;
  audioCpp.desired.compute = 'auto';
  audioCpp.desired.options = {};
  audioCpp.inspection.state = 'absent';
  audioCpp.inspection.resolved.platform = 'Linux';
  audioCpp.inspection.resolved.options = {};
  audioCpp.definition.compute_variants = ['auto', 'cpu', 'vulkan', 'cuda'];
  audioCpp.definition.models = [
    {
      id: 'qwen3_tts_1_7b_base_q8_0',
      label: 'Qwen3-TTS 1.7B Base Q8_0',
      description: 'Reference-audio cloning.',
      model_info: {
        id: 'qwen3_tts_1_7b_base_q8_0',
        label: 'Qwen3-TTS 1.7B Base Q8_0',
        family: 'qwen3_tts',
        category: 'tts',
        capabilities: ['voice_cloning'],
        recommended_for: 'Multilingual cloned narration',
        supported_languages: ['en', 'pl'],
        license: { name: 'Apache-2.0', commercial_use: 'permitted' }
      },
      license_name: 'Apache-2.0',
      license_url: 'https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-Base'
    },
    {
      id: 'fireredtts3_base_q8_0',
      label: 'FireRedTTS3 Base Q8_0',
      description: 'Experimental multilingual cloning.',
      model_info: {
        id: 'fireredtts3_base_q8_0',
        label: 'FireRedTTS3 Base Q8_0',
        family: 'fireredtts3',
        category: 'tts',
        capabilities: ['voice_cloning']
      },
      license_name: 'Apache-2.0'
    }
  ];
  const legacyQwen = component('qwen_tts', 'Legacy Qwen backend', 'tts.qwen');
  legacyQwen.definition.catalogue_role = 'compatibility';
  legacyQwen.desired.present = false;
  legacyQwen.inspection.state = 'absent';

  const planRequests: Array<Record<string, unknown>> = [];
  await page.route('**/api/v1/manager/**', async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === '/api/v1/manager/status') {
      await fulfillJson(route, {
        available: true,
        configured: true,
        status: { configuration_revision: 9, active_operation_id: null }
      });
    } else if (path === '/api/v1/manager/components') {
      await fulfillJson(route, { items: [audioCpp, legacyQwen] });
    } else if (path === '/api/v1/manager/services') {
      await fulfillJson(route, { items: [] });
    } else if (path === '/api/v1/manager/releases') {
      await fulfillJson(route, { current: {}, items: [] });
    } else if (path === '/api/v1/manager/plans') {
      planRequests.push(request.postDataJSON() as Record<string, unknown>);
      await fulfillJson(route, {
        id: 'audio-cpp-plan',
        digest: 'audio-cpp-digest',
        kind: 'install',
        tasks: [],
        warnings: [],
        confirmations: [],
        estimated_download_bytes: 0,
        estimated_disk_bytes: 0
      });
    } else {
      await fulfillJson(route, {});
    }
  });

  await signIn(page);
  await page.goto('/providers?tab=local');

  const audioCard = page.locator('#component-audio_cpp');
  await expect(audioCard).toBeVisible();
  await expect(page.locator('#component-qwen_tts')).toHaveCount(0);
  await page.getByRole('button', { name: /Older engines/ }).click();
  await expect(page.locator('#component-qwen_tts')).toBeVisible();

  // Nothing is chosen for the person, so there is nothing to install yet.
  await expect(audioCard.getByRole('checkbox', { checked: true })).toHaveCount(
    0
  );
  await expect(
    audioCard.getByRole('button', { name: 'Install locally' })
  ).toBeDisabled();
  await audioCard.getByLabel('I want').selectOption('clone');
  await audioCard.getByLabel('Search all models').fill('FireRed');
  await expect(
    audioCard.getByRole('checkbox', { name: /Qwen3-TTS/ })
  ).toHaveCount(0);
  await audioCard.getByRole('checkbox', { name: /FireRedTTS3/ }).check();
  await audioCard.getByLabel('Search all models').fill('');
  await audioCard.getByRole('checkbox', { name: /Qwen3-TTS/ }).check();
  await expect(
    audioCard.getByText('English, Polish', { exact: false }).first()
  ).toBeVisible();
  await audioCard.screenshot({
    path: testInfo.outputPath('audio-model-installation.png')
  });
  await audioCard.getByRole('button', { name: 'Install locally' }).click();
  await expect.poll(() => planRequests.length).toBe(1);
  expect(planRequests[0]).toMatchObject({
    kind: 'install',
    desired: {
      audio_cpp: {
        present: true,
        compute: 'auto',
        options: {
          models: expect.arrayContaining([
            'qwen3_tts_1_7b_base_q8_0',
            'fireredtts3_base_q8_0'
          ]),
          start_after_install: true
        }
      }
    },
    expected_revision: 9
  });
});

test('what is chosen for an engine stays until it is applied', async ({
  page
}) => {
  const model = (id: string, label: string) => ({
    id,
    label,
    model_info: {
      id,
      label,
      family: id,
      category: 'tts' as const,
      capabilities: ['voice_cloning']
    }
  });
  const audioCpp = component('audio_cpp', 'audio.cpp', 'tts.audio_cpp');
  audioCpp.definition.models = [
    model('first_q8_0', 'First model'),
    model('second_q8_0', 'Second model')
  ];
  audioCpp.desired.options = { models: ['first_q8_0'] };
  audioCpp.inspection.installed_model_ids = ['first_q8_0'];
  const kokoro = component('kokoro', 'Kokoro', 'tts.kokoro');
  const kokoroService: RuntimeService = {
    id: 'tts.kokoro',
    component_id: 'kokoro',
    desired_running: false,
    endpoint: 'http://127.0.0.1:9',
    process: null,
    health: { state: 'stopped', service_id: 'tts.kokoro' }
  };
  const planRequests: Array<Record<string, unknown>> = [];
  let preflight: unknown[] = [];
  let submitted = false;
  await page.route('**/api/v1/manager/**', async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === '/api/v1/manager/status')
      return fulfillJson(route, {
        available: true,
        configured: true,
        status: { configuration_revision: 3, active_operation_id: null }
      });
    if (path === '/api/v1/manager/components')
      return fulfillJson(route, { items: [audioCpp, kokoro] });
    if (path === '/api/v1/manager/services')
      return fulfillJson(route, { items: [kokoroService] });
    if (path === '/api/v1/manager/releases')
      return fulfillJson(route, { current: {}, items: [] });
    if (path === '/api/v1/manager/runtime/start') {
      kokoroService.desired_running = true;
      kokoroService.process = { pid: 1 };
      kokoroService.health.state = 'healthy';
      return fulfillJson(route, {});
    }
    if (path === '/api/v1/manager/plans') {
      const body = request.postDataJSON() as Record<string, unknown>;
      planRequests.push(body);
      return fulfillJson(route, {
        id: 'plan',
        digest: 'digest',
        kind: body.kind,
        desired: body.desired,
        tasks: [{ id: 'one', label: 'Do it', kind: 'x' }],
        preflight,
        warnings: [],
        confirmations: [],
        estimated_download_bytes: 0,
        estimated_disk_bytes: 0
      });
    }
    if (path.startsWith('/api/v1/manager/operations')) {
      submitted = true;
      audioCpp.inspection.installed_model_ids = ['second_q8_0'];
      return fulfillJson(route, {
        id: 'operation',
        state: 'succeeded',
        progress: 1
      });
    }
    return fulfillJson(route, {});
  });

  await signIn(page);
  await page.goto('/providers?tab=local');
  const audioCard = page.locator('#component-audio_cpp');
  const first = audioCard.getByRole('checkbox', { name: /First model/ });
  const second = audioCard.getByRole('checkbox', { name: /Second model/ });
  const showEverything = () =>
    audioCard.getByLabel('I want').selectOption({ label: 'Everything' });
  await expect(first).toBeChecked();
  await showEverything();
  await second.check();
  await first.uncheck();

  // Another engine starts and the list is read again.
  const kokoroCard = page.locator('#component-kokoro');
  await kokoroCard.getByRole('button', { name: 'Start' }).click();
  await expect(kokoroCard.getByText('Running')).toBeVisible();
  await expect(second).toBeChecked();
  await expect(first).not.toBeChecked();

  // The page is left and opened again.
  await page.getByRole('link', { name: 'Home' }).first().click();
  await expect(audioCard).toHaveCount(0);
  await page.goBack();
  await showEverything();
  await expect(second).toBeChecked();
  await expect(first).not.toBeChecked();

  // A plan with a problem says so and cannot be started.
  const dialog = page.getByRole('dialog');
  preflight = [
    { code: 'disk.space', status: 'error', message: 'The disk is full.' }
  ];
  await audioCard.getByRole('button', { name: 'Apply model changes' }).click();
  await expect(
    dialog.getByRole('heading', { name: 'Update audio.cpp' })
  ).toBeVisible();
  await expect(
    dialog.getByRole('button', { name: 'Update audio.cpp' })
  ).toBeDisabled();
  await expect(dialog.getByText('This cannot start until')).toBeVisible();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  preflight = [];

  // Applied: what is installed is what counts from here on.
  await audioCard.getByRole('button', { name: 'Apply model changes' }).click();
  await dialog.getByRole('button', { name: 'Update audio.cpp' }).click();
  await expect.poll(() => submitted).toBe(true);
  await expect(
    audioCard.getByRole('button', { name: 'Check/update' })
  ).toBeVisible();
  await expect(second).toBeChecked();

  // Removing it needs no model.
  await second.uncheck();
  await audioCard.getByRole('button', { name: 'Uninstall' }).click();
  await expect(
    dialog.getByRole('button', { name: 'Uninstall audio.cpp' })
  ).toBeEnabled();
  expect(planRequests.at(-1)).toMatchObject({
    kind: 'remove',
    desired: { audio_cpp: { present: false } }
  });
  await dialog.getByRole('button', { name: 'Cancel' }).click();

  // Pandrator itself, with all projects, is removed on the Manager's page.
  await expect(
    page.getByRole('heading', { name: 'Uninstall Pandrator' })
  ).toBeVisible();
  await expect(page.getByText('Also delete my projects')).toHaveCount(0);
  await expect(page.getByText('Open setup / recovery')).toBeVisible();
});

test('Pandrator reviews eligible local updates as one exact batch plan', async ({
  page
}) => {
  const kokoro = component('kokoro', 'Kokoro', 'tts.kokoro');
  kokoro.inspection.installed_revision =
    'abcdef1234567890abcdef1234567890abcdef12';
  kokoro.desired = {
    present: true,
    compute: 'cpu',
    quantization: 'q8_0',
    options: { model_size: 'medium', start_after_install: true }
  };
  kokoro.inspection.resolved = {
    compute: 'cpu',
    platform: 'test',
    quantization: 'q8_0',
    options: { model_size: 'medium' }
  };
  const fish = component('fish_speech', 'Fish Speech', 'tts.fish_speech');
  fish.desired.options = { model: 's2-pro' };
  fish.inspection.resolved.options = { model: 's2-pro' };
  const degraded = component('degraded', 'Needs repair', 'tts.degraded');
  degraded.inspection.state = 'degraded';
  const absent = component('absent', 'Not installed', 'tts.absent');
  absent.inspection.state = 'absent';
  const removeOnly = component('remove_only', 'Remove only', 'tts.remove');
  removeOnly.definition.supported_actions = ['remove'];
  const upToDate = component('current', 'Up to date', 'tts.current');
  const pandrator = component('pandrator', 'Pandrator', null);

  const planRequests: Array<Record<string, unknown>> = [];
  await page.route('**/api/v1/manager/**', async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === '/api/v1/manager/status') {
      await fulfillJson(route, {
        available: true,
        configured: true,
        status: { configuration_revision: 11, active_operation_id: null }
      });
    } else if (path === '/api/v1/manager/components') {
      await fulfillJson(route, {
        items: [pandrator, kokoro, fish, upToDate, degraded, absent, removeOnly]
      });
    } else if (path === '/api/v1/manager/updates') {
      await fulfillJson(route, {
        components: {
          kokoro: { newer: null },
          fish_speech: { newer: true },
          current: { newer: false }
        }
      });
    } else if (path === '/api/v1/manager/services') {
      await fulfillJson(route, { items: [] });
    } else if (path === '/api/v1/manager/releases') {
      await fulfillJson(route, { current: {}, items: [] });
    } else if (path === '/api/v1/manager/plans') {
      planRequests.push(request.postDataJSON() as Record<string, unknown>);
      await fulfillJson(route, {
        id: 'batch-plan',
        digest: 'batch-digest',
        kind: 'update',
        tasks: [],
        warnings: [],
        confirmations: [],
        estimated_download_bytes: 0,
        estimated_disk_bytes: 0
      });
    } else {
      await fulfillJson(route, {});
    }
  });

  await signIn(page);
  await page.goto('/providers?tab=local');
  const card = page.locator('#component-kokoro');
  await expect(card.getByText('rev abcdef12', { exact: true })).toBeVisible();
  await expect(
    card.locator(
      '[title="Installed revision abcdef1234567890abcdef1234567890abcdef12"]'
    )
  ).toBeVisible();

  const batchButton = page.getByRole('button', {
    name: 'Review updates (2)'
  });
  await expect(batchButton).toBeEnabled();
  await batchButton.click();
  await expect.poll(() => planRequests.length).toBe(1);

  expect(planRequests[0]).toMatchObject({
    kind: 'update',
    expected_revision: 11,
    desired: {
      kokoro: {
        present: true,
        compute: 'cpu',
        quantization: 'q8_0',
        options: { model_size: 'medium', start_after_install: false }
      },
      fish_speech: {
        present: true,
        compute: 'cpu',
        options: { model: 's2-pro', start_after_install: false }
      }
    }
  });
  expect(
    Object.keys(planRequests[0].desired as Record<string, unknown>)
  ).toEqual(['kokoro', 'fish_speech']);
});

test('Manager keeps the version chosen for a model that is unchecked', async ({
  page
}) => {
  await installManagerFixture(page);
  const audio = component('audio_cpp', 'audio.cpp', 'tts.audio_cpp');
  const small = { graphics_memory_bytes: 2 * GIB, graphics_speed: 20 };
  audio.definition.models = [
    audioModel('kokoro_82m_q8_0', 'Kokoro 82M Q8_0', {
      capabilities: ['prebuilt_voices'],
      measured: small
    }),
    audioModel('kokoro_82m_f16', 'Kokoro 82M F16', {
      capabilities: ['prebuilt_voices'],
      measured: small
    })
  ];
  audio.desired.options.models = ['kokoro_82m_q8_0'];
  audio.inspection.installed_model_ids = ['kokoro_82m_q8_0'];
  await page.route('**/v1/components', (route) =>
    fulfillJson(route, { items: [audio] })
  );
  let looking = true;
  await page.route('**/v1/computer', (route) =>
    fulfillJson(route, {
      computer: { graphics: looking ? null : [], processor_threads: 8 }
    })
  );
  await page.goto('/recovery');
  const line = page.locator('#computer-line');
  await expect(line).toContainText('graphics card not checked yet');
  looking = false;
  await page.reload();
  await expect(line).toContainText('no separate graphics card');

  const row = page.locator('.model-item').filter({ hasText: 'Kokoro 82M' });
  await row.getByRole('checkbox').uncheck();
  await row.locator('summary').click();
  await row.getByLabel('Version').selectOption('kokoro_82m_f16');
  await expect(row.getByLabel('Version')).toHaveValue('kokoro_82m_f16');
  await row.getByRole('checkbox').check();
  await expect(row.getByLabel('Version')).toHaveValue('kokoro_82m_f16');
});

for (const width of [1280, 390]) {
  test(`standalone Manager lists models by what runs and keeps a selection at ${width}px`, async ({
    page
  }, testInfo) => {
    await page.setViewportSize({ width, height: 950 });
    await installManagerFixture(page);
    const audio = component('audio_cpp', 'audio.cpp', 'tts.audio_cpp');
    audio.desired = { present: true, compute: 'vulkan', options: {} };
    const small = { graphics_memory_bytes: 2 * GIB, graphics_speed: 20 };
    const models = {
      base: 'qwen3_tts_1_7b_base_q8_0',
      baseFull: 'qwen3_tts_1_7b_base_f16',
      ready: 'kokoro_82m_q8_0',
      german: 'pocket_tts_german_q8_0',
      huge: 'giant_tts_q8_0'
    };
    audio.definition.models = [
      audioModel(models.base, 'Qwen3-TTS 1.7B Base Q8_0', {
        capabilities: ['voice_cloning'],
        languages: ['en', 'pl'],
        recommended: 'Multilingual cloned narration',
        measured: { graphics_memory_bytes: 4 * GIB, graphics_speed: 9 }
      }),
      audioModel(models.baseFull, 'Qwen3-TTS 1.7B Base F16', {
        capabilities: ['voice_cloning'],
        languages: ['en', 'pl'],
        measured: { graphics_memory_bytes: 6 * GIB, graphics_speed: 8 }
      }),
      audioModel(models.ready, 'Kokoro 82M Q8_0', {
        capabilities: ['prebuilt_voices'],
        measured: small
      }),
      audioModel(models.german, 'Pocket TTS German Q8_0', {
        capabilities: ['voice_cloning'],
        languages: ['de'],
        measured: { ...small, misread_languages: ['de'] }
      }),
      audioModel(models.huge, 'Giant TTS Q8_0', {
        capabilities: ['voice_cloning'],
        languages: ['de'],
        measured: { graphics_memory_bytes: 40 * GIB, graphics_speed: 2 }
      })
    ];
    audio.desired.options.models = [models.ready];
    audio.inspection.installed_model_ids = [models.ready];
    await page.route('**/v1/components', (route) =>
      fulfillJson(route, { items: [audio] })
    );
    const plans: Array<Record<string, unknown>> = [];
    await page.route('**/v1/plans', async (route) => {
      plans.push(route.request().postDataJSON());
      await fulfillJson(route, {
        id: 'test-plan',
        digest: 'test-digest',
        kind: 'update',
        tasks: [],
        warnings: [],
        confirmations: [],
        estimated_download_bytes: 0,
        estimated_disk_bytes: 0
      });
    });
    const errors: string[] = [];
    page.on('pageerror', (error) => errors.push(error.message));
    await page.goto('/recovery');

    const panel = page.locator('#models-panel');
    const row = (name: string) =>
      panel.locator('.model-item').filter({ hasText: name });
    await expect(panel.locator('#computer-line')).toContainText('Test card');
    await expect(row('Kokoro 82M').getByText('Installed')).toBeVisible();
    await expect(row('Pocket TTS German')).toHaveCount(0);

    await panel.getByLabel('I want').selectOption('clone');
    await expect(row('Qwen3-TTS')).toContainText('Runs well');
    // What is installed stays in the list whatever is asked for.
    await expect(row('Kokoro 82M')).toBeVisible();
    await expect(row('Giant TTS')).toHaveCount(0);
    await panel.getByRole('button', { name: /needs a larger card/ }).click();
    await expect(row('Giant TTS')).toContainText('graphics card');

    await panel.getByLabel('Language').selectOption('de');
    await expect(row('Qwen3-TTS')).toHaveCount(0);
    await expect(row('Pocket TTS German')).toContainText(
      'Added or lost words in a test recording in German'
    );
    await row('Pocket TTS German').getByRole('checkbox').check();
    await panel.getByLabel('Language').selectOption('');

    // Two versions of a model are one row; the other one replaces it.
    await expect(row('Qwen3-TTS')).toHaveCount(1);
    await row('Qwen3-TTS').getByRole('checkbox').check();
    await row('Qwen3-TTS').locator('summary').click();
    await expect(
      row('Qwen3-TTS').getByText(
        'Recommended for: Multilingual cloned narration'
      )
    ).toBeVisible();
    const version = row('Qwen3-TTS').getByLabel('Version');
    await expect(version).toContainText('runs well here');
    await version.selectOption(models.baseFull);

    // The versions follow the choice of computer like the row itself.
    await page.locator('#computer-memory').selectOption('0');
    await expect(version).not.toContainText('runs well here');
    await expect(version).toHaveValue(models.baseFull);
    await page.locator('#computer-memory').selectOption('');
    await expect(version).toContainText('runs well here');

    await page
      .getByRole('button', { name: 'Refresh manager status', exact: true })
      .click();
    await expect(row('Qwen3-TTS').getByRole('checkbox')).toBeChecked();
    await row('Kokoro 82M').getByRole('checkbox').uncheck();
    await expect(row('Kokoro 82M').getByText('Will be removed')).toBeVisible();
    const bar = page.locator('#selection-bar');
    await expect(bar).toContainText('Add ');
    await expect(bar).toContainText('Qwen3-TTS');
    await expect(bar).toContainText('Remove Kokoro 82M');
    await panel.screenshot({
      path: testInfo.outputPath(`manager-models-${width}.png`)
    });
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= window.innerWidth
      )
    ).toBe(true);
    await bar.getByRole('button', { name: 'Review' }).click();
    await expect.poll(() => plans.length).toBe(1);
    expect(plans[0]).toMatchObject({
      desired: {
        audio_cpp: { options: { models: [models.german, models.baseFull] } }
      }
    });
    expect(errors).toEqual([]);
  });
}

test('the Manager page has no serious or critical accessibility violations', async ({
  page
}) => {
  await installManagerFixture(page);
  await page.goto('/recovery');
  await expect(page.locator('#manager-health-text')).toHaveText(
    'Manager ready'
  );
  const result = await new AxeBuilder({ page })
    .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'])
    .analyze();
  const blocking = result.violations
    .filter((violation) =>
      ['serious', 'critical'].includes(violation.impact ?? '')
    )
    .map((violation) => ({
      id: violation.id,
      impact: violation.impact,
      description: violation.description,
      targets: violation.nodes.map((node) => node.target.join(' '))
    }));
  expect(blocking).toEqual([]);
});

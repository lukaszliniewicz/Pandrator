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
  await page.route('**/recovery/app.js', (route) =>
    route.fulfill({
      contentType: 'text/javascript',
      path: resolve(managerStatic, 'app.js')
    })
  );
  await page.route('**/recovery/model-groups.js', (route) =>
    route.fulfill({
      contentType: 'text/javascript',
      path: resolve(managerStatic, 'model-groups.js')
    })
  );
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

for (const [resolved, model] of [
  ['cpu', 'kokoro_82m_q8_0'],
  ['vulkan', 'qwen3_tts_1_7b_customvoice_q8_0']
]) {
  test(`first setup narrates with a model that keeps up on ${resolved}`, async ({
    page
  }) => {
    await installManagerFixture(page);
    const audio = component('audio_cpp', 'audio.cpp', 'tts.audio_cpp');
    audio.desired = { present: false, compute: 'auto', options: {} };
    audio.inspection.state = 'absent';
    audio.definition.models = [
      'qwen3_tts_1_7b_customvoice_q8_0',
      'kokoro_82m_q8_0'
    ].map((id) => ({ id, label: id }));
    audio.compute_choices = [
      { value: 'auto', label: 'Automatic', available: true, resolved }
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
    await page.goto('/recovery');
    const narrate = page.locator('.setup-goal[data-goal="narrate"]');
    await expect(narrate).toContainText(model);
    await narrate.click();
    await expect(narrate).toHaveAttribute('aria-pressed', 'true');
    expect(
      await page.evaluate(
        `controlsFor(snapshot.components.find((item) => item.definition.id === 'audio_cpp')).options.models`
      )
    ).toEqual([model]);
  });
}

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
          message: 'Kokoro stopped while it was being set up (exit code 1).'
        }
      }
    }
  };
  await page.route('**/v1/operations', (route) =>
    fulfillJson(route, { items: [operation] })
  );
  await page.route('**/v1/application/launch', (route) =>
    fulfillJson(route, { launch_url: 'http://127.0.0.1:9/launched' })
  );
  await page.goto('/recovery');
  await expect(page.locator('[data-component-id="kokoro"]')).toBeAttached();

  // As if this page had started that installation.
  await page.evaluate(
    `pendingInstallOperationId = '${operation.id}'; finishPendingInstall()`
  );
  const message = page.locator('#message');
  await expect(message).toContainText('Pandrator is installed and running.');
  await expect(message).toContainText(
    'Kokoro was not installed: Kokoro stopped while it was being set up'
  );
  expect(new URL(page.url()).pathname).toBe('/recovery');

  await page.getByRole('tab', { name: 'Activity' }).click();
  await expect(page.locator('#activity')).toContainText(
    'Kokoro was not installed'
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
        family: 'fireredtts3'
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
  await audioCard.getByLabel('Compute backend').selectOption('cuda');
  await expect(
    audioCard.getByText(/Linux CUDA archive is a best-effort build/)
  ).toBeVisible();
  await expect(
    audioCard.getByRole('link', { name: 'open an issue' })
  ).toHaveAttribute(
    'href',
    'https://github.com/lukaszliniewicz/Pandrator/issues/new'
  );
  await audioCard.getByLabel('Compute backend').selectOption('auto');
  await expect(page.locator('#component-qwen_tts')).toHaveCount(0);
  await page.getByRole('button', { name: /Compatibility backends/ }).click();
  await expect(page.locator('#component-qwen_tts')).toBeVisible();

  await expect(
    audioCard.getByRole('checkbox', { name: /FireRedTTS3 Base Q8_0/ })
  ).toHaveCount(0);
  await audioCard.getByLabel('Recommended and selected packages').uncheck();
  await audioCard.getByLabel('Find a package').fill('FireRed');
  await expect(
    audioCard.getByRole('checkbox', { name: /Qwen3-TTS/ })
  ).toHaveCount(0);
  await audioCard.getByLabel('Find a package').fill('');
  await audioCard
    .getByText('Languages, licence and controls', { exact: true })
    .first()
    .click();
  await expect(
    audioCard.getByText('English, Polish', { exact: false })
  ).toBeVisible();
  await audioCard.screenshot({
    path: testInfo.outputPath('audio-model-installation.png')
  });
  await audioCard.getByRole('button', { name: /^FireRed 1$/ }).click();
  await audioCard.getByRole('button', { name: /^FireRedTTS3/ }).click();
  await audioCard
    .getByRole('checkbox', { name: /FireRedTTS3 Base Q8_0/ })
    .click();
  await audioCard.getByRole('button', { name: 'Install locally' }).click();
  await expect.poll(() => planRequests.length).toBe(1);
  expect(planRequests[0]).toMatchObject({
    kind: 'install',
    desired: {
      audio_cpp: {
        present: true,
        compute: 'auto',
        options: {
          models: ['qwen3_tts_1_7b_base_q8_0', 'fireredtts3_base_q8_0'],
          start_after_install: true
        }
      }
    },
    expected_revision: 9
  });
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
        items: [pandrator, kokoro, fish, degraded, absent, removeOnly]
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

for (const width of [1280, 390]) {
  test(`standalone Manager groups packages and preserves selections at ${width}px`, async ({
    page
  }, testInfo) => {
    await page.setViewportSize({ width, height: 950 });
    await installManagerFixture(page);
    const audio = component('audio_cpp', 'audio.cpp', 'tts.audio_cpp');
    const ids = [
      'qwen3_tts_1_7b_base_q8_0',
      'qwen3_tts_1_7b_base_f16',
      'qwen3_tts_1_7b_customvoice_q8_0',
      'qwen3_tts_1_7b_voicedesign_q8_0',
      'pocket_tts_english_q8_0',
      'pocket_tts_german_q8_0'
    ];
    audio.definition.models = ids.map((id, index) => ({
      id,
      label: id,
      model_info: {
        id,
        label: id,
        family: id.startsWith('qwen') ? 'qwen3_tts' : 'pocket_tts',
        supported_languages: id.includes('german') ? ['de'] : ['en'],
        capabilities: id.includes('customvoice')
          ? ['prebuilt_voices', 'instructions']
          : id.includes('voicedesign')
            ? ['voice_design', 'instructions']
            : ['voice_cloning'],
        recommended_for: index === 0 ? 'Multilingual cloned narration' : ''
      }
    }));
    audio.desired.options.models = [ids[0], ids[2], 'retired_saved_package'];
    audio.inspection.installed_model_ids = [ids[1]];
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
    await page
      .locator('#provider-catalogue')
      .evaluate((element: HTMLDetailsElement) => {
        element.open = true;
      });
    await page.locator('.component-section').evaluateAll((elements) =>
      elements.forEach((element) => {
        (element as HTMLDetailsElement).open = true;
      })
    );
    const card = page.locator('[data-component-id="audio_cpp"]');
    await card.locator(':scope > summary').click();
    await expect(
      card.getByText('4 of 7 packages', { exact: true })
    ).toBeVisible();
    const family = card
      .locator('.model-family')
      .filter({ has: page.locator('summary', { hasText: 'Qwen3-TTS' }) });
    await family.locator(':scope > summary').click();
    const base = family
      .locator('.model-variant')
      .filter({ hasText: '1.7B Base' });
    await base.locator('summary').click();
    await expect(
      base.getByText('Recommended for: Multilingual cloned narration')
    ).toBeVisible();
    await expect(
      base.getByText('Removal proposed', { exact: true })
    ).toBeVisible();
    await expect(
      base.getByRole('checkbox', { name: new RegExp(ids[0]) })
    ).toBeChecked();
    await base.getByRole('checkbox', { name: new RegExp(ids[1]) }).check();
    await card.getByLabel('Recommended and selected packages').uncheck();
    await card
      .getByRole('combobox', { name: 'Capability', exact: true })
      .selectOption('instructions');
    await expect(
      card.getByRole('checkbox', { name: new RegExp(ids[2]) })
    ).toBeVisible();
    await expect(
      card.getByRole('checkbox', { name: new RegExp(ids[0]) })
    ).toBeHidden();
    await card
      .getByRole('combobox', { name: 'Capability', exact: true })
      .selectOption('');
    await card.getByLabel('Find a package').fill('German');
    await expect(
      card.getByRole('checkbox', { name: new RegExp(ids[5]) })
    ).toBeVisible();
    await expect(
      card.getByRole('checkbox', { name: new RegExp(ids[0]) })
    ).not.toBeVisible();
    await card.getByRole('checkbox', { name: new RegExp(ids[5]) }).check();
    await card.getByLabel('Find a package').fill('');
    await card.getByLabel('Recommended and selected packages').check();
    await expect(
      card.getByText('5 of 7 packages', { exact: true })
    ).toBeVisible();
    await page
      .getByRole('button', { name: 'Refresh manager status', exact: true })
      .click();
    await expect(
      base.getByRole('checkbox', { name: new RegExp(ids[1]) })
    ).toBeChecked();
    await card.getByLabel('Find a package').fill('retired_saved_package');
    await expect(
      card.getByRole('checkbox', { name: /retired_saved_package/ })
    ).toBeChecked();
    await card
      .getByRole('checkbox', { name: /retired_saved_package/ })
      .uncheck();
    await card.getByLabel('Find a package').fill('');
    await card.screenshot({
      path: testInfo.outputPath(`manager-models-${width}.png`)
    });
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= window.innerWidth
      )
    ).toBe(true);
    await card.getByRole('button', { name: 'Review model changes' }).click();
    await expect.poll(() => plans.length).toBe(1);
    expect(plans[0]).toMatchObject({
      desired: {
        audio_cpp: { options: { models: [ids[0], ids[2], ids[1], ids[5]] } }
      }
    });
    expect(errors).toEqual([]);
  });
}

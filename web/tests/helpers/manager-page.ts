/** The Manager's own page with a small, controllable Manager behind it. */
import { expect, type Page, type Route } from '@playwright/test';
import { resolve } from 'node:path';
import type { AudioCppModelInfo } from '../../src/lib/audio-cpp-catalogue';

export type RuntimeService = {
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

export type ManagerComponent = {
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

export const GIB = 1024 ** 3;
export const managerStatic = resolve(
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

export const component = (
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

export const audioModel = (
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

export async function fulfillJson(route: Route, body: unknown) {
  await route.fulfill({
    contentType: 'application/json',
    body: JSON.stringify(body)
  });
}

export async function installManagerFixture(page: Page) {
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
  await page.route('**/recovery/*.js', (route) =>
    route.fulfill({
      contentType: 'text/javascript',
      path: resolve(
        managerStatic,
        route.request().url().split('/').at(-1) ?? ''
      )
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
    } else if (path === '/v1/doctor/library') {
      await fulfillJson(route, {
        running: false,
        finished_at: null,
        estimated_percent: null,
        result: null
      });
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

/** An idle page looks every 15 seconds; shown again, it looks at once. */
export async function lookAgain(page: Page) {
  const answered = page.waitForResponse('**/v1/components');
  // The page writes the state down anew when it has all answers.
  await page.evaluate(() => {
    document.querySelector('#status')!.textContent = 'not read yet';
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await answered;
  await expect(page.locator('#status')).not.toHaveText('not read yet');
}

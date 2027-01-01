import { expect, test, type Page } from '@playwright/test';
import {
  audioModel,
  component,
  fulfillJson,
  installManagerFixture,
  lookAgain
} from './helpers/manager-page';

const network = (application: Record<string, unknown> = {}) => ({
  application: {
    mode: 'local',
    bind_host: '127.0.0.1',
    port: 8097,
    remote_enabled: false,
    browser_url: 'http://127.0.0.1:8097',
    trusted_hosts: [],
    proxy_hops: 0,
    owner_authentication_initialized: false,
    private_network_candidates: [
      { url: 'http://192.168.1.5:8097', interface: 'eth0' }
    ],
    ...application
  },
  manager: { remote_enabled: false, browser_url: 'http://127.0.0.1:8098' }
});

const plan = (body: {
  kind: string;
  desired: Record<string, { present: boolean }>;
}) => ({
  id: 'plan-1',
  digest: 'd'.repeat(64),
  kind: body.kind,
  desired: body.desired,
  tasks: Object.keys(body.desired).map((id) => ({
    id: `${id}:download`,
    label: `Download ${id}`,
    component_id: id
  })),
  impacts: {},
  preflight: [],
  confirmations: [],
  warnings: []
});

/** Counts what is rewritten where a screen reader listens. */
async function watchLiveRegions(page: Page) {
  await page.evaluate(() => {
    const counts: Record<string, number> = {};
    Object.assign(window, { rewritten: counts });
    for (const node of document.querySelectorAll(
      '[aria-live], [role=status], [role=alert]'
    ))
      new MutationObserver((changes) => {
        counts[node.id] = (counts[node.id] ?? 0) + changes.length;
      }).observe(node, {
        childList: true,
        characterData: true,
        subtree: true
      });
  });
  return () =>
    page.evaluate(() => (window as unknown as { rewritten: object }).rewritten);
}

test('reading the Manager again leaves the focus and the live regions alone', async ({
  page
}) => {
  await installManagerFixture(page);
  let reads = 0;
  await page.route('**/v1/operations', async (route) => {
    reads += 1;
    await fulfillJson(route, {
      items: [
        {
          id: 'op-failed',
          kind: 'update',
          state: 'failed',
          progress: 0.4,
          error_code: 'download_failed',
          error_message: 'The connection was lost.',
          created_at: '2026-12-28T12:00:00Z',
          recovery: { failure: { explanation: 'No answer.', retry: true } }
        }
      ]
    });
  });
  await page.goto('/recovery');
  await expect(page.getByText('The changes were not applied')).toBeVisible();
  const rewritten = await watchLiveRegions(page);

  for (const [tab, name] of [
    ['Maintenance', 'Repair installation'],
    ['Activity', 'Stop Kokoro']
  ]) {
    await page.getByRole('tab', { name: tab }).click();
    if (tab === 'Activity')
      await page.getByText('Advanced service details').click();
    const button = page.getByRole('button', { name }).last();
    await button.focus();
    const before = reads;
    await lookAgain(page);
    await lookAgain(page);
    expect(reads).toBeGreaterThan(before + 1);
    await expect(button).toBeFocused();
  }
  expect(await rewritten()).toEqual({});

  // A button that works keeps the keyboard's place too.
  await page.keyboard.press('Enter');
  await expect(
    page.getByRole('button', { name: 'Start Kokoro' })
  ).toBeFocused();
  await expect(page.locator('#message')).toHaveText('Kokoro stopped.');

  // A failure that has been read is not shown again after a reload.
  await page.getByRole('button', { name: 'Dismiss' }).click();
  await page.reload();
  await expect(page.locator('#manager-health-text')).toHaveText(
    'Manager ready'
  );
  await expect(page.getByText('The changes were not applied')).toBeHidden();
});

test('a model added elsewhere is neither offered for removal nor lost in a repair', async ({
  page
}) => {
  await installManagerFixture(page);
  const audio = component('audio_cpp', 'audio.cpp', 'tts.audio_cpp');
  audio.definition.models = [
    audioModel('pocket_tts_english_q8_0', 'PocketTTS', {
      capabilities: ['prebuilt_voices']
    }),
    audioModel('kokoro_82m_q8_0', 'Kokoro 82M', {
      capabilities: ['prebuilt_voices']
    }),
    audioModel('supertonic_3_q8_0', 'Supertonic 3', {
      capabilities: ['prebuilt_voices']
    })
  ];
  const installed = ['pocket_tts_english_q8_0'];
  await page.route('**/v1/components', (route) => {
    audio.inspection.installed_model_ids = [...installed];
    audio.desired.options = { models: [...installed] };
    return fulfillJson(route, {
      items: [component('pandrator', 'Pandrator', null), audio]
    });
  });
  const plans: Array<Parameters<typeof plan>[0]> = [];
  await page.route('**/v1/plans', (route) => {
    plans.push(route.request().postDataJSON());
    return fulfillJson(route, plan(plans.at(-1)!));
  });
  await page.goto('/recovery');
  const row = (name: string) => page.locator('.model-item', { hasText: name });
  await row('Supertonic 3').getByRole('checkbox').check();
  const bar = page.locator('#selection-count');
  await expect(bar).toContainText('Add Supertonic 3');

  installed.push('kokoro_82m_q8_0');
  await lookAgain(page);
  await expect(row('Kokoro 82M')).toContainText('Installed');
  await expect(bar).toContainText('Add Supertonic 3');
  await expect(bar).not.toContainText('Remove');

  await page.getByText('Programs that run the models').click();
  const card = page.locator('[data-component-id="audio_cpp"]');
  await card.locator('> summary').click();
  await card.getByRole('button', { name: 'Repair installation' }).click();
  const dialog = page.getByRole('dialog', { name: /Repair audio\.cpp/i });
  await expect(dialog).toBeVisible();
  expect(plans.at(-1)?.desired.audio_cpp).toMatchObject({
    options: { models: ['pocket_tts_english_q8_0', 'kokoro_82m_q8_0'] }
  });
  await dialog.getByRole('button', { name: 'Go back' }).click();
  await card.getByRole('button', { name: 'Review model changes' }).click();
  await expect(dialog.or(page.getByRole('dialog'))).toBeVisible();
  expect(plans.at(-1)?.desired.audio_cpp).toMatchObject({
    options: {
      models: [
        'pocket_tts_english_q8_0',
        'kokoro_82m_q8_0',
        'supertonic_3_q8_0'
      ]
    }
  });
  await page.keyboard.press('Escape');

  // What was asked for is there: nothing is pending any more.
  installed.push('supertonic_3_q8_0');
  await lookAgain(page);
  await expect(page.locator('#selection-bar')).toBeHidden();
});

test('another version of a chosen model, installed elsewhere, takes its place', async ({
  page
}) => {
  await installManagerFixture(page);
  const audio = component('audio_cpp', 'audio.cpp', 'tts.audio_cpp');
  audio.definition.models = [
    audioModel('kokoro_82m_q8_0', 'Kokoro 82M', {
      capabilities: ['prebuilt_voices']
    }),
    audioModel('supertonic_3_q8_0', 'Supertonic 3 Q8', {
      capabilities: ['prebuilt_voices']
    }),
    audioModel('supertonic_3_bf16', 'Supertonic 3 BF16', {
      capabilities: ['prebuilt_voices']
    })
  ];
  const installed = ['kokoro_82m_q8_0'];
  await page.route('**/v1/components', (route) => {
    audio.inspection.installed_model_ids = [...installed];
    audio.desired.options = { models: [...installed] };
    return fulfillJson(route, {
      items: [component('pandrator', 'Pandrator', null), audio]
    });
  });
  await page.goto('/recovery');
  const row = page.locator('.model-item', { hasText: 'Supertonic 3' });
  await expect(row).toHaveCount(1);
  await row.getByRole('checkbox').check();
  await expect(page.locator('#selection-count')).toContainText('Add');

  installed.push('supertonic_3_bf16');
  await lookAgain(page);
  await expect(row).toContainText('Installed');
  await expect(page.locator('#selection-bar')).toBeHidden();
});

test('two changes at once both survive a renewed session', async ({ page }) => {
  await installManagerFixture(page);
  let token = 'first';
  await page.route('**/v1/session', (route) =>
    fulfillJson(route, {
      csrf_token: token,
      session: { remembered: true, expires_at: 0, absolute_expires_at: 0 },
      active_session_count: 1,
      policy: { remembered_idle_ttl_seconds: 86400 }
    })
  );
  let late = () => {};
  const answeredLate = new Promise<void>((resolve) => (late = resolve));
  await page.route('**/v1/changes/*', async (route) => {
    if (route.request().headers()['x-csrf-token'] === token)
      return fulfillJson(route, { done: true });
    if (route.request().url().endsWith('/two')) await answeredLate;
    return route.fulfill({
      status: 401,
      contentType: 'application/json',
      body: JSON.stringify({ error: { code: 'authentication_required' } })
    });
  });
  await page.goto('/recovery');
  await expect(page.locator('[data-component-id="kokoro"]')).toBeAttached();
  token = 'second';
  const change = (name: string) =>
    page.evaluate(async (path) => {
      const module = 'request.js';
      const { requestJson } = await import(`/recovery/${module}`);
      return requestJson(path, { method: 'POST' });
    }, `/v1/changes/${name}`);
  const second = change('two');
  expect(await change('one')).toEqual({ done: true });
  late();
  expect(await second).toEqual({ done: true });
});

test('a tab whose session another tab has taken over still works', async ({
  page
}) => {
  await installManagerFixture(page);
  let token = 'first';
  await page.route('**/v1/session', (route) =>
    fulfillJson(route, {
      csrf_token: token,
      session: { remembered: true, expires_at: 0, absolute_expires_at: 0 },
      active_session_count: 1,
      policy: { remembered_idle_ttl_seconds: 86400 }
    })
  );
  const keys: string[] = [];
  await page.route('**/v1/runtime/stop', (route) => {
    const headers = route.request().headers();
    keys.push(headers['idempotency-key']);
    if (headers['x-csrf-token'] === token)
      return fulfillJson(route, { items: [] });
    return route.fulfill({
      status: 401,
      contentType: 'application/json',
      body: JSON.stringify({ error: { code: 'authentication_required' } })
    });
  });
  await page.goto('/recovery');
  await page.getByText('Programs that run the models').click();
  token = 'second';
  await page.getByRole('button', { name: 'Stop Kokoro' }).first().click();
  await expect(page.locator('#message')).toHaveText('Kokoro stopped.');
  expect(keys).toHaveLength(2);
  expect(keys[0]).toBe(keys[1]);
});

for (const width of [390, 1280]) {
  test(`a wrong password is reported where it was typed at ${width}px`, async ({
    page
  }) => {
    await page.setViewportSize({ width, height: 800 });
    await installManagerFixture(page);
    await page.route('**/v1/network', (route) => fulfillJson(route, network()));
    await page.goto('/recovery');
    await page.getByRole('tab', { name: 'Maintenance' }).click();
    await page.getByText('Use Pandrator from another device').first().click();
    await page
      .getByLabel('Access', { exact: false })
      .and(page.locator('#network-mode'))
      .selectOption('private_network');
    const address = page.getByLabel('Address you will open');
    await expect(address).toHaveValue('http://192.168.1.5:8097');
    await address.fill('');
    await lookAgain(page);
    await expect(address).toHaveValue('');
    await address.fill('http://desk.local:8097');
    await page.locator('#network-owner-password').fill('one-long-password');
    await page.locator('#network-owner-confirm').fill('another-password');
    await page.getByRole('button', { name: 'Save access settings' }).click();
    const problem = page.locator('#network-error');
    await expect(problem).toHaveText(
      'The owner password confirmation does not match.'
    );
    await expect(problem).toBeInViewport();
    await expect(page.locator('#message')).toBeHidden();
  });
}

test('over an unencrypted address access for others cannot be chosen, and the page says why', async ({
  page
}) => {
  await installManagerFixture(page);
  await page.route('**/v1/network', (route) => fulfillJson(route, network()));
  await page.goto('http://192.168.1.5:8098/recovery');
  await page.getByRole('tab', { name: 'Maintenance' }).click();
  await page.getByText('Use Pandrator from another device').first().click();
  const mode = page.locator('#network-mode');
  await expect(
    mode.locator('option[value="private_network"]')
  ).toHaveJSProperty('disabled', true);
  await expect(mode.locator('option[value="https_proxy"]')).toHaveJSProperty(
    'disabled',
    true
  );
  await expect(page.locator('#network-mode-help')).toContainText(
    'this connection is not encrypted'
  );
});

test('the library is read through on request, with its progress and result', async ({
  page
}) => {
  await installManagerFixture(page);
  let check: Record<string, unknown> = {
    running: false,
    finished_at: null,
    estimated_percent: null,
    result: null
  };
  let slow: Promise<void> | null = null;
  let held = () => {};
  await page.route('**/v1/doctor/library', async (route) => {
    if (route.request().method() === 'POST')
      check = { ...check, running: true, estimated_percent: 40 };
    const answer = { ...check };
    if (route.request().method() === 'GET' && slow) {
      held();
      await slow;
    }
    return fulfillJson(route, answer);
  });
  await page.goto('/recovery');
  await page.getByRole('tab', { name: 'Maintenance' }).click();
  const status = page.locator('#library-check-status');
  await expect(status).toContainText('Not read through yet');
  await page.getByRole('button', { name: 'Check the library' }).click();
  await expect(status).toHaveText('Reading the whole library…');
  const progress = page.getByRole('progressbar', {
    name: 'Progress of the library check'
  });
  await expect(progress).toHaveAttribute('value', '0.4');
  check = {
    running: false,
    finished_at: '2026-12-28T20:00:00Z',
    estimated_percent: null,
    result: {
      status: 'error',
      quick_check: ['Tree 7 page 12: btreeInitPage() returns error code 11']
    }
  };
  await expect(status).toContainText(/Damage found on .*Tree 7 page 12/, {
    timeout: 5_000
  });
  await expect(progress).toBeHidden();
  await expect(
    page.getByRole('button', { name: 'Check the library' })
  ).toBeEnabled();

  // The Manager was started again, and its first answer takes its time.
  check = {
    running: false,
    finished_at: null,
    estimated_percent: null,
    result: null,
    last_check: check
  };
  await page.reload();
  await page.getByRole('tab', { name: 'Maintenance' }).click();
  await expect(status).toContainText(/Damage found on .*Tree 7 page 12/);
  let answer = () => {};
  slow = new Promise((resolve) => (answer = resolve));
  const askedFirst = new Promise<void>((resolve) => (held = resolve));
  await page.reload();
  await askedFirst;
  await page.getByRole('tab', { name: 'Maintenance' }).click();
  await page.getByRole('button', { name: 'Check the library' }).click();
  await expect(status).toHaveText('Reading the whole library…');
  slow = null;
  const late = page.waitForResponse(
    (response) =>
      response.url().endsWith('/v1/doctor/library') &&
      response.request().method() === 'GET'
  );
  answer();
  await (await late).finished();
  // The page has read it once a task queued after it has run.
  await page.evaluate(() => new Promise((resolve) => setTimeout(resolve, 50)));
  await expect(status).toHaveText('Reading the whole library…');
  await expect(progress).toBeVisible();
});

test('an import says which files were here already and where the older ones are', async ({
  page
}) => {
  await installManagerFixture(page);
  const report = {
    valid: true,
    source_digest: 'digest',
    positively_identified: [],
    legacy_data: { file_count: 3, size_bytes: 2_000_000 }
  };
  await page.route('**/v1/legacy', (route) =>
    fulfillJson(route, { available: true, report })
  );
  const kept = '/home/me/Pandrator/data/legacy-conflicts/pandrator.sqlite3';
  await page.route('**/v1/legacy/import', (route) =>
    fulfillJson(route, {
      status: 'imported',
      report,
      restart_manager_required: false,
      conflicts: [
        {
          source: '/old/pandrator.sqlite3',
          existing: '/home/me/Pandrator/data/pandrator.sqlite3',
          preserved_as: kept
        },
        {
          source: '/old/voices/a.wav',
          existing: '/home/me/Pandrator/data/voices/a.wav',
          preserved_as: '/home/me/Pandrator/data/legacy-conflicts/a.wav'
        }
      ]
    })
  );
  page.on('dialog', (dialog) => void dialog.accept());
  await page.goto('/recovery');
  await page.getByRole('tab', { name: 'Maintenance' }).click();
  await page
    .getByRole('button', { name: 'Look for an older installation' })
    .click();
  await page.getByRole('button', { name: 'Import it' }).click();
  const status = page.locator('#legacy-status');
  await expect(status).toContainText(`The older one was kept as ${kept}`);
  await expect(status).toContainText('put aside: 1 file');
});

test('a check runs once, says so, and shows its result in its place', async ({
  page
}) => {
  await installManagerFixture(page);
  let checks = 0;
  let answer = () => {};
  const answered = new Promise<void>((resolve) => (answer = resolve));
  await page.route('**/v1/doctor', async (route) => {
    checks += 1;
    await answered;
    await fulfillJson(route, { healthy: true, summary: {}, checks: [] });
  });
  await page.goto('/recovery');
  await page.getByRole('tab', { name: 'Maintenance' }).click();
  const button = page.locator('#run-doctor');
  await button.click();
  await expect(button).toHaveText('Checking…');
  await expect(page.locator('#doctor-summary')).toContainText('Checking what');
  await button.click({ force: true });
  await button.press('Enter');
  answer();
  await expect(page.locator('#doctor-summary')).toContainText(
    'Nothing is broken.'
  );
  await expect(button).toHaveText('Check the installation');
  expect(checks).toBe(1);
});

test('a stopped service found by the check has a button that starts it', async ({
  page
}) => {
  await installManagerFixture(page);
  const asked: unknown[] = [];
  await page.route('**/v1/doctor', (route) =>
    fulfillJson(route, {
      healthy: asked.length > 0,
      summary: { error: asked.length ? 0 : 1, warning: 1 },
      checks: [
        {
          id: 'service.pandrator.worker',
          status: asked.length ? 'pass' : 'error',
          message: 'Managed service pandrator.worker stopped. Start it again.',
          repairable: true,
          repair_target: 'service:pandrator.worker'
        },
        {
          id: 'ownership.manifest',
          status: 'warning',
          message: 'Some records refer to missing paths. Nothing needs doing.',
          repairable: false,
          repair_target: null
        }
      ]
    })
  );
  await page.route('**/v1/runtime/start', (route) => {
    asked.push(route.request().postDataJSON());
    return fulfillJson(route, { items: [] });
  });
  await page.goto('/recovery');
  await page.getByRole('tab', { name: 'Maintenance' }).click();
  await page.locator('#run-doctor').click();
  await expect(page.locator('#doctor-summary')).toContainText(
    '1 problem found.'
  );
  const found = page.locator('#doctor-summary');
  await expect(found.getByRole('button')).toHaveCount(1);
  await found.getByRole('button', { name: 'Start' }).click();
  await expect.poll(() => asked.length).toBe(1);
  expect(JSON.stringify(asked[0])).toContain('pandrator.worker');
  // What was mended is not on the list any more.
  await expect(found).toContainText('Nothing is broken.');
  await expect(found.getByRole('button')).toHaveCount(0);
});

test('a service that stopped says why, and shows its log', async ({ page }) => {
  await installManagerFixture(page);
  const failure = 'Pandrator’s worker stopped (SIGKILL): the memory was full.';
  await page.route('**/v1/services', (route) =>
    fulfillJson(route, {
      items: [
        {
          id: 'pandrator.worker',
          component_id: 'pandrator',
          desired_running: true,
          endpoint: null,
          process: null,
          health: { state: 'failed', service_id: 'pandrator.worker' },
          failure
        }
      ]
    })
  );
  await page.route('**/v1/application', (route) =>
    fulfillJson(route, {
      installed: true,
      component_state: 'present',
      running: true,
      healthy: false
    })
  );
  await page.route('**/v1/logs?*', (route) =>
    fulfillJson(route, { service_id: 'pandrator.worker', tail: 'Killed\n' })
  );
  await page.goto('/recovery');
  await expect(page.locator('#application-problem')).toHaveText(failure);
  await page.getByRole('tab', { name: 'Activity' }).click();
  await page.getByText('Advanced service details').click();
  const service = page.locator('.service-item');
  await expect(service).toContainText(failure);
  await service.getByText('Log', { exact: true }).click();
  await expect(service.locator('pre')).toHaveText('Killed');
});

test('while something is being installed it is not called installed, and Pandrator can be opened', async ({
  page
}) => {
  await installManagerFixture(page);
  const operation = {
    id: 'op-running',
    kind: 'update',
    state: 'running',
    progress: 0.4,
    created_at: '2026-12-28T12:00:00Z',
    recovery: { detail: 'Downloading Kokoro: 10 of 80 MB' }
  };
  let working = 'kokoro';
  // Only Pandrator stops for its update; until then it is as it was.
  let running = true;
  await page.route('**/v1/application', (route) =>
    fulfillJson(route, {
      installed: true,
      component_state: 'present',
      running,
      healthy: running
    })
  );
  await page.route('**/v1/operations', (route) =>
    fulfillJson(route, { items: [{ ...operation, id: `op-${working}` }] })
  );
  await page.route('**/v1/operations/*/tasks', (route) =>
    fulfillJson(route, { items: [{ task: { component_id: working } }] })
  );
  await page.goto('/recovery');
  await page.getByText('Programs that run the models').click();
  const card = page.locator('[data-component-id="kokoro"]');
  await expect(card).toContainText('Being changed');
  await expect(
    page.getByRole('button', { name: 'Open Pandrator' })
  ).toBeEnabled();
  const spoken = page.locator('#operation-announcement');
  await expect(spoken).toHaveText('Applying the changes. Downloading Kokoro');
  const rewritten = await watchLiveRegions(page);
  operation.recovery.detail = 'Downloading Kokoro: 60 of 80 MB';
  await expect(page.locator('#operation-detail')).toContainText('60 of 80');
  expect(await rewritten()).toEqual({});

  working = 'pandrator';
  const state = page.locator('#application-state');
  const primary = page.locator('#application-primary');
  await expect(state).toHaveText('Updating');
  await expect(primary).toHaveText('Open Pandrator');
  await expect(primary).toBeEnabled();
  running = false;
  await expect(primary).toBeDisabled();
  await expect(state).toHaveText('Updating');

  // What is not in use yet does not keep anybody from the other services.
  await page.getByRole('tab', { name: 'Activity' }).click();
  await page.getByText('Advanced service details').click();
  await page.getByRole('button', { name: 'Stop Kokoro' }).last().click();
  await expect(page.locator('#message')).toHaveText('Kokoro stopped.');
});

test('access for other devices waits on the page, and is not lost in silence', async ({
  page
}) => {
  await installManagerFixture(page);
  await page.route('**/v1/network', (route) => fulfillJson(route, network()));
  const pandrator = component('pandrator', 'Pandrator', null);
  pandrator.inspection.state = 'absent';
  pandrator.desired.present = false;
  await page.route('**/v1/components', (route) =>
    fulfillJson(route, { items: [pandrator] })
  );
  await page.route('**/v1/application', (route) =>
    fulfillJson(route, {
      installed: pandrator.inspection.state === 'present',
      component_state: pandrator.inspection.state,
      running: false,
      healthy: false
    })
  );
  await page.route('**/v1/autostart', (route) => {
    const { enabled } = route.request().postDataJSON() ?? { enabled: false };
    return fulfillJson(route, { enabled, supported: true });
  });
  await page.route('**/v1/plans', (route) =>
    fulfillJson(route, plan(route.request().postDataJSON()))
  );
  const operation = {
    id: 'op-first',
    kind: 'install',
    state: 'running',
    progress: 0.4,
    created_at: '2026-12-28T12:00:00Z',
    recovery: {}
  };
  let started = false;
  await page.route('**/v1/operations', (route) => {
    if (route.request().method() === 'POST') started = true;
    return fulfillJson(
      route,
      route.request().method() === 'POST'
        ? operation
        : { items: started ? [operation] : [] }
    );
  });
  await page.route('**/v1/network/application', (route) =>
    route.fulfill({
      status: 409,
      contentType: 'application/json',
      body: JSON.stringify({ error: { message: 'The port is in use.' } })
    })
  );
  await page.route('**/v1/application/launch', (route) =>
    fulfillJson(route, { launch_url: '/left' })
  );
  await page.goto('/recovery');
  await page.getByRole('button', { name: /Choose for myself/ }).click();
  await page.getByRole('button', { name: 'Review installation' }).click();
  const dialog = page.getByRole('dialog', { name: /Install/ });
  const login = page.waitForRequest(
    (request) =>
      request.url().endsWith('/v1/autostart') && request.method() === 'PUT'
  );
  await dialog.getByLabel(/Start Pandrator when I log in/).check();
  await dialog.locator('#plan-remote-access > summary').click();
  await dialog.getByLabel(/Trusted home or office network/).check();
  await page.locator('#plan-owner-password').fill('one-long-password');
  await page.locator('#plan-owner-confirm').fill('one-long-password');
  await dialog.getByRole('button', { name: 'Install' }).click();
  expect((await login).postDataJSON()).toEqual({ enabled: true });
  await expect(page.locator('#operation-note')).toContainText(
    'Keep this page open.'
  );

  operation.state = 'succeeded';
  pandrator.inspection.state = 'present';
  await expect(page.locator('#message')).toHaveText(
    'Pandrator is installed and running. It is open to this device only: The port is in use. You can change it under Maintenance.'
  );
  await expect(page).toHaveURL(/\/recovery$/);
});

test('starting at login is switched under Maintenance', async ({ page }) => {
  await installManagerFixture(page);
  let enabled = false;
  let refuse = false;
  let halfDone = true;
  await page.route('**/v1/autostart', (route) => {
    if (refuse)
      return route.fulfill({
        status: 500,
        contentType: 'application/json',
        body: JSON.stringify({ error: { message: 'The folder is read-only.' } })
      });
    if (route.request().method() === 'PUT') {
      enabled = route.request().postDataJSON().enabled;
      if (halfDone)
        return route.fulfill({
          status: 409,
          contentType: 'application/json',
          body: JSON.stringify({ error: { message: 'One file is left.' } })
        });
    }
    return fulfillJson(route, { enabled, supported: true });
  });
  await page.goto('/recovery');
  await page.getByRole('tab', { name: 'Maintenance' }).click();
  const choice = page.getByRole('switch', { name: /Start Pandrator when I/ });
  await expect(choice).not.toBeChecked();
  // Windows can refuse the second half of a change.
  await choice.click();
  await expect(page.locator('#start-at-login-error')).toHaveText(
    'One file is left.'
  );
  await expect(choice).toBeChecked();
  halfDone = false;
  await choice.uncheck();
  await expect.poll(() => enabled).toBe(false);
  await choice.check();
  await expect.poll(() => enabled).toBe(true);
  refuse = true;
  await choice.click();
  await expect(page.locator('#start-at-login-error')).toHaveText(
    'The folder is read-only.'
  );
  await expect(choice).toBeChecked();
});

test('an installation ends with a sentence to listen to, or says why not', async ({
  page
}) => {
  await installManagerFixture(page);
  const check: Record<string, unknown> = {
    status: 'spoken',
    model: 'kokoro_82m_q8_0',
    voice: 'Heart',
    text: 'This is how your books will sound.',
    seconds: 4.2,
    audio_url: '/v1/operations/op-1/speech-check.wav',
    device: 'cpu',
    device_changed_from: 'vulkan'
  };
  const operation = {
    id: 'op-1',
    kind: 'install',
    state: 'succeeded',
    progress: 1,
    created_at: '2026-12-28T12:00:00Z',
    recovery: { speech_check: check }
  };
  await page.route('**/v1/operations', (route) =>
    fulfillJson(route, { items: [operation] })
  );
  await page.goto('/recovery');
  const panel = page.locator('#speech-check');
  await expect(panel).toContainText('This is how your books will sound.');
  await expect(panel).toContainText('cannot be used by audio.cpp');
  await expect(panel.locator('audio')).toHaveAttribute(
    'src',
    '/v1/operations/op-1/speech-check.wav'
  );

  Object.assign(check, {
    status: 'failed',
    device_changed_from: null,
    reason: 'The memory was full.'
  });
  await lookAgain(page);
  await expect(panel).toContainText('The memory was full.');
  await expect(panel.locator('audio')).toBeHidden();
  await panel.getByRole('button', { name: 'Close' }).click();
  await page.reload();
  await expect(page.locator('#manager-health-text')).toHaveText(
    'Manager ready'
  );
  await expect(panel).toBeHidden();
});

test('an idle page looks every 15 seconds, a hidden one not at all', async ({
  page
}) => {
  await installManagerFixture(page);
  let lists = 0;
  const tags: string[] = [];
  await page.route('**/v1/components', (route) => {
    const tag = route.request().headers()['if-none-match'];
    if (tag) {
      tags.push(tag);
      return route.fulfill({ status: 304, headers: { etag: tag } });
    }
    lists += 1;
    return route.fulfill({
      contentType: 'application/json',
      headers: { etag: 'W/"one"' },
      body: JSON.stringify({
        items: [
          component('pandrator', 'Pandrator', null),
          component('kokoro', 'Kokoro', 'tts.kokoro')
        ]
      })
    });
  });
  let looks = 0;
  page.on('request', (request) => {
    if (new URL(request.url()).pathname === '/v1/status') looks += 1;
  });
  await page.clock.install();
  await page.goto('/recovery');
  await page.getByText('Programs that run the models').click();
  await expect(page.locator('[data-component-id="kokoro"]')).toBeVisible();
  const hidden = (value: boolean) =>
    page.evaluate((hide) => {
      Object.defineProperty(document, 'hidden', {
        configurable: true,
        get: () => hide
      });
      document.dispatchEvent(new Event('visibilitychange'));
    }, value);
  await page.clock.runFor(1_000);
  const start = looks;

  await page.clock.runFor(12_000);
  expect(looks).toBe(start);
  await page.clock.runFor(4_000);
  await expect.poll(() => looks).toBe(start + 1);
  await expect.poll(() => tags).toEqual(['W/"one"']);
  expect(lists).toBe(1);
  // Nothing was new, and the page still shows what it had.
  await expect(page.locator('[data-component-id="kokoro"]')).toBeVisible();

  await hidden(true);
  const before = looks;
  await page.clock.runFor(120_000);
  expect(looks).toBe(before);
  await hidden(false);
  await expect.poll(() => looks).toBe(before + 1);
});

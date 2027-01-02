import { expect, test, type Page, type Request } from '@playwright/test';

declare global {
  interface Window {
    __pandratorEventSourceUrls?: string[];
    __pandratorEventSources?: Array<{
      emit: (type: string, payload: Record<string, unknown>) => void;
    }>;
    __emitPandratorEvent?: (
      type: string,
      payload: Record<string, unknown>
    ) => number;
  }
}

async function installControllableEventSource(page: Page) {
  await page.addInitScript(() => {
    class Phase2EventSource {
      onopen: ((event: Event) => void) | null = null;
      onerror: ((event: Event) => void) | null = null;
      private listeners = new Map<
        string,
        Array<(event: MessageEvent) => void>
      >();
      private cursor = 0;

      constructor(url: string) {
        window.__pandratorEventSourceUrls =
          window.__pandratorEventSourceUrls ?? [];
        window.__pandratorEventSourceUrls.push(String(url));
        window.__pandratorEventSources = window.__pandratorEventSources ?? [];
        window.__pandratorEventSources.push(this);
        queueMicrotask(() => this.onopen?.(new Event('open')));
      }

      addEventListener(
        type: string,
        listener: EventListenerOrEventListenerObject
      ) {
        const callback =
          typeof listener === 'function'
            ? listener
            : (event: Event) => listener.handleEvent(event);
        const listeners = this.listeners.get(type) ?? [];
        listeners.push(callback as (event: MessageEvent) => void);
        this.listeners.set(type, listeners);
      }

      close() {}

      emit(type: string, payload: Record<string, unknown>) {
        this.cursor += 1;
        const event = new MessageEvent(type, {
          data: JSON.stringify(payload),
          lastEventId: String(this.cursor)
        });
        for (const listener of this.listeners.get(type) ?? []) listener(event);
      }
    }

    Object.defineProperty(window, 'EventSource', {
      configurable: true,
      value: Phase2EventSource
    });
    window.__emitPandratorEvent = (type, payload) => {
      const sources = window.__pandratorEventSources ?? [];
      for (const source of sources) source.emit(type, payload);
      return sources.length;
    };
  });
}

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const closeTour = page.getByRole('button', { name: 'Close tour' });
  if (await closeTour.isVisible()) await closeTour.click();
}

function countRequests(requests: Request[], predicate: (url: URL) => boolean) {
  return requests.filter(
    (request) => request.method() === 'GET' && predicate(new URL(request.url()))
  ).length;
}

test('event cursor and batched invalidation avoid progress fan-out', async ({
  page,
  browserName
}) => {
  test.skip(
    browserName !== 'chromium',
    'One browser covers the event fan-out contract.'
  );
  await installControllableEventSource(page);
  await signIn(page);

  await expect
    .poll(() =>
      page.evaluate(() => window.__pandratorEventSourceUrls?.at(-1) ?? '')
    )
    .toContain('/api/v1/events?after=');
  const eventSourceUrl = await page.evaluate(
    () => window.__pandratorEventSourceUrls?.at(-1) ?? ''
  );
  expect(
    new URL(eventSourceUrl, 'http://127.0.0.1').searchParams.get('after')
  ).toMatch(/^\d+\.[0-9a-f]+\.\d+$/);

  const requests: Request[] = [];
  page.on('request', (request) => requests.push(request));
  requests.length = 0;
  const globalDeliveryCount = await page.evaluate(
    () =>
      window.__emitPandratorEvent?.('job.progress', {
        job_id: 'phase2-global-progress',
        job_kind: 'noop',
        status: 'running',
        progress: 0.5,
        changed_entities: ['jobs']
      }) ?? 0
  );
  expect(globalDeliveryCount).toBeGreaterThan(0);
  await page.waitForTimeout(400);
  expect(
    countRequests(requests, (url) =>
      ['/api/v1/sessions', '/api/v1/jobs', '/api/v1/capabilities'].includes(
        url.pathname
      )
    )
  ).toBe(0);

  const authStatus = await page.request.get('/api/v1/auth/status');
  const csrfToken = (await authStatus.json()).csrf_token;
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': csrfToken },
    data: {
      interface_mode: 'advanced',
      name: `Phase 2 event regression ${crypto.randomUUID()}`,
      workflow_kind: 'audiobook'
    }
  });
  expect(created.ok()).toBeTruthy();
  const session = await created.json();
  const plan = await page.request.post(
    `/api/v1/sessions/${session.id}/generation-plan`,
    {
      headers: { 'X-CSRF-Token': csrfToken },
      data: { segments: [{ text: 'A controlled event fixture.' }] }
    }
  );
  expect(plan.ok()).toBeTruthy();
  const selectedPlan = await (
    await page.request.get(`/api/v1/sessions/${session.id}/generation-segments`)
  ).json();
  const liveRun = {
    id: 'phase2-live-run',
    session_id: session.id,
    plan_revision_id: selectedPlan.plan_revision_id,
    sequence_number: 1,
    operation: 'generate',
    label: 'Controlled live run',
    job_id: 'phase2-live-generation',
    status: 'running',
    progress: 0.1
  };
  await page.route(
    `**/api/v1/sessions/${session.id}/generation-runs*`,
    (route) => route.fulfill({ json: { items: [liveRun] } })
  );
  await page.goto(`/sessions/${session.id}/generation`);
  await expect(page.getByRole('heading', { name: session.name })).toBeVisible();
  await page.waitForTimeout(800);
  requests.length = 0;

  await page.evaluate((sessionId) => {
    for (let index = 0; index < 5; index += 1) {
      window.__emitPandratorEvent?.('job.succeeded', {
        job_id: `phase2-burst-${index}`,
        job_kind: 'workflow.continue',
        session_id: sessionId,
        status: 'succeeded',
        progress: 1,
        generation_run_id: `phase2-run-${index}`,
        changed_entities: ['jobs', 'sessions', 'workflow', 'generation']
      });
    }
  }, session.id);
  await page.waitForTimeout(1200);

  const exactPath = (path: string) =>
    countRequests(requests, (url) => url.pathname === path);
  expect(exactPath('/api/v1/jobs')).toBeLessThanOrEqual(1);
  // The activity list refreshes, without each job's inputs and results.
  expect(
    countRequests(
      requests,
      (url) =>
        url.pathname === '/api/v1/jobs' &&
        url.searchParams.get('view') === 'compact'
    )
  ).toBeGreaterThanOrEqual(1);
  expect(
    countRequests(
      requests,
      (url) =>
        url.pathname === '/api/v1/jobs' &&
        url.searchParams.get('view') !== 'compact'
    )
  ).toBe(0);
  expect(exactPath('/api/v1/sessions')).toBeLessThanOrEqual(1);
  expect(
    exactPath(`/api/v1/sessions/${session.id}/workflow`)
  ).toBeLessThanOrEqual(1);
  expect(
    exactPath(`/api/v1/sessions/${session.id}/outcome-plan`)
  ).toBeLessThanOrEqual(1);
  expect(
    exactPath(`/api/v1/sessions/${session.id}/generation-runs`)
  ).toBeLessThanOrEqual(1);
  expect(
    exactPath(`/api/v1/sessions/${session.id}/output-assemblies/latest`)
  ).toBeLessThanOrEqual(1);
  expect(
    exactPath(`/api/v1/sessions/${session.id}/generation-segments`)
  ).toBeLessThanOrEqual(1);
  expect(exactPath('/api/v1/capabilities')).toBe(0);

  requests.length = 0;
  await page.evaluate((sessionId) => {
    for (let index = 0; index < 5; index += 1) {
      window.__emitPandratorEvent?.('job.progress', {
        job_id: 'phase2-live-generation',
        job_kind: 'workflow.continue',
        session_id: sessionId,
        status: 'running',
        progress: (index + 1) / 10,
        generation_run_id: 'phase2-live-run',
        changed_entities: ['jobs', 'generation']
      });
    }
  }, session.id);
  await page.waitForTimeout(1100);

  await expect(
    page.getByRole('progressbar', { name: 'Generation progress', exact: true })
  ).toHaveAttribute('aria-valuenow', '50');
  // Live progress patches the known run directly without reloading its rows.
  expect(exactPath(`/api/v1/sessions/${session.id}/generation-runs`)).toBe(0);
  expect(
    exactPath(`/api/v1/sessions/${session.id}/output-assemblies/latest`)
  ).toBe(0);
  expect(exactPath(`/api/v1/sessions/${session.id}/generation-segments`)).toBe(
    0
  );
});

test('progress alone reads neither the speech plan, the sources nor the languages again', async ({
  page
}) => {
  await installControllableEventSource(page);
  await signIn(page);
  const csrf = (await (await page.request.get('/api/v1/auth/status')).json())
    .csrf_token;
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': csrf },
    data: {
      name: `Quiet progress ${crypto.randomUUID()}`,
      workflow_kind: 'voiceover'
    }
  });
  expect(created.ok()).toBeTruthy();
  const { id, name } = await created.json();
  const requests: Request[] = [];
  page.on('request', (request) => requests.push(request));
  const read = () =>
    countRequests(requests, (url) =>
      [
        `/api/v1/sessions/${id}/generation-plan/status`,
        `/api/v1/sessions/${id}/sources/status`,
        `/api/v1/sessions/${id}/translation-project`
      ].includes(url.pathname)
    );
  const emit = (type: string) =>
    page.evaluate(
      ([type, session_id]) =>
        window.__emitPandratorEvent?.(type, {
          job_id: 'quiet-progress',
          job_kind: 'generation.run',
          session_id,
          status: type === 'job.progress' ? 'running' : 'succeeded',
          progress: 0.5,
          changed_entities:
            type === 'job.progress'
              ? ['jobs', 'generation']
              : ['jobs', 'workflow', 'generation']
        }),
      [type, id]
    );

  for (const tab of ['', '/languages']) {
    await page.goto(`/sessions/${id}${tab}`);
    await expect(page.getByRole('heading', { name })).toBeVisible();
    await expect.poll(read).toBeGreaterThan(0);
    await page.waitForLoadState('networkidle');
    requests.length = 0;
    for (let index = 0; index < 3; index += 1) {
      await emit('job.progress');
      await page.waitForTimeout(250);
    }
    expect(read()).toBe(0);
    await emit('job.succeeded');
    await expect.poll(read).toBeGreaterThan(0);
  }
});

test('the Languages page never reads twice at once', async ({ page }) => {
  await installControllableEventSource(page);
  await signIn(page);
  const csrf = (await (await page.request.get('/api/v1/auth/status')).json())
    .csrf_token;
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': csrf },
    data: { name: `One at a time ${crypto.randomUUID()}` }
  });
  expect(created.ok()).toBeTruthy();
  const { id, name } = await created.json();
  let slow = false;
  let reads = 0;
  let atOnce = 0;
  let most = 0;
  await page.route(
    `**/api/v1/sessions/${id}/translation-project`,
    async (route) => {
      if (!slow) return route.fallback();
      reads += 1;
      atOnce += 1;
      most = Math.max(most, atOnce);
      await new Promise((resolve) => setTimeout(resolve, 1_500));
      atOnce -= 1;
      await route.fallback();
    }
  );
  await page.goto(`/sessions/${id}/languages`);
  await expect(page.getByRole('heading', { name })).toBeVisible();
  await page.waitForLoadState('networkidle');
  slow = true;
  for (let index = 0; index < 3; index += 1) {
    await page.evaluate(
      (session_id) =>
        window.__emitPandratorEvent?.('job.succeeded', {
          job_id: 'one-of-many',
          session_id,
          status: 'succeeded',
          changed_entities: ['workflow']
        }),
      id
    );
    await page.waitForTimeout(300);
  }
  // One is under way and one follows it, for all that arrived meanwhile.
  await expect.poll(() => reads).toBe(2);
  await expect.poll(() => atOnce).toBe(0);
  await page.waitForTimeout(500);
  expect(reads).toBe(2);
  expect(most).toBe(1);
});

test('directions can be read while a recording runs, and a draft outlives a change made elsewhere', async ({
  page
}) => {
  await installControllableEventSource(page);
  await signIn(page);
  const csrf = (await (await page.request.get('/api/v1/auth/status')).json())
    .csrf_token;
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': csrf },
    data: {
      interface_mode: 'advanced',
      name: `Reading on ${crypto.randomUUID()}`,
      workflow_kind: 'audiobook'
    }
  });
  const { id } = await created.json();
  const stored = await page.request.post(
    `/api/v1/sessions/${id}/generation-plan`,
    {
      headers: { 'X-CSRF-Token': csrf },
      data: { segments: [{ text: 'First words.' }, { text: 'Second words.' }] }
    }
  );
  expect(stored.ok()).toBeTruthy();
  let reads = 0;
  let version = 1;
  let running = true;
  let texts = ['First words.', 'Second words.'];
  const plan = { id: 'directions', status: 'draft', settings: {}, total: 2 };
  await page.route(
    `**/api/v1/sessions/${id}/performance-plans**`,
    async (route) => {
      const detail = new URL(route.request().url()).pathname.endsWith(
        '/directions'
      );
      if (detail) reads += 1;
      await route.fulfill({
        json: detail
          ? {
              ...plan,
              version,
              items: texts.map((text, ordinal) => ({
                id: `block-${ordinal}`,
                ordinal,
                text,
                spoken_text: text,
                annotation: null
              }))
            }
          : {
              items: [{ ...plan, version }],
              capabilities: { model: 'stand-in', status: 'documented' }
            }
      });
    }
  );
  await page.route('**/api/v1/jobs?*', (route) =>
    route.fulfill({
      json: {
        items: [
          {
            id: 'recording',
            kind: 'generation.run',
            session_id: id,
            status: 'running',
            progress: 0.2
          }
        ].slice(running ? 0 : 1)
      }
    })
  );
  const emit = (type: string) =>
    page.evaluate(
      ([type, session_id]) =>
        window.__emitPandratorEvent?.(type, {
          job_id: 'recording',
          job_kind: 'generation.run',
          session_id,
          status: 'running',
          progress: 0.5,
          changed_entities: ['jobs', 'generation']
        }),
      [type, id]
    );
  await page.goto(`/sessions/${id}/speech`);
  const panel = page.getByRole('region', { name: 'Annotation workspace' });
  const blocks = panel.getByRole('navigation', { name: 'Speech blocks' });
  await expect(blocks.getByRole('button')).toHaveCount(2);
  await emit('job.progress');
  await expect(
    panel.getByRole('button', { name: 'Create manual draft' })
  ).toBeDisabled();
  await blocks.getByRole('button').nth(1).click();
  await expect(blocks.getByRole('button').nth(1)).toHaveAttribute(
    'aria-current',
    'true'
  );
  await page.waitForLoadState('networkidle');
  reads = 0;
  await emit('job.progress');
  await page.waitForTimeout(400);
  expect(reads).toBe(0);
  version = 2;
  running = false;
  await emit('job.succeeded');
  await expect.poll(() => reads).toBeGreaterThan(0);
  await expect(blocks.getByRole('button').nth(1)).toHaveAttribute(
    'aria-current',
    'true'
  );

  // What somebody is writing stays, whatever changes around it.
  const direction = panel.getByLabel('Block delivery direction');
  await direction.fill('Slowly.');
  version = 3;
  await emit('job.succeeded');
  await expect(panel.getByText('Your editor draft is preserved')).toBeVisible();
  await expect(direction).toHaveValue('Slowly.');
  version = 4;
  texts = ['Only words.'];
  await emit('job.succeeded');
  await expect(panel.getByText('no longer in this list')).toBeVisible();
  await expect(direction).toHaveValue('Slowly.');
  await panel.getByRole('button', { name: 'Discard block changes' }).click();
  await expect(blocks.getByRole('button')).toHaveCount(1);
  await expect(blocks.getByRole('button')).toContainText('Only words.');
});

test('opening a project asks once for the settings its tabs depend on', async ({
  page
}) => {
  await signIn(page);
  const csrf = (await (await page.request.get('/api/v1/auth/status')).json())
    .csrf_token;
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': csrf },
    data: {
      name: `One question ${crypto.randomUUID()}`,
      workflow_kind: 'audiobook'
    }
  });
  const { id, name } = await created.json();
  const requests: Request[] = [];
  page.on('request', (request) => requests.push(request));
  await page.goto(`/sessions/${id}/activity`);
  await expect(page.getByRole('heading', { name })).toBeVisible();
  await page.waitForLoadState('networkidle');
  expect(
    countRequests(
      requests,
      (url) => url.pathname === `/api/v1/sessions/${id}/settings/output`
    )
  ).toBe(1);
});

test('four live event-stream tabs leave request capacity available', async ({
  page,
  context,
  browserName
}) => {
  test.skip(
    browserName !== 'chromium',
    'One browser covers the multi-tab server-capacity contract.'
  );
  await signIn(page);
  const tabs = [page];
  for (let index = 0; index < 3; index += 1) {
    const tab = await context.newPage();
    tabs.push(tab);
    await tab.goto('/');
    await expect(tab.getByRole('button', { name: 'Sign out' })).toBeVisible();
  }

  const responses = await Promise.all(
    Array.from({ length: 8 }, () => page.request.get('/api/v1/auth/status'))
  );
  expect(responses.every((response) => response.ok())).toBeTruthy();
  await Promise.all(tabs.slice(1).map((tab) => tab.close()));
});

test('a job that ends before the page hears of changes is shown as finished', async ({
  page
}) => {
  await installControllableEventSource(page);
  await signIn(page);
  let status = 'running';
  const record = () => ({
    id: 'early-job',
    kind: 'voice.publish',
    status,
    progress: 0.5,
    created_at: '2027-01-01T12:00:00Z',
    session_id: null
  });
  await page.route('**/api/v1/jobs?*', (route) =>
    route.fulfill({ json: { items: [record()] } })
  );
  let answer = () => {};
  const asked = new Promise<void>((resolve) => (answer = resolve));
  await page.route('**/api/v1/events/snapshot*', async (route) => {
    await asked;
    await route.continue();
  });
  await page.goto('/activity');
  const job = page.getByRole('button', { name: /^Voice upload/ });
  await expect(job).toHaveAccessibleDescription(/^Running/);
  status = 'succeeded';
  answer();
  await expect(job).toHaveAccessibleDescription(/^Finished/);
});

for (const when of [
  'expanded',
  'collapsed',
  'loading',
  'collapsed while loading',
  'reopened over an earlier receipt',
  'reopened while a stale receipt loads'
] as const) {
  test(`a voice job's provider receipt appears once the job finishes (${when})`, async ({
    page
  }) => {
    await installControllableEventSource(page);
    const job = {
      id: 'receipt-job',
      kind: 'voice.publish',
      status: 'running',
      progress: 0.5,
      created_at: new Date().toISOString(),
      session_id: null
    };
    // A receipt the provider gave before the job finished; it must not
    // outlive the status change.
    const earlierReceipt =
      when === 'reopened over an earlier receipt' ||
      when === 'reopened while a stale receipt loads';
    let finished = false;
    // Details requests routed so far, how many of the next ones to hold,
    // and the held ones, released in order.
    let detailsRequests = 0;
    let holdCount =
      when === 'loading' || when === 'collapsed while loading'
        ? 1
        : when === 'reopened while a stale receipt loads'
          ? 2
          : 0;
    const held: Array<() => void> = [];
    const releaseDetails = () => held.shift()?.();
    const record = () => ({
      ...job,
      status: finished ? 'succeeded' : 'running'
    });
    const details = () => ({
      ...record(),
      ...(finished
        ? {
            external_effect: {
              operation: 'voice.publish',
              state: 'completed',
              service_id: 'provider_b',
              binding_state: 'ready'
            }
          }
        : earlierReceipt
          ? {
              external_effect: {
                operation: 'voice.publish',
                state: 'prepared',
                service_id: 'provider_a'
              }
            }
          : {})
    });
    await page.route('**/api/v1/events/snapshot*', async (route) => {
      const response = await route.fetch();
      const body = await response.json();
      body.jobs.items = [record(), ...body.jobs.items];
      await route.fulfill({ response, json: body });
    });
    await page.route('**/api/v1/jobs?*', (route) =>
      route.fulfill({ json: { items: [record()] } })
    );
    await page.route('**/api/v1/jobs/receipt-job/logs*', (route) =>
      route.fulfill({ json: { items: [] } })
    );
    await page.route('**/api/v1/jobs/receipt-job', async (route) => {
      // Answered with the details as they were when asked for.
      const answer = details();
      detailsRequests += 1;
      if (holdCount > 0) {
        holdCount -= 1;
        await new Promise<void>((resolve) => held.push(resolve));
      }
      await route.fulfill({ json: answer });
    });
    await signIn(page);
    await page.goto('/activity');
    await expect
      .poll(() =>
        page.evaluate(() => window.__pandratorEventSources?.length ?? 0)
      )
      .toBeGreaterThan(0);
    const toggle = page.getByRole('button', { name: /^Voice upload/ });
    const receipt = page.getByRole('region', {
      name: 'Provider operation receipt'
    });
    await toggle.click();
    await expect(toggle).toHaveAttribute('aria-expanded', 'true');
    // The first answer is fixed before the job finishes, so the finished
    // receipt can only come from a later load.
    await expect.poll(() => detailsRequests).toBe(1);
    if (when === 'reopened over an earlier receipt')
      await expect(receipt).toContainText('provider_a');
    else await expect(receipt).toHaveCount(0);
    if (when !== 'expanded' && when !== 'loading') {
      await toggle.click();
      await expect(toggle).toHaveAttribute('aria-expanded', 'false');
    }
    if (when === 'reopened over an earlier receipt') holdCount = 1;
    finished = true;
    await page.evaluate(() =>
      window.__emitPandratorEvent?.('job.succeeded', {
        job_id: 'receipt-job',
        job_kind: 'voice.publish',
        status: 'succeeded',
        progress: 1,
        changed_entities: ['jobs']
      })
    );
    await expect(toggle).toHaveAccessibleDescription(/^Finished/);
    if (when === 'loading') releaseDetails();
    if (when === 'collapsed') {
      // A collapsed job stays lazy: its details load again on reopening.
      expect(detailsRequests).toBe(1);
      await toggle.click();
      await expect.poll(() => detailsRequests).toBe(2);
    }
    if (when === 'collapsed while loading') {
      // The held answer, from before the job finished, settles while the job
      // is collapsed: it is dropped without loading again, and reopening the
      // job loads its details afresh.
      const settled = page.waitForResponse((response) =>
        response.url().endsWith('/api/v1/jobs/receipt-job')
      );
      releaseDetails();
      await settled;
      await page.waitForTimeout(400);
      expect(detailsRequests).toBe(1);
      await toggle.click();
      await expect.poll(() => detailsRequests).toBe(2);
    }
    if (when === 'reopened over an earlier receipt') {
      // The earlier receipt went with the status change, so the reopened job
      // shows none while its details load.
      await toggle.click();
      await expect.poll(() => detailsRequests).toBe(2);
      await expect(receipt).toHaveCount(0);
      releaseDetails();
    }
    if (when === 'reopened while a stale receipt loads') {
      // Reopened before the stale answer settles: its receipt is dropped when
      // it settles, and shows neither during nor after the held reload.
      await toggle.click();
      await expect(toggle).toHaveAttribute('aria-expanded', 'true');
      releaseDetails();
      await expect.poll(() => detailsRequests).toBe(2);
      await expect(receipt).toHaveCount(0);
      releaseDetails();
    }
    await expect(receipt).toContainText('provider_b');
  });
}

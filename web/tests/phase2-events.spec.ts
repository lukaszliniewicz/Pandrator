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
  ).toMatch(/^\d+$/);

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
    const toggle = page.getByRole('button', { name: /voice\.publish/ });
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
    await expect(toggle).toContainText('succeeded');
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

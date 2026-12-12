import { expect, test, type Locator, type Page } from '@playwright/test';

// The cast panel compares the saved cast with current recordings through
// POST .../generation-recast/preview. Opening the panel compares at once;
// later service, model or revision changes settle for 750 ms first, so a burst
// sends one comparison for its last state. These tests run on Playwright's
// fake clock: it flows normally until a test pauses it, and while paused no
// app timer fires until the test advances time. That makes "nothing before
// 750 ms" exact instead of a race against wall-clock time.

const SETTLE_MS = 750;
const COMPARING = 'Comparing the saved cast with current recordings…';

type Selector = {
  key: string;
  label: string;
  affected_count: number;
  changed_count: number;
  missing_count: number;
  unverified_count: number;
  overridden_count: number;
};

function recastPreview(selectors: Selector[] = []) {
  return {
    speech_plan_revision_id: 'e2e-plan',
    controls_revision: 1,
    selection_hash: 'e2e-selection',
    settings_summary: { service: '', model: '' },
    selectors,
    selected_keys: selectors.map((item) => item.key),
    generate_count: 0,
    keep_count: 0,
    missing_count: 0,
    shared_segment_count: 0,
    blocked_reason: null
  };
}

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.locator('.app-shell')).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
}

async function createAudiobookSession(page: Page) {
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const response = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': auth.csrf_token },
    data: {
      interface_mode: 'advanced',
      name: `Cast preview settle ${crypto.randomUUID()}`,
      workflow_kind: 'audiobook'
    }
  });
  expect(response.ok()).toBeTruthy();
  return (await response.json()).id as string;
}

type Sent = { panel: number; dialog: number };

// Count recast previews by origin and answer them locally. The panel sends an
// empty body; the recast dialog always names its selection options. Counting
// happens in the page as `fetch` is called, not when the route sees the
// request, so a comparison that the last clock advance started is already
// counted when a test reads the totals. The counts live in the page, so they
// restart at zero on every navigation after this call.
async function countPreviews(page: Page, selectors: Selector[] = []) {
  await page.addInitScript(() => {
    const sent = { panel: 0, dialog: 0 };
    const send = window.fetch;
    Object.assign(window, { e2eRecastPreviews: sent });
    window.fetch = (input, init) => {
      const url = new URL(
        input instanceof Request ? input.url : String(input),
        location.href
      );
      if (url.pathname.endsWith('/generation-recast/preview')) {
        const body = JSON.parse(String(init?.body ?? '{}')) as object;
        if (Object.keys(body).length) sent.dialog++;
        else sent.panel++;
      }
      return send.call(window, input, init);
    };
  });
  await page.route('**/generation-recast/preview', (route) =>
    route.fulfill({ json: recastPreview(selectors) })
  );
  const all = () =>
    page.evaluate(() => ({
      ...(window as unknown as { e2eRecastPreviews: Sent }).e2eRecastPreviews
    }));
  return {
    all,
    panel: async () => (await all()).panel,
    dialog: async () => (await all()).dialog
  };
}

// Serve the real cast with its revision raised by `bump.by`, so "Refresh cast"
// hands the panel a new revision without any server-side event.
async function bumpCastRevision(page: Page, id: string) {
  const bump = { by: 0 };
  await page.route(
    `**/api/v1/sessions/${id}/generation-controls{,?*}`,
    async (route) => {
      if (route.request().method() !== 'GET') return route.fallback();
      const response = await route.fetch();
      const json = await response.json();
      await route.fulfill({
        response,
        json: { ...json, revision: json.revision + bump.by }
      });
    }
  );
  return bump;
}

type VoiceSetupTtsOverride = Partial<{
  service: string;
  model: string;
  voice: string;
}>;

// Hold the Voices card's setup reloads while `hold.on` is set. Saving the cast
// reports a flow change, so the card reloads its setup and hands the panel the
// same service, model and project voice again; holding the answer lets it land
// at a chosen moment instead of whenever the network delivers it. With
// `hold.tts` set, the held answers carry those TTS fields instead. `release()`
// answers every held reload and resolves once each answer has been parsed by
// the page and its queued tasks have run.
async function holdVoiceSetup(page: Page, id: string) {
  const voiceSetupPath = `/api/v1/sessions/${id}/voice-setup`;
  await page.addInitScript((targetPath: string) => {
    const state = { applied: 0 };
    const send = window.fetch;
    Object.assign(window, { e2eVoiceSetupApplied: state });
    window.fetch = (input, init) => {
      const url = new URL(
        input instanceof Request ? input.url : String(input),
        location.href
      );
      const method = (
        init?.method ?? (input instanceof Request ? input.method : 'GET')
      ).toUpperCase();
      const pending = send.call(window, input, init);
      if (method !== 'GET' || url.pathname !== targetPath) return pending;
      return pending.then((response) => {
        const readJson = response.json.bind(response);
        response.json = async () => {
          const value = await readJson();
          state.applied++;
          return value;
        };
        return response;
      });
    };
  }, voiceSetupPath);

  const applied = () =>
    page.evaluate(
      () =>
        (window as unknown as { e2eVoiceSetupApplied: { applied: number } })
          .e2eVoiceSetupApplied.applied
    );

  const held: (() => Promise<void>)[] = [];
  const hold = {
    on: false,
    tts: undefined as VoiceSetupTtsOverride | undefined,
    held,
    async release() {
      const before = await applied();
      const pending = held.splice(0);
      hold.on = false;
      await Promise.all(pending.map((answer) => answer()));
      if (pending.length) {
        await expect
          .poll(applied)
          .toBeGreaterThanOrEqual(before + pending.length);
        await drainPageTasks(page);
      }
    }
  };
  await page.route(
    `**/api/v1/sessions/${id}/voice-setup{,?*}`,
    async (route) => {
      if (!hold.on || route.request().method() !== 'GET')
        return route.fallback();
      const request = route.request();
      let resolveGate!: () => void;
      const gate = new Promise<void>((resolve) => {
        resolveGate = resolve;
      });
      let resolveRouted!: () => void;
      let rejectRouted!: (error: unknown) => void;
      const routed = new Promise<void>((resolve, reject) => {
        resolveRouted = resolve;
        rejectRouted = reject;
      });
      held.push(async () => {
        const responsePromise = request.response();
        resolveGate();
        await routed;
        const response = await responsePromise;
        if (!response || !response.ok()) {
          throw new Error(
            `Held voice-setup reload failed: ${response ? response.status() : 'no response'}`
          );
        }
        const failure = await response.finished();
        if (failure) throw failure;
      });
      await gate;
      try {
        if (hold.tts === undefined) {
          await route.fallback();
        } else {
          const response = await route.fetch();
          if (!response.ok()) {
            await route.fulfill({ response });
          } else {
            const json = await response.json();
            await route.fulfill({
              response,
              json: { ...json, tts: { ...json.tts, ...hold.tts } }
            });
          }
        }
        resolveRouted();
      } catch (error) {
        rejectRouted(error);
      }
    }
  );
  return hold;
}

// Let the page finish the tasks already queued, such as applying a response
// that has just arrived. A message channel is not on the fake clock.
function drainPageTasks(page: Page) {
  return page.evaluate(
    () =>
      new Promise<void>((resolve) => {
        const channel = new MessageChannel();
        channel.port1.onmessage = () => resolve();
        channel.port2.postMessage(null);
      })
  );
}

async function openMultiVoiceCast(page: Page, id: string) {
  await page.goto(`/sessions/${id}`);
  const card = page.getByRole('region', { name: 'Voices', exact: true });
  await expect(card).toBeVisible();
  await card.getByRole('radio', { name: /Multiple voices/ }).check();
  await expect(card.getByTestId('cast-disclosure')).toHaveAttribute('open');
  await expect(card.getByTestId('cast-summary')).toContainText('0 characters');
  return card;
}

// Freeze app timers from here on; the tests advance them explicitly.
async function pauseClock(page: Page) {
  const now = await page.evaluate(() => Date.now());
  await page.clock.pauseAt(now + 1_000);
}

async function refreshCast(page: Page, card: Locator) {
  const refresh = card.getByRole('button', {
    name: 'Refresh cast',
    exact: true
  });
  const loaded = page.waitForResponse(
    (response) =>
      new URL(response.url()).pathname.endsWith('/generation-controls') &&
      response.request().method() === 'GET'
  );
  await refresh.click();
  await loaded;
  // The button is disabled from the click until the load has been applied.
  await expect(refresh).toBeEnabled();
}

function isOpen(card: Locator) {
  return card
    .getByTestId('cast-disclosure')
    .evaluate((node) => (node as HTMLDetailsElement).open);
}

test.beforeEach(async ({ page }) => {
  await page.clock.install();
  await signIn(page);
});

test('opening the cast compares once, at once', async ({ page }) => {
  const id = await createAudiobookSession(page);
  const sent = await countPreviews(page);
  const card = await openMultiVoiceCast(page, id);
  await expect.poll(sent.panel).toBe(1);
  await expect(card.getByText(COMPARING)).toHaveCount(0);

  // No trailing comparison follows the opening one.
  await pauseClock(page);
  await page.clock.runFor(SETTLE_MS * 3);
  expect(await sent.all()).toEqual({ panel: 1, dialog: 0 });
});

test('a burst of cast changes sends one comparison after it settles', async ({
  page
}) => {
  const id = await createAudiobookSession(page);
  const bump = await bumpCastRevision(page, id);
  const sent = await countPreviews(page);
  const card = await openMultiVoiceCast(page, id);
  await expect.poll(sent.panel).toBe(1);
  await expect(card.getByText(COMPARING)).toHaveCount(0);
  await pauseClock(page);

  // Three new revisions while no fake time passes: each restarts the wait.
  for (const by of [1, 2, 3]) {
    bump.by = by;
    await refreshCast(page, card);
    await expect(card.getByText(COMPARING)).toBeVisible();
  }
  expect(await sent.panel()).toBe(1);

  await page.clock.runFor(SETTLE_MS - 1);
  expect(await sent.panel()).toBe(1);
  await expect(card.getByText(COMPARING)).toBeVisible();

  await page.clock.runFor(1);
  await expect.poll(sent.panel).toBe(2);
  await expect(card.getByText(COMPARING)).toHaveCount(0);
  await page.clock.runFor(SETTLE_MS * 3);
  expect(await sent.all()).toEqual({ panel: 2, dialog: 0 });
});

test('collapsing the cast drops a pending comparison', async ({ page }) => {
  const id = await createAudiobookSession(page);
  const bump = await bumpCastRevision(page, id);
  const sent = await countPreviews(page);
  const card = await openMultiVoiceCast(page, id);
  await expect.poll(sent.panel).toBe(1);
  await expect(card.getByText(COMPARING)).toHaveCount(0);
  await pauseClock(page);

  bump.by = 1;
  await refreshCast(page, card);
  await expect(card.getByText(COMPARING)).toBeVisible();
  await card.getByTestId('cast-summary').click();
  await expect.poll(() => isOpen(card)).toBe(false);
  await page.clock.runFor(SETTLE_MS * 3);
  expect(await sent.panel()).toBe(1);

  // Opening again compares at once, without waiting for fake time.
  await card.getByTestId('cast-summary').click();
  await expect.poll(() => isOpen(card)).toBe(true);
  await expect.poll(sent.panel).toBe(2);
  await page.clock.runFor(SETTLE_MS * 3);
  expect(await sent.panel()).toBe(2);
});

// Save while the recast dialog opens, hold the Voices card's setup reload,
// check that nothing compares while the dialog is open, then cancel it and
// wait for the held comparison. Returns with the reload still held.
async function cancelRecastWithSetupHeld(
  page: Page,
  tts?: VoiceSetupTtsOverride
) {
  const id = await createAudiobookSession(page);
  const sent = await countPreviews(page, [
    {
      key: 'narrator',
      label: 'Narrator',
      affected_count: 2,
      changed_count: 2,
      missing_count: 0,
      unverified_count: 0,
      overridden_count: 0
    }
  ]);
  const setup = await holdVoiceSetup(page, id);
  setup.tts = tts;
  const card = await openMultiVoiceCast(page, id);
  await expect.poll(sent.panel).toBe(1);
  await expect(card.getByText(COMPARING)).toHaveCount(0);
  await card.getByRole('button', { name: 'Add speaker', exact: true }).click();
  await card
    .locator('article')
    .first()
    .getByLabel('Speaker name', { exact: true })
    .fill('Alice');
  await expect(card.getByText('Checking voice setup…')).toHaveCount(0);
  await pauseClock(page);

  // Saving raises the revision and reports a flow change; both schedule a
  // panel comparison that must wait for the dialog's own preview to finish.
  // The flow change also reloads the Voices card's setup: hold that reload.
  setup.on = true;
  await card
    .getByRole('button', {
      name: 'Save & regenerate changed voices…',
      exact: true
    })
    .click();
  const dialog = page.getByRole('dialog', {
    name: 'Regenerate selected voices'
  });
  await expect(dialog).toBeVisible();
  await expect.poll(sent.dialog).toBe(1);
  await expect.poll(() => setup.held.length).toBeGreaterThan(0);
  await page.clock.runFor(SETTLE_MS * 3);
  expect(await sent.panel()).toBe(1);

  await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(dialog).toHaveCount(0);
  await expect.poll(sent.panel).toBe(2);
  await expect(card.getByText(COMPARING)).toHaveCount(0);
  return { card, sent, setup };
}

test('a comparison due while the recast dialog is open waits for it to close', async ({
  page
}) => {
  const { card, sent, setup } = await cancelRecastWithSetupHeld(page);

  // The setup reload answers only now, after the held comparison has run. The
  // service, model and project voice are unchanged, so it must not compare a
  // third time.
  await setup.release();
  await expect(card.getByText(COMPARING)).toHaveCount(0);
  await page.clock.runFor(SETTLE_MS * 3);
  expect(await sent.all()).toEqual({ panel: 2, dialog: 1 });
});

for (const [field, tts] of [
  ['model', { model: 'e2e-changed-model' }],
  ['service', { service: 'e2e-changed-service' }],
  ['project voice', { voice: 'e2e-changed-voice' }]
] as const) {
  test(`a setup reload that changes the ${field} compares once after it settles`, async ({
    page
  }) => {
    const { card, sent, setup } = await cancelRecastWithSetupHeld(page, tts);

    await setup.release();
    await expect(card.getByText(COMPARING)).toBeVisible();
    await page.clock.runFor(SETTLE_MS - 1);
    expect(await sent.panel()).toBe(2);
    await expect(card.getByText(COMPARING)).toBeVisible();
    await page.clock.runFor(1);
    await expect.poll(sent.panel).toBe(3);
    await expect(card.getByText(COMPARING)).toHaveCount(0);
    await page.clock.runFor(SETTLE_MS * 3);
    expect(await sent.all()).toEqual({ panel: 3, dialog: 1 });
  });
}

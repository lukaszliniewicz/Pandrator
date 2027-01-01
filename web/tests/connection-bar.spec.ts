import { expect, test, type Page } from '@playwright/test';

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const closeTour = page.getByRole('button', { name: 'Close tour' });
  if (await closeTour.isVisible()) await closeTour.click();
}

/** Stand between the page and the server, as a restart or a dropped line does. */
async function serverSwitch(page: Page) {
  let state: 'up' | 'gone' | 'starting' = 'up';
  let version = '';
  await page.route('**/api/v1/**', async (route) => {
    if (state === 'gone') return route.abort('connectionrefused');
    const health = route.request().url().includes('/api/v1/health');
    if (version && health)
      return route.fulfill({ json: { status: 'ok', ready: true, version } });
    if (state === 'starting')
      return health
        ? route.fulfill({ json: { status: 'ok', ready: false } })
        : route.fulfill({
            status: 503,
            json: { error: { code: 'starting', message: 'Getting ready.' } }
          });
    if (version && route.request().url().includes('/api/v1/events/snapshot')) {
      const response = await route.fetch();
      const json = await response.json();
      json.capabilities.application = { version };
      return route.fulfill({ response, json });
    }
    return route.fallback();
  });
  return {
    to: (next: typeof state, as = '') => {
      state = next;
      version = as;
    }
  };
}

/** The open stream belongs to a request that was let through: end it. */
async function rememberStreams(page: Page) {
  await page.addInitScript(() => {
    const Original = window.EventSource;
    window.__eventSources = [];
    window.EventSource = class extends Original {
      constructor(url: string | URL, options?: EventSourceInit) {
        super(url, options);
        window.__eventSources!.push(this);
        this.addEventListener('open', () => (window.__streamOpened = true));
      }
    };
  });
}

const streams = (page: Page) =>
  page.evaluate(() => window.__eventSources?.length ?? 0);

/** Until the stream has opened, its opening would undo an error made up here. */
const openStream = (page: Page) =>
  expect.poll(() => page.evaluate(() => window.__streamOpened)).toBe(true);

// A page that closes drops requests that a route is still answering.
test.afterEach(({ page }) => page.unrouteAll({ behavior: 'ignoreErrors' }));

async function dropStream(page: Page) {
  await page.evaluate(() => {
    for (const source of window.__eventSources ?? []) {
      source.close();
      source.onerror?.(new Event('error'));
    }
  });
}

declare global {
  interface Window {
    __eventSources?: EventSource[];
    __streamOpened?: boolean;
  }
}

test('the page says when Pandrator is gone, keeps what was typed and catches up', async ({
  page
}) => {
  await rememberStreams(page);
  const server = await serverSwitch(page);
  await signIn(page);
  const bar = page.getByRole('status').filter({ hasText: 'Pandrator is' });
  await page.goto('/sources');
  const search = page.getByRole('textbox', { name: 'Search sources' });
  await search.fill('typed before');
  await expect
    .poll(() => page.evaluate(() => window.__eventSources!.length))
    .toBeGreaterThan(0);

  server.to('gone');
  await dropStream(page);
  await expect(bar).toContainText('Pandrator is not answering', {
    timeout: 15_000
  });
  server.to('starting');
  await expect(bar).toContainText('Pandrator is starting', { timeout: 10_000 });
  await expect(search).toHaveValue('typed before');

  const opened = await page.evaluate(() => window.__eventSources!.length);
  server.to('up');
  await expect(bar).toHaveCount(0, { timeout: 15_000 });
  await expect
    .poll(() => page.evaluate(() => window.__eventSources!.length))
    .toBeGreaterThan(opened);
  await expect(search).toHaveValue('typed before');

  // Another version came up: the page is old and says so.
  server.to('gone');
  await dropStream(page);
  await expect(bar).toContainText('not answering', { timeout: 15_000 });
  server.to('up', '99.0.0');
  const updated = page.getByText('Pandrator was updated.');
  await expect(updated).toBeVisible({ timeout: 15_000 });
  await expect(search).toHaveValue('typed before');
  await expect(page.getByRole('button', { name: 'Reload' })).toBeVisible();
});

test('an update is noticed when the browser opened the updates again itself', async ({
  page
}) => {
  await rememberStreams(page);
  const server = await serverSwitch(page);
  await signIn(page);
  await page.goto('/sources');
  await openStream(page);
  server.to('gone');
  // Without closing it, as a browser does that goes on trying.
  await page.evaluate(() => {
    window.__eventSources!.at(-1)!.onerror?.(new Event('error'));
  });
  await expect(page.getByText(/Pandrator is not answering/)).toBeVisible({
    timeout: 15_000
  });
  const opened = await streams(page);
  server.to('starting');
  await expect(page.getByText(/Pandrator is starting/)).toBeVisible();
  server.to('up', '99.0.0');
  await page.evaluate(() => {
    window.__eventSources!.at(-1)!.onopen?.(new Event('open'));
  });
  await expect(page.getByText('Pandrator was updated.')).toBeVisible();
  expect(await streams(page)).toBe(opened);
});

test('one slow or lost answer shows nothing', async ({ page }) => {
  await rememberStreams(page);
  await signIn(page);
  await page.goto('/sources');
  await openStream(page);
  let asked = 0;
  await page.route('**/api/v1/health', (route) => {
    asked += 1;
    return asked === 1 ? route.abort('connectionreset') : route.continue();
  });
  const bar = page.getByText(/Pandrator is not answering/);
  let shown = false;
  void bar
    .waitFor({ timeout: 30_000 })
    .then(() => (shown = true))
    .catch(() => undefined);
  await dropStream(page);
  await expect.poll(() => asked, { timeout: 20_000 }).toBeGreaterThan(1);
  await expect(bar).toHaveCount(0);
  expect(shown).toBe(false);
});

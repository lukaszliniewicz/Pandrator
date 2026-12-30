import { expect, test, type Page } from '@playwright/test';

// Pandrator opened from another computer over plain HTTP: the browser offers
// neither crypto.randomUUID nor crypto.subtle nor the microphone there. The
// name below stands for such an address; its requests go to the test server.
const PLAIN = 'http://pandrator.test';

async function openOverPlainHttp(page: Page) {
  const server = test.info().project.use.baseURL!;
  await page.route(`${PLAIN}/**`, async (route) => {
    const url = new URL(route.request().url());
    // A fulfilled response cannot stay open, and the page has a fallback.
    if (url.pathname.startsWith('/api/v1/events/stream')) return route.abort();
    const headers = { ...route.request().headers() };
    // Firefox names the made-up host here, and the server does not trust it.
    delete headers.host;
    delete headers.origin;
    delete headers.referer;
    const response = await route.fetch({
      url: `${server}${url.pathname}${url.search}`,
      headers
    });
    await route.fulfill({ response });
  });
  await page.goto(`${PLAIN}/`);
  expect(
    await page.evaluate(() => [
      isSecureContext,
      typeof crypto.randomUUID,
      typeof crypto.subtle
    ])
  ).toEqual([false, 'undefined', 'undefined']);
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  // Firefox may warn below a password field on such a page, and then the first
  // click outside the warning only closes it.
  await expect(async () => {
    const signIn = page.getByRole('button', { name: 'Sign in', exact: true });
    if (await signIn.isVisible()) await signIn.click({ timeout: 2000 });
    await expect(page.locator('.app-shell')).toBeVisible({ timeout: 3000 });
  }).toPass();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  const auth = await page.evaluate(async () =>
    (await fetch('/api/v1/auth/status')).json()
  );
  return { 'X-CSRF-Token': auth.csrf_token as string };
}

async function post(
  page: Page,
  headers: Record<string, string>,
  path: string,
  data: unknown
) {
  return page.evaluate(
    async ([url, sent, body]) => {
      const response = await fetch(url as string, {
        method: 'POST',
        headers: {
          ...(sent as Record<string, string>),
          'Content-Type': 'application/json'
        },
        body: JSON.stringify(body)
      });
      if (!response.ok) throw new Error(await response.text());
      return response.json();
    },
    [`/api/v1${path}`, headers, data] as const
  );
}

test.afterEach(async ({ page }) => {
  await page.unrouteAll({ behavior: 'ignoreErrors' });
});

test('a project can be created over plain HTTP', async ({ page }) => {
  await openOverPlainHttp(page);
  await page.goto(`${PLAIN}/sessions`);
  await page.getByRole('button', { name: 'Add project', exact: true }).click();
  const dialog = page.getByRole('dialog');
  await dialog
    .getByRole('button', {
      name: 'Skip guidance and open a fully customizable project'
    })
    .click();
  await dialog.getByRole('button', { name: 'Add later', exact: true }).click();
  await dialog.getByRole('button', { name: 'Continue', exact: true }).click();
  const name = `Plain HTTP ${crypto.randomUUID()}`;
  await dialog.getByLabel('Project name', { exact: true }).fill(name);
  await dialog
    .getByRole('button', { name: 'Create project', exact: true })
    .click();
  await expect(page).toHaveURL(/\/sessions\/[a-z0-9-]+$/);
  await expect(page.getByRole('heading', { name, exact: true })).toBeVisible();
});

test('generation starts over plain HTTP', async ({ page }) => {
  const headers = await openOverPlainHttp(page);
  const session = await post(page, headers, '/sessions', {
    name: `Plain HTTP generation ${crypto.randomUUID()}`,
    workflow_kind: 'audiobook'
  });
  await post(page, headers, `/sessions/${session.id}/generation-plan`, {
    segments: [{ text: 'First block.' }, { text: 'Second block.' }]
  });
  const admissions: string[] = [];
  await page.route(
    `**/api/v1/sessions/${session.id}/generation-runs/preview`,
    async (route) => {
      const { speech_plan_revision_id } = route.request().postDataJSON();
      await route.fulfill({
        json: {
          speech_plan_revision_id,
          selection_hash: 'hash',
          settings_summary: {
            service: 'XTTS',
            model: 'xtts-v2',
            voice: 'Narrator'
          },
          mode: 'stale',
          total_count: 2,
          generate_count: 2,
          preserve_count: 0,
          replace_count: 0,
          missing_count: 2,
          reasons: {
            missing_audio: 2,
            edited_or_failed: 0,
            settings_changed: 0,
            voice_changed: 0,
            performance_changed: 0,
            identity_unknown: 0
          },
          first_generate_ordinal: 0
        }
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/generation-admissions`,
    async (route) => {
      admissions.push(route.request().headers()['idempotency-key']);
      await route.fulfill({ status: 202, json: { job_id: 'plain-job' } });
    }
  );
  await page.route('**/api/v1/jobs/plain-job', (route) =>
    route.fulfill({
      json: {
        id: 'plain-job',
        status: 'succeeded',
        result_json: { generation_run_id: 'plain-run' }
      }
    })
  );
  await page.route('**/api/v1/generation-runs/plain-run', (route) =>
    route.fulfill({
      json: {
        id: 'plain-run',
        session_id: session.id,
        sequence_number: 1,
        operation: 'generate',
        label: 'Run 1',
        status: 'queued',
        progress: 0,
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString()
      }
    })
  );
  await page.goto(`${PLAIN}/sessions/${session.id}/generation`);
  await page
    .locator('.generation-workspace')
    .getByRole('button', { name: 'Generate', exact: true })
    .click();
  const dialog = page.getByTestId('generation-start-dialog');
  await dialog.getByTestId('generation-start-submit').click();
  await expect(dialog).toBeHidden();
  expect(admissions).toHaveLength(1);
});

test('subtitles can be saved over plain HTTP', async ({ page }) => {
  const headers = await openOverPlainHttp(page);
  const session = await post(page, headers, '/sessions', {
    interface_mode: 'advanced',
    name: `Plain HTTP subtitles ${crypto.randomUUID()}`,
    workflow_kind: 'voiceover'
  });
  await page.evaluate(
    async ([id, token, captions]) => {
      const form = new FormData();
      form.set('session_id', id);
      form.set(
        'file',
        new File([captions], 'captions.srt', { type: 'application/x-subrip' })
      );
      const response = await fetch('/api/v1/uploads', {
        method: 'POST',
        headers: { 'X-CSRF-Token': token },
        body: form
      });
      if (!response.ok) throw new Error(await response.text());
    },
    [
      session.id as string,
      headers['X-CSRF-Token'],
      '1\n00:00:00,000 --> 00:00:02,000\nThe night train.\n'
    ] as const
  );
  const [captions] = await page.evaluate(
    async (id) =>
      (await (await fetch(`/api/v1/sessions/${id}/subtitles/catalog`)).json())
        .items,
    session.id as string
  );
  await page.goto(
    `${PLAIN}/sessions/${session.id}/text?review=${captions.artifact_id}`
  );
  const review = page.getByRole('dialog', { name: 'Compare and refine' });
  const cue = review.getByRole('textbox', { name: /text/i }).first();
  await cue.fill('The night train, at last.');
  const saved = page.waitForResponse(
    (response) =>
      response.request().method() === 'POST' &&
      response.url().endsWith('/review')
  );
  await review.getByRole('button', { name: /^Save/ }).click();
  expect((await saved).ok()).toBeTruthy();
  await expect(review.getByRole('alert')).toHaveCount(0);
});

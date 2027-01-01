import { expect, test, type Page } from '@playwright/test';

// A person in Poland: times the server sends without a zone would be read an
// hour or two early here, and in no other way in a browser set to UTC.
test.use({ timezoneId: 'Europe/Warsaw' });

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.locator('.app-shell')).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  const { csrf_token } = await (
    await page.request.get('/api/v1/auth/status')
  ).json();
  const headers = { 'X-CSRF-Token': csrf_token };
  return {
    async project(name: string) {
      const created = await page.request.post('/api/v1/sessions', {
        headers,
        data: {
          name: `${name} ${crypto.randomUUID().slice(0, 8)}`,
          workflow_kind: 'audiobook'
        }
      });
      expect(created.ok(), await created.text()).toBeTruthy();
      return (await created.json()).id as string;
    },
    async job(sessionId: string, duration = 0) {
      const queued = await page.request.post('/api/v1/jobs', {
        headers,
        data: { kind: 'noop', session_id: sessionId, payload: { duration } }
      });
      expect(queued.ok(), await queued.text()).toBeTruthy();
      return (await queued.json()) as { id: string; created_at: string };
    },
    async finished(jobId: string) {
      await expect
        .poll(
          async () =>
            (await (await page.request.get(`/api/v1/jobs/${jobId}`)).json())
              .status,
          { timeout: 60_000 }
        )
        .toBe('succeeded');
    }
  };
}

test('a project keeps its jobs after much work elsewhere, with their own times', async ({
  page
}) => {
  test.setTimeout(150_000);
  const app = await signIn(page);
  const older = await app.project('Older');
  const busy = await app.project('Busy');
  const job = await app.job(older);
  await app.finished(job.id);
  let last = job;
  for (let index = 0; index < 45; index += 1) last = await app.job(busy);
  await app.finished(last.id);

  await page.goto(`/sessions/${older}/activity`);
  const row = page.getByRole('article');
  await expect(row).toHaveCount(1);
  await expect(
    row.getByRole('button', { name: 'Test job', exact: true })
  ).toBeVisible();
  await expect(row).toContainText('Finished');
  await row.getByRole('button', { name: 'Logs', exact: true }).click();
  const first = row.locator('.log-line time').first();
  await expect(first).toBeVisible();
  const apart = await first.evaluate(
    (element, created) =>
      Math.abs(Date.parse(element.textContent!) - Date.parse(created)),
    job.created_at
  );
  expect(apart).toBeLessThan(60_000);
  await page.screenshot({
    path: test.info().outputPath('project-activity-1280.png'),
    fullPage: true
  });

  await page.goto('/activity');
  await expect(page.getByRole('article')).toHaveCount(40);
  await page.getByRole('button', { name: 'Show older' }).click();
  await expect(page.getByRole('article').nth(45)).toBeVisible();
  await page.setViewportSize({ width: 390, height: 900 });
  await page.screenshot({
    path: test.info().outputPath('activity-390.png')
  });
});

test('an open log of a running job follows it', async ({ page }) => {
  const app = await signIn(page);
  const project = await app.project('Running');
  let asked = 0;
  await page.route('**/api/v1/jobs/*/logs?**', (route) => {
    asked += 1;
    return route.fulfill({
      json: {
        truncated: true,
        items: Array.from({ length: asked }, (_, index) => ({
          id: index + 1,
          event_type: 'job.log',
          payload_json: { message: `Line ${index + 1}` },
          created_at: new Date().toISOString()
        }))
      }
    });
  });
  await app.job(project, 30);
  await page.goto(`/sessions/${project}/activity`);
  await page.getByRole('button', { name: 'Logs', exact: true }).click();
  await expect(page.getByText('Line 1', { exact: true })).toBeVisible();
  await expect(
    page.getByText(/Only the last \d+ lines\s+are shown/)
  ).toBeVisible();
  await expect(page.getByText('Line 2', { exact: true })).toBeVisible({
    timeout: 15_000
  });
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(page.getByRole('article')).toContainText('Cancelled', {
    timeout: 20_000
  });
});

test('a log that could not be read appears once a later reading has it', async ({
  page
}) => {
  const app = await signIn(page);
  const project = await app.project('Recovers');
  let asked = 0;
  await page.route('**/api/v1/jobs/*/logs?**', (route) => {
    asked += 1;
    if (asked === 1)
      return route.fulfill({
        status: 500,
        json: { error: { code: 'x', message: 'The log could not be read.' } }
      });
    return route.fulfill({
      json: {
        truncated: false,
        items: [
          {
            id: 1,
            event_type: 'job.log',
            payload_json: { message: 'Read at last' },
            created_at: new Date().toISOString()
          }
        ]
      }
    });
  });
  await app.job(project, 30);
  await page.goto(`/sessions/${project}/activity`);
  await page.getByRole('button', { name: 'Logs', exact: true }).click();
  await expect(page.getByText('The log could not be read.')).toBeVisible();
  await expect(page.getByText('Read at last', { exact: true })).toBeVisible({
    timeout: 15_000
  });
  await expect(page.getByText('The log could not be read.')).toHaveCount(0);
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
});

import { expect, test, type Page } from '@playwright/test';

async function openCleaning(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  const { csrf_token } = await (
    await page.request.get('/api/v1/auth/status')
  ).json();
  const headers = { 'X-CSRF-Token': csrf_token };
  const { id } = await (
    await page.request.post('/api/v1/sessions', {
      headers,
      data: {
        name: `Cleaning ${crypto.randomUUID()}`,
        workflow_kind: 'audiobook'
      }
    })
  ).json();
  const uploaded = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: id,
      purpose: 'source',
      file: {
        name: 'letters.txt',
        mimeType: 'text/plain',
        buffer: Buffer.from('Page 1\n\nDear Marta, the ferry left at dawn.')
      }
    }
  });
  expect(uploaded.ok(), await uploaded.text()).toBeTruthy();

  const server = {
    status: '',
    steps: [] as unknown[],
    reads: 0,
    refuseAccept: false
  };
  const run = () => ({
    id: 'run-1',
    job_id: 'job-1',
    kind: 'source_cleaning',
    session_id: id,
    status: server.status,
    created_at: new Date().toISOString()
  });
  await page.route(`**/api/v1/sessions/${id}/agent-runs**`, async (route) => {
    if (route.request().method() === 'POST') {
      server.status = 'queued';
      return route.fulfill({ status: 202, json: run() });
    }
    server.reads += 1;
    if (server.reads === 3)
      return route.fulfill({ status: 502, body: 'Bad gateway' });
    await route.fulfill({ json: { items: server.status ? [run()] : [] } });
  });
  await page.route('**/api/v1/agent-runs/run-1/steps', (route) =>
    route.fulfill({ json: { items: server.steps } })
  );
  await page.route('**/api/v1/agent-runs/run-1/accept', (route) => {
    if (server.refuseAccept)
      return route.fulfill({
        status: 409,
        json: {
          error: {
            code: 'invalid_state',
            message: 'This result is not ready to be accepted.',
            details: null,
            request_id: 'test'
          }
        }
      });
    server.status = 'accepted';
    return route.fulfill({ json: run() });
  });
  await page.goto(`/sessions/${id}/cleaning`);
  return server;
}

test('a cleaning run shows its steps and its result without touching the page', async ({
  page
}) => {
  const server = await openCleaning(page);
  await page.getByRole('button', { name: 'Run cleaning' }).click();
  await expect(page.getByRole('button', { name: 'Stop' })).toBeVisible();
  server.status = 'running';
  server.steps = [
    {
      id: 'step-1',
      agent_run_id: 'run-1',
      ordinal: 1,
      phase: 'boilerplate',
      status: 'completed',
      summary: 'Removed one page number.'
    }
  ];
  // One of the requests fails on the way.
  await expect(page.getByText('Removed one page number.')).toBeVisible();
  server.status = 'completed';
  const accept = page.getByRole('button', { name: 'Accept result' });
  await expect(accept).toBeVisible();
  await expect(page.getByRole('button', { name: 'Stop' })).toHaveCount(0);

  server.refuseAccept = true;
  await accept.click();
  await expect(page.getByRole('alert')).toContainText(
    'This result is not ready to be accepted.'
  );
  server.refuseAccept = false;
  await accept.click();
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(page.getByText('Accepted', { exact: true })).toBeVisible();
});

test('a cleaning page that cannot be loaded says so and tries again', async ({
  page
}) => {
  let broken = true;
  await page.route('**/api/v1/sessions/*/settings/output', (route) =>
    broken ? route.fulfill({ status: 500, body: '' }) : route.fallback()
  );
  await openCleaning(page);
  await expect(
    page.getByRole('heading', { name: 'Text cleaning could not be opened' })
  ).toBeVisible();
  broken = false;
  await page.getByRole('button', { name: 'Try again' }).click();
  await expect(
    page.getByRole('heading', { name: 'Source cleaning' })
  ).toBeVisible();
});

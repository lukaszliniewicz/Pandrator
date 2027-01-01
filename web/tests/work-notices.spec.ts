import { expect, test } from '@playwright/test';

const at = (seconds: number) =>
  new Date(1_800_000_000_000 + seconds * 1000).toISOString();

test('the tab says where one is and how far the work is, and long work tells when it ends', async ({
  page
}) => {
  await page.addInitScript(() => {
    const told: { title: string; body?: string }[] = [];
    class FakeNotification {
      static permission = 'default';
      static requestPermission() {
        FakeNotification.permission = 'granted';
        return Promise.resolve('granted');
      }
      onclick: (() => void) | null = null;
      constructor(title: string, options: { body?: string }) {
        told.push({ title, body: options.body });
        Object.assign(window, { lastMessage: this });
      }
      close() {}
    }
    Object.assign(window, { Notification: FakeNotification, told });
  });
  const project = {
    id: 'winter',
    name: 'Winter',
    available: true,
    trashed: false
  };
  const job = {
    id: 'speak',
    kind: 'generation.run',
    session_id: 'winter',
    project,
    status: 'running',
    progress: 0.624,
    progress_detail: 'Passage 62 of 100',
    created_at: at(0),
    started_at: at(1),
    finished_at: null as string | null
  };
  await page.route('**/api/v1/jobs?*', (route) =>
    route.fulfill({ json: { items: [job], next_cursor: null } })
  );
  await page.route('**/api/v1/events/snapshot*', async (route) => {
    const answer = await route.fetch();
    const snapshot = await answer.json();
    await route.fulfill({
      response: answer,
      json: { ...snapshot, jobs: { ...snapshot.jobs, items: [job] } }
    });
  });
  await page.goto('/');
  await expect(page).toHaveTitle('Pandrator');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  await expect(page).toHaveTitle('62 % · Pandrator');
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();

  await page.getByRole('link', { name: 'Projects', exact: true }).click();
  await expect(page).toHaveTitle('62 % · Projects · Pandrator');
  await page.getByRole('link', { name: 'Activity & logs' }).click();
  await expect(page).toHaveTitle('62 % · Activity & logs · Pandrator');
  await page.getByRole('button', { name: 'Tell me when it is done' }).click();
  await expect(
    page.getByText('This browser tells you when work')
  ).toBeVisible();
  await page.screenshot({
    path: test.info().outputPath('activity.png'),
    fullPage: true
  });

  // Somebody works in another window meanwhile.
  await page.evaluate(() => {
    document.hasFocus = () => false;
  });
  Object.assign(job, {
    status: 'succeeded',
    progress: 1,
    finished_at: at(900)
  });
  await page.getByRole('button', { name: 'Refresh' }).click();
  await expect(page).toHaveTitle('Finished · Activity & logs · Pandrator', {
    timeout: 15_000
  });
  expect(
    await page.evaluate(() => (window as unknown as { told: unknown }).told)
  ).toEqual([{ title: 'Finished: Winter', body: 'The narration is done.' }]);
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await expect(page).toHaveTitle('Activity & logs · Pandrator');

  await page.getByRole('button', { name: 'Stop telling me' }).click();
  await expect(
    page.getByRole('button', { name: 'Tell me when it is done' })
  ).toBeVisible();
});

test('a project names itself and its section in the title', async ({
  page
}) => {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': auth.csrf_token },
    data: {
      interface_mode: 'advanced',
      name: 'Named project',
      workflow_kind: 'audiobook'
    }
  });
  const id = (await created.json()).id as string;
  await page.goto(`/sessions/${id}/sources`);
  await expect(page).toHaveTitle('Named project · Sources · Pandrator');
  await page.goto(`/sessions/${id}`);
  await expect(page).toHaveTitle('Named project · Overview · Pandrator');
  await page.goto('/settings/workspaces');
  await expect(page).toHaveTitle('Workspaces & invitations · Pandrator');
});

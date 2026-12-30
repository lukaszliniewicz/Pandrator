import { expect, test, type Page } from '@playwright/test';

async function signIn(page: Page) {
  const response = await page.request.post('/api/v1/auth/login', {
    data: { password: 'pandrator-e2e' }
  });
  expect(response.ok(), await response.text()).toBeTruthy();
  return (await response.json()).csrf_token as string;
}

async function closeTour(page: Page) {
  await expect(page.locator('.app-shell')).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
}

test('a save works in the older tab after another sign-in in the same browser', async ({
  page
}) => {
  const first = await signIn(page);
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': first },
    data: {
      name: `Two tabs ${crypto.randomUUID()}`,
      workflow_kind: 'audiobook'
    }
  });
  const session = await created.json();
  await page.goto(`/sessions/${session.id}`);
  await closeTour(page);

  // What Open in the Manager does in a new tab: a new session in the cookie.
  expect(await signIn(page)).not.toBe(first);

  const answers: number[] = [];
  const keys: (string | undefined)[] = [];
  page.on('response', (response) => {
    if (response.request().method() !== 'PATCH') return;
    answers.push(response.status());
    keys.push(response.request().headers()['idempotency-key']);
  });
  await page.getByRole('button', { name: /^Rename project/ }).click();
  const name = `Renamed in the older tab ${crypto.randomUUID()}`;
  await page.getByLabel('Project name', { exact: true }).fill(name);
  await page.keyboard.press('Enter');
  await expect
    .poll(async () => {
      const stored = await page.request.get(`/api/v1/sessions/${session.id}`);
      return (await stored.json()).name;
    })
    .toBe(name);
  await expect.poll(() => answers).toEqual([403, 200]);
  expect(keys[0]).toBe(keys[1]);
});

test('a used one-time link opens Pandrator in a signed-in browser, and Back works afterwards', async ({
  page
}) => {
  await signIn(page);
  await page.goto('/#bootstrap=already-used');
  await closeTour(page);
  await expect(page).toHaveURL(/\/$/);
  await page
    .locator('#app-navigation')
    .getByRole('link', { name: 'Projects', exact: true })
    .click();
  const projects = page.getByRole('heading', { name: 'Projects', exact: true });
  await expect(projects).toBeVisible();
  await page.goBack();
  await expect(page).toHaveURL(/\/$/);
  await expect(projects).toBeHidden();
});

test('an owner link in a collaborative installation leads to a sign-in with a login name', async ({
  page
}) => {
  await page.route('**/api/v1/auth/status', async (route) => {
    const response = await route.fetch();
    const json = await response.json();
    json.installation = { ...json.installation, collaboration_enabled: true };
    await route.fulfill({ response, json });
  });
  await page.goto('/#bootstrap=owner-token');
  await expect(page.getByLabel('Login name')).toBeVisible();
  await expect(page).toHaveURL(/\/$/);
});

test('an unreachable server offers another try and no sign-in form', async ({
  page
}, info) => {
  await signIn(page);
  await page.route('**/api/v1/auth/status', (route) => route.abort());
  await page.goto('/');
  await expect(
    page.getByRole('heading', { name: 'Pandrator cannot be reached' })
  ).toBeVisible();
  await expect(page.getByLabel('Owner password')).toHaveCount(0);
  await page.screenshot({ path: info.outputPath('unreachable-light.png') });
  await page.unroute('**/api/v1/auth/status');
  await page.getByRole('button', { name: 'Try again' }).click();
  await expect(page.locator('.app-shell')).toBeVisible();
});

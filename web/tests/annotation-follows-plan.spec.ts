import { expect, test, type Page } from '@playwright/test';

/** A real audiobook on the annotation page, with a draft and its first block open. */
async function annotating(page: Page) {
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
  const created = await page.request.post('/api/v1/sessions', {
    headers,
    data: {
      name: `Follow the plan ${crypto.randomUUID().slice(0, 8)}`,
      workflow_kind: 'audiobook',
      source_language: 'en',
      interface_mode: 'advanced'
    }
  });
  const { id } = await created.json();
  async function prepare(word: string) {
    const planned = await page.request.post(
      `/api/v1/sessions/${id}/generation-plan`,
      {
        headers,
        data: { segments: [{ text: `${word} block.` }] }
      }
    );
    expect(planned.ok(), await planned.text()).toBeTruthy();
  }
  await prepare('First');
  await page.goto(`/sessions/${id}/speech`);
  const panel = page.getByRole('region', {
    name: 'Annotation workspace',
    exact: true
  });
  await panel
    .getByRole('button', { name: 'Create manual draft', exact: true })
    .click();
  await expect(panel.getByLabel('Accepted spoken text')).toHaveValue(
    'First block.'
  );
  return { panel, prepare };
}

const notice = 'The speech plan was prepared again.';

test('without unsaved text the page reads the new plan by itself', async ({
  page
}) => {
  const { panel, prepare } = await annotating(page);
  await prepare('Second');
  await expect(panel.getByLabel('Accepted spoken text')).toHaveCount(0);
  await expect(panel.getByText(notice)).toHaveCount(0);
  await panel
    .getByRole('button', { name: 'Create manual draft', exact: true })
    .click();
  await expect(panel.getByLabel('Accepted spoken text')).toHaveValue(
    'Second block.'
  );
});

test('with unsaved text the page asks, and keeps the text to be copied', async ({
  page
}) => {
  const { panel, prepare } = await annotating(page);
  const direction = panel.getByLabel('Block delivery direction');
  await direction.fill('Quietly, as an aside.');
  await prepare('Second');
  await expect(panel.getByText(notice)).toBeVisible();
  await panel.getByRole('button', { name: 'Keep my text here' }).click();
  await expect(panel.getByText(notice)).toHaveCount(0);
  await expect(direction).toHaveValue('Quietly, as an aside.');
  await panel
    .getByRole('button', { name: 'Save block annotations', exact: true })
    .click();
  await expect(panel.getByRole('alert')).toBeVisible();
  await expect(direction).toHaveValue('Quietly, as an aside.');
});

test('loading the new plan drops the text of the old one', async ({ page }) => {
  const { panel, prepare } = await annotating(page);
  await panel.getByLabel('Block delivery direction').fill('Quietly.');
  await prepare('Second');
  await panel.getByRole('button', { name: 'Load the new plan' }).click();
  await expect(panel.getByText(notice)).toHaveCount(0);
  await panel
    .getByRole('button', { name: 'Create manual draft', exact: true })
    .click();
  await expect(panel.getByLabel('Accepted spoken text')).toHaveValue(
    'Second block.'
  );
});

test('choosing the kept plan again takes the notice of a later one away', async ({
  page
}) => {
  const { panel, prepare } = await annotating(page);
  await panel.getByLabel('Block delivery direction').fill('Quietly.');
  await prepare('Second');
  await panel.getByRole('button', { name: 'Keep my text here' }).click();
  const id = page.url().match(/sessions\/([^/]+)/)![1];
  const second = (
    await (
      await page.request.get(`/api/v1/sessions/${id}/generation-plan/status`)
    ).json()
  ).selected_revision_id as string;
  await prepare('Third');
  await expect(panel.getByText(notice)).toBeVisible();
  // The second plan is chosen again elsewhere.
  await page.route(`**/generation-plan/status*`, async (route) => {
    const response = await route.fetch();
    await route.fulfill({
      response,
      json: { ...(await response.json()), selected_revision_id: second }
    });
  });
  await prepare('Fourth');
  await expect(panel.getByText(notice)).toHaveCount(0);
});

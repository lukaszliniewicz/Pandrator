import { expect, test } from '@playwright/test';

const PROJECT = '22222222-2222-4222-8222-222222222222';
const file = (number: number) => ({
  id: `file-${number}`,
  role: 'translated_srt',
  kind: 'srt',
  state: 'current',
  size_bytes: 1200,
  mime_type: 'text/plain',
  metadata_json: {},
  created_at: '2026-12-14T12:00:00Z'
});

test('the shared view keeps an open file and its list while it looks for news', async ({
  page
}) => {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();

  let files = Array.from({ length: 60 }, (_, index) => file(index + 1));
  let answer: 'files' | 'broken' | 'refused' = 'files';
  await page.route('**/api/v1/auth/status', async (route) => {
    const response = await route.fetch();
    const json = await response.json();
    json.installation = { ...json.installation, collaboration_enabled: true };
    await route.fulfill({ response, json });
  });
  await page.route(/\/api\/v1\/workspaces(\?.*)?$/, (route) =>
    route.fulfill({
      json: {
        items: [
          {
            id: 'personal',
            name: 'Personal',
            kind: 'personal',
            state: 'active',
            allowed_actions: ['manage']
          }
        ]
      }
    })
  );
  await page.route(`**/api/v1/sessions/${PROJECT}?*`, (route) =>
    route.fulfill({
      json: { id: PROJECT, name: 'Shared film', source_language: 'en' }
    })
  );
  await page.route(`**/api/v1/sessions/${PROJECT}`, (route) =>
    route.fulfill({
      json: { id: PROJECT, name: 'Shared film', source_language: 'en' }
    })
  );
  await page.route('**/translation-project?*', (route) =>
    route.fulfill({ json: { project: null } })
  );
  await page.route('**/api/v1/artifacts?*', (route) => {
    if (answer === 'broken') return route.abort('connectionrefused');
    if (answer === 'refused')
      return route.fulfill({
        status: 403,
        json: { error: { code: 'forbidden', message: 'Access ended.' } }
      });
    const from = Number(
      new URL(route.request().url()).searchParams.get('offset')
    );
    return route.fulfill({ json: { items: files.slice(from, from + 50) } });
  });
  await page.route('**/api/v1/artifacts/*/content*', (route) =>
    route.fulfill({
      contentType: 'text/plain',
      body: '1\n00:00:01,000 --> 00:00:02,000\nHello there.\n'
    })
  );
  await page.goto(`/shared/${PROJECT}`);
  const rows = page.getByRole('main').getByRole('listitem');
  await expect(rows).toHaveCount(50);

  // A file made in between moves the others down: number 50 comes twice.
  files = [file(61), ...files];
  await page.getByRole('button', { name: 'Load more files' }).click();
  await expect(rows).toHaveCount(60);

  await page.getByRole('button', { name: /^View/ }).first().click();
  const open = page.getByRole('dialog');
  await expect(open).toBeVisible();
  const comeBack = async () => {
    await page.waitForTimeout(1_100);
    const asked = page.waitForRequest('**/api/v1/artifacts?*');
    await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    await asked;
  };
  await comeBack();
  await expect(rows).toHaveCount(61);
  await expect(open).toBeVisible();

  answer = 'broken';
  const lost = page.waitForEvent('requestfailed', (request) =>
    request.url().includes('/api/v1/artifacts?')
  );
  await comeBack();
  await lost;
  await expect(
    page.getByRole('button', { name: 'Refresh', includeHidden: true })
  ).toBeEnabled();
  await expect(open).toBeVisible();
  await expect(rows).toHaveCount(61);

  answer = 'refused';
  await comeBack();
  await expect(
    page.getByText('This project is unavailable or your viewing access')
  ).toBeVisible();
  await expect(open).toBeHidden();
});

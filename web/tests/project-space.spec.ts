import { expect, test, type Page } from '@playwright/test';

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const status = await (await page.request.get('/api/v1/auth/status')).json();
  return { 'X-CSRF-Token': status.csrf_token };
}

const GB = 1024 ** 3;
const group = (kind: string, bytes: number, files: number, again = false) => ({
  kind,
  bytes,
  files,
  can_be_made_again: again
});

test('the projects page says what takes the space, and clears what can be made again', async ({
  page
}) => {
  const headers = await signIn(page);
  const stamp = Date.now();
  const add = async (name: string) => {
    const response = await page.request.post('/api/v1/sessions', {
      headers,
      data: { name, workflow_kind: 'voiceover', source_language: 'en' }
    });
    expect(response.ok(), await response.text()).toBeTruthy();
    return (await response.json()).id as string;
  };
  const film = await add(`Space film ${stamp}`);
  const talk = await add(`Space talk ${stamp}`);
  let groups = [
    group('working', 2 * GB, 2, true),
    group('joined', 0.5 * GB, 3, true),
    group('exports', GB, 1),
    group('sources', 1.5 * GB, 1)
  ];
  const space = () => ({
    bytes: groups.reduce((sum, item) => sum + item.bytes, 0),
    groups
  });
  await page.route('**/api/v1/project-sizes', (route) =>
    route.fulfill({
      json: { sizes: { [film]: space().bytes, [talk]: 1024 ** 2 } }
    })
  );
  await page.route(`**/api/v1/sessions/${film}/space`, (route) =>
    route.fulfill({ json: space() })
  );
  const cleared: string[] = [];
  await page.route(`**/api/v1/sessions/${film}/space/clear`, (route) => {
    const kind = route.request().postDataJSON().kind as string;
    cleared.push(kind);
    const freed = groups.find((item) => item.kind === kind)!.bytes;
    groups = groups.filter((item) => item.kind !== kind);
    return route.fulfill({
      json: { freed_bytes: freed, kept: 0, reason: null, space: space() }
    });
  });
  try {
    await page.goto('/sessions');
    await page.getByLabel('Search projects or languages').fill(`${stamp}`);
    const card = page.locator(`[data-project-id="${film}"]`);
    await expect(card).toContainText(' · 5.0 GB');
    // Added last, so first in the usual order.
    const cards = page.locator('[data-project-id]');
    await expect(cards.first()).toContainText('Space talk');
    await page.getByLabel('Sort', { exact: true }).selectOption('size');
    await expect(cards.first()).toContainText('Space film');

    await card.getByRole('button', { name: /^Expand artifacts/ }).click();
    await expect(
      card.getByRole('heading', { name: 'Disk space: 5.0 GB' })
    ).toBeVisible();
    await expect(
      card.getByRole('link', { name: 'Choose what to remove' })
    ).toHaveAttribute('href', `/sessions/${film}/output`);
    await page.screenshot({ path: 'test-results/project-space.png' });

    await card
      .getByRole('button', { name: 'Clear: mixed soundtracks and previews' })
      .click();
    await expect(card.getByText('2.0 GB are free again.')).toBeVisible();
    await expect(
      card.getByRole('heading', { name: 'Disk space: 3.0 GB' })
    ).toBeVisible();

    const joined = card.getByRole('button', {
      name: 'Clear: joined narration'
    });
    page.once('dialog', (dialog) => dialog.dismiss());
    await joined.click();
    expect(cleared).toEqual(['working']);
    page.once('dialog', (dialog) => dialog.accept());
    await joined.click();
    await expect(joined).toHaveCount(0);
    expect(cleared).toEqual(['working', 'joined']);
  } finally {
    for (const id of [film, talk]) {
      const record = await (
        await page.request.get(`/api/v1/sessions/${id}`)
      ).json();
      await page.request.delete(`/api/v1/sessions/${id}`, {
        headers: { ...headers, 'If-Match': `"${record.revision}"` }
      });
    }
  }
});

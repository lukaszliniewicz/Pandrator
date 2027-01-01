import { expect, test, type Page } from '@playwright/test';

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
    headers,
    async project(name: string) {
      const created = await page.request.post('/api/v1/sessions', {
        headers,
        data: {
          name,
          workflow_kind: 'audiobook',
          interface_mode: 'advanced'
        }
      });
      expect(created.ok(), await created.text()).toBeTruthy();
      return (await created.json()) as {
        id: string;
        name: string;
        revision: number;
      };
    }
  };
}

const unique = (name: string) => `${name} ${crypto.randomUUID().slice(0, 8)}`;

test('what was searched for comes back after visiting a project', async ({
  page
}) => {
  const app = await signIn(page);
  const project = await app.project(unique('Remembered'));
  await page.goto('/sessions');
  const search = page.getByLabel('Search projects or languages');
  await search.fill(project.name);
  await page.getByLabel('Sort', { exact: true }).selectOption('name');
  await expect(page).toHaveURL(/q=Remembered.*sort=name/);
  await page.getByRole('link', { name: project.name, exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/sessions/${project.id}`));
  await page.goBack();
  await expect(search).toHaveValue(project.name);
  await expect(page.getByLabel('Sort', { exact: true })).toHaveValue('name');
  // One entry for the search, not one for each letter.
  await page.goBack();
  await expect(page).not.toHaveURL(/q=/);
});

test('a project in the trash says when it goes, and its name can be read on a phone', async ({
  page
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const app = await signIn(page);
  const project = await app.project(unique('Trashed on a phone'));
  const trashed = await page.request.delete(`/api/v1/sessions/${project.id}`, {
    headers: { ...app.headers, 'If-Match': `"${project.revision}"` }
  });
  expect(trashed.ok(), await trashed.text()).toBeTruthy();
  await page.goto(`/sessions?trash=1&q=${encodeURIComponent(project.name)}`);
  const card = page.locator(`[data-project-id]`);
  await expect(card).toHaveCount(1);
  await expect(card.getByText('Kept in Trash')).toBeVisible();
  const title = await card
    .getByRole('link', { name: project.name, exact: true })
    .boundingBox();
  const remove = await card
    .getByRole('button', { name: 'Delete permanently' })
    .boundingBox();
  expect(title!.width).toBeGreaterThan(200);
  expect(remove!.y).toBeGreaterThanOrEqual(title!.y + title!.height);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth
    )
  ).toBeTruthy();
  await page.screenshot({
    path: test.info().outputPath('projects-trash-390.png'),
    fullPage: true
  });
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.screenshot({
    path: test.info().outputPath('projects-trash-1280.png')
  });
});

test('a project renamed elsewhere is renamed on the list', async ({ page }) => {
  const app = await signIn(page);
  const project = await app.project(unique('Renamed'));
  await page.goto('/sessions');
  await expect(
    page.getByRole('link', { name: project.name, exact: true })
  ).toBeVisible();
  const renamed = await page.request.patch(`/api/v1/sessions/${project.id}`, {
    headers: { ...app.headers, 'If-Match': `"${project.revision}"` },
    data: { name: `${project.name} again` }
  });
  expect(renamed.ok(), await renamed.text()).toBeTruthy();
  await expect(
    page.getByRole('link', { name: `${project.name} again`, exact: true })
  ).toBeVisible({ timeout: 20_000 });
});

test('the section menu of a project opened from a folder names the section', async ({
  page
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const app = await signIn(page);
  const project = await app.project(unique('Filed'));
  await page.goto(`/sessions/${project.id}/activity?folder=somewhere`);
  await expect(page.getByLabel('Project section', { exact: true })).toHaveValue(
    `/sessions/${project.id}/activity?folder=somewhere`
  );
});

test('a language that does not load says why and can be tried again', async ({
  page
}) => {
  const app = await signIn(page);
  const source = await app.project(unique('Unreachable source'));
  const branch = await app.project(unique('Unreachable language'));
  const family = { id: 'family', name: 'Family', source_session_id: source.id };
  const items = [
    { ...source, translation_project: { ...family, role: 'source' } },
    {
      ...branch,
      translation_project: {
        ...family,
        role: 'branch',
        target_language: 'pl'
      }
    }
  ];
  await page.route(/\/api\/v1\/sessions(?:\?[^/]*)?$/, (route) =>
    route.fulfill({ json: { items } })
  );
  await page.route('**/api/v1/events/snapshot?**', async (route) => {
    const response = await route.fetch();
    const snapshot = await response.json();
    await route.fulfill({
      response,
      json: { ...snapshot, sessions: { items } }
    });
  });
  let fail = true;
  await page.route(`**/api/v1/sessions/${source.id}`, (route) =>
    route.fulfill({ json: items[0] })
  );
  await page.route(`**/api/v1/sessions/${branch.id}`, (route) =>
    fail
      ? route.fulfill({
          status: 500,
          json: { error: { message: 'Pandrator could not read this.' } }
        })
      : route.fulfill({ json: items[1] })
  );
  await page.goto(`/sessions/${source.id}`);
  await page
    .getByRole('combobox', { name: 'Project language', exact: true })
    .selectOption(branch.id);
  const alert = page.getByRole('alert').filter({ hasText: 'could not read' });
  await expect(alert).toBeVisible();
  await expect(page.getByText('Loading language controls')).toHaveCount(0);
  fail = false;
  await alert.getByRole('button', { name: 'Try again' }).click();
  await expect(alert).toHaveCount(0);
});

test('every page names itself in the title of the tab', async ({ page }) => {
  // Twenty-five pages, each loaded anew.
  test.setTimeout(150_000);
  const app = await signIn(page);
  const name = unique('Titled');
  const project = await app.project(name);
  const pages: [string, string][] = [
    ['/', 'Pandrator'],
    ['/sessions', 'Projects · Pandrator'],
    ['/transcribe', 'Quick Transcribe · Pandrator'],
    ['/sources', 'Source library · Pandrator'],
    ['/voices', 'Voices · Pandrator'],
    ['/sounds', 'Sounds & Music · Pandrator'],
    ['/models', 'Audio models · Pandrator'],
    ['/pronunciations', 'Pronunciations · Pandrator'],
    ['/providers', 'Providers & services · Pandrator'],
    ['/rvc', 'RVC conversion · Pandrator'],
    ['/activity', 'Activity & logs · Pandrator'],
    ['/settings', 'Application settings · Pandrator'],
    ['/settings/account', 'Your account · Pandrator'],
    ['/settings/assistants', 'AI assistants · Pandrator'],
    ['/settings/users', 'Users · Pandrator'],
    ['/settings/workspaces', 'Workspaces & invitations · Pandrator'],
    ['/settings/collaboration', 'Collaboration · Pandrator'],
    [`/sessions/${project.id}`, `${name} · Overview · Pandrator`],
    [`/sessions/${project.id}/sources`, `${name} · Sources · Pandrator`],
    [`/sessions/${project.id}/text`, `${name} · Text & subtitles · Pandrator`],
    [`/sessions/${project.id}/cleaning`, `${name} · Text cleaning · Pandrator`],
    [
      `/sessions/${project.id}/speech`,
      `${name} · Speakers & delivery · Pandrator`
    ],
    [`/sessions/${project.id}/activity`, `${name} · Activity · Pandrator`],
    [`/sessions/${project.id}/languages`, `${name} · Languages · Pandrator`],
    ['/nowhere', 'Page not shown · Pandrator']
  ];
  for (const [path, title] of pages) {
    await page.goto(path);
    await expect.soft(page).toHaveTitle(title);
  }
});

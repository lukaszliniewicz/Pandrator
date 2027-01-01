import { expect, test, type Page } from '@playwright/test';

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const status = await (await page.request.get('/api/v1/auth/status')).json();
  return { 'X-CSRF-Token': status.csrf_token };
}

async function addProject(
  page: Page,
  headers: Record<string, string>,
  name: string
) {
  const response = await page.request.post('/api/v1/sessions', {
    headers,
    data: { name, workflow_kind: 'audiobook', source_language: 'en' }
  });
  expect(response.ok(), await response.text()).toBeTruthy();
  return (await response.json()).id as string;
}

test('a project that went to the trash by mistake comes back at once, also out of a search', async ({
  page
}) => {
  const headers = await signIn(page);
  const name = `Mistake ${Date.now()}`;
  const id = await addProject(page, headers, name);
  try {
    await page.goto('/sessions');
    await page.getByLabel('Search projects or languages').fill(name);
    const project = page.locator(`[data-project-id="${id}"]`);
    await project.getByRole('button', { name: 'Trash', exact: true }).click();

    await expect(project).toHaveCount(0);
    await expect(page.getByText(`“${name}” is in the trash.`)).toBeVisible();
    await expect(page.getByText('No project matches.')).toBeVisible();
    const undo = page.getByRole('button', { name: 'Undo', exact: true });
    await expect(undo).toBeFocused();
    await undo.click();

    await expect(project).toBeVisible();
    await expect(page.getByText('is in the trash.')).toHaveCount(0);
    expect(
      (await (await page.request.get(`/api/v1/sessions/${id}`)).json()).status
    ).not.toBe('trashed');
  } finally {
    const record = await (
      await page.request.get(`/api/v1/sessions/${id}`)
    ).json();
    await page.request.delete(`/api/v1/sessions/${id}`, {
      headers: { ...headers, 'If-Match': `"${record.revision}"` }
    });
  }
});

test('an empty list says what to do next', async ({ page }) => {
  await signIn(page);
  await page.route('**/api/v1/sessions?**', (route) =>
    route.fulfill({ json: { items: [], next_cursor: null } })
  );
  await page.route('**/api/v1/sessions', (route) =>
    route.fulfill({ json: { items: [], next_cursor: null } })
  );
  await page.goto('/sessions');
  await expect(page.getByText('There are no projects yet.')).toBeVisible();
  await page.getByRole('button', { name: 'Add your first project' }).click();
  await expect(page.getByRole('dialog')).toBeVisible();
  await page.keyboard.press('Escape');

  await page.getByLabel('Search projects or languages').fill('nothing');
  await expect(page.getByText('No project matches.')).toBeVisible();
  await page.getByRole('button', { name: 'Show all projects' }).click();
  await expect(page.getByLabel('Search projects or languages')).toHaveValue('');
  await expect(page.getByText('There are no projects yet.')).toBeVisible();
});

test('checking the files names those that are gone', async ({ page }) => {
  const headers = await signIn(page);
  const name = `Checked ${Date.now()}`;
  const id = await addProject(page, headers, name);
  await page.goto('/sessions');
  await page.getByLabel('Search projects or languages').fill(name);
  const check = page.getByRole('button', {
    name: `Check the files of ${name}`
  });
  await check.click();
  await expect(
    page.getByText(
      `All files of “${name}” are there, each with the size it was saved with.`
    )
  ).toBeVisible();

  await page.route('**/reindex', (route) =>
    route.fulfill({
      json: {
        session_id: id,
        reports: [
          { artifact_id: 'a', name: 'chapter-1.wav', status: 'missing' },
          { artifact_id: 'b', name: 'book.epub', status: 'changed' }
        ]
      }
    })
  );
  await check.click();
  const said = page
    .getByRole('status')
    .filter({ hasText: 'gone from the data folder' });
  await expect(said).toContainText('1 file is gone');
  await expect(said).toContainText('chapter-1.wav');
  await expect(said).toContainText('1 file is not as last saved');
});

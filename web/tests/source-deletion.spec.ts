import { expect, test, type Page } from '@playwright/test';

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const status = await (await page.request.get('/api/v1/auth/status')).json();
  return { 'X-CSRF-Token': status.csrf_token };
}

async function upload(
  page: Page,
  headers: Record<string, string>,
  name: string,
  sessionId?: string
) {
  const response = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      ...(sessionId ? { session_id: sessionId } : {}),
      purpose: 'source',
      file: {
        name,
        mimeType: 'text/plain',
        buffer: Buffer.from(`The private words of ${name}.`)
      }
    }
  });
  expect(response.ok(), await response.text()).toBeTruthy();
}

async function listed(page: Page, name: string) {
  const answer = await page.request.get(
    '/api/v1/sources?include_trashed=true&view=compact'
  );
  const items = (await answer.json()).items as { display_name: string }[];
  return items.some((item) => item.display_name === name);
}

test('a project deleted for good takes the ticked sources along', async ({
  page
}) => {
  const headers = await signIn(page);
  const stamp = Date.now();
  const created = await page.request.post('/api/v1/sessions', {
    headers,
    data: {
      name: `Interview ${stamp}`,
      workflow_kind: 'audiobook',
      source_language: 'en'
    }
  });
  const id = (await created.json()).id as string;
  const file = `interview-${stamp}.txt`;
  await upload(page, headers, file, id);

  await page.goto('/sessions');
  await page.getByLabel('Search projects or languages').fill(`${stamp}`);
  const card = page.locator(`[data-project-id="${id}"]`);
  await card.getByRole('button', { name: 'Trash', exact: true }).click();
  await page.getByLabel('Show trash').check();
  await card.getByRole('button', { name: 'Delete permanently' }).click();

  const dialog = page.getByRole('dialog', {
    name: 'Delete project permanently?'
  });
  const source = dialog.getByRole('checkbox', { name: file });
  await expect(source).not.toBeChecked();
  await source.check();
  await dialog.getByRole('button', { name: 'Delete permanently' }).click();

  await expect(dialog).toHaveCount(0);
  await expect(card).toHaveCount(0);
  expect(await listed(page, file)).toBe(false);
});

test('a source in the trash can be deleted for good', async ({ page }) => {
  const headers = await signIn(page);
  const file = `unused-${Date.now()}.txt`;
  await upload(page, headers, file);

  await page.goto('/sources');
  await page.getByLabel('Search sources').fill(file);
  const card = page.getByRole('article').filter({ hasText: file });
  await card.getByTitle('Move to trash').click();
  await expect(card).toHaveCount(0);
  await page.getByRole('switch', { name: 'Trash' }).click();
  const remove = card.getByRole('button', {
    name: `Delete ${file} permanently`
  });

  page.once('dialog', (dialog) => dialog.dismiss());
  await remove.click();
  expect(await listed(page, file)).toBe(true);

  page.once('dialog', (dialog) => dialog.accept());
  await remove.click();
  await expect(page.getByText('Source deleted.')).toBeVisible();
  await expect(card).toHaveCount(0);
  expect(await listed(page, file)).toBe(false);
});

test('the deletion dialog says that languages have to go before their source', async ({
  page
}) => {
  const headers = await signIn(page);
  const created = await page.request.post('/api/v1/sessions', {
    headers,
    data: {
      name: `Languages ${Date.now()}`,
      workflow_kind: 'voiceover',
      source_language: 'en'
    }
  });
  const record = await created.json();
  await page.request.delete(`/api/v1/sessions/${record.id}`, {
    headers: { ...headers, 'If-Match': `"${record.revision}"` }
  });
  await page.route(`**/api/v1/sessions/${record.id}/purge-preview`, (route) =>
    route.fulfill({
      json: {
        revision: 2,
        impact_token: 'a'.repeat(64),
        can_purge: false,
        blockers: [
          'delete_constraint:translation_project_branches.project_id',
          'external_reference:translation_project_branches.source_checkpoint_artifact_id',
          'language_versions:2'
        ],
        owned_file_count: 3,
        owned_bytes: 10,
        retained_shared_count: 0,
        scheduled_delete_at: null,
        own_sources: []
      }
    })
  );
  await page.goto('/sessions');
  await page.getByLabel('Show trash').check();
  await page
    .locator(`[data-project-id="${record.id}"]`)
    .getByRole('button', { name: 'Delete permanently' })
    .click();

  const dialog = page.getByRole('dialog', {
    name: 'Delete project permanently?'
  });
  await expect(dialog.getByRole('listitem')).toHaveText([
    '2 language versions of this project are still there. Delete them permanently first.'
  ]);
  await expect(
    dialog.getByRole('button', { name: 'Delete permanently' })
  ).toBeDisabled();
});

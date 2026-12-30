import { expect, test } from '@playwright/test';

test('a copy goes on when its window is closed, and is found again', async ({
  page
}) => {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const make = async (name: string) => {
    const created = await page.request.post('/api/v1/sessions', {
      headers: { 'X-CSRF-Token': auth.csrf_token },
      data: { name, workflow_kind: 'subtitles', interface_mode: 'advanced' }
    });
    expect(created.ok()).toBeTruthy();
    return created.json();
  };
  const session = await make(`Film ${crypto.randomUUID()}`);
  const finished = await make(`Film ${crypto.randomUUID()} (copy)`);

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
            name: 'My own',
            kind: 'personal',
            state: 'active',
            allowed_actions: ['read', 'edit', 'manage']
          }
        ]
      }
    })
  );
  const own = {
    workspace_id: 'personal',
    project_id: 'project-1',
    allowed_actions: ['read', 'edit']
  };
  await page.route(/\/api\/v1\/sessions(\?.*)?$/, async (route) => {
    const response = await route.fetch();
    const json = await response.json();
    json.items = json.items.map((item: object) => ({ ...item, ...own }));
    await route.fulfill({ response, json });
  });
  await page.route(
    new RegExp(`/api/v1/sessions/${session.id}(\\?.*)?$`),
    async (route) => {
      const response = await route.fetch();
      await route.fulfill({
        response,
        json: { ...(await response.json()), ...own }
      });
    }
  );

  let previews = 0;
  await page.route('**/api/v1/projects/project-1/copy-preview', (route) => {
    previews += 1;
    return route.fulfill({
      json: {
        source_project_id: 'project-1',
        destination_workspace_id: 'personal',
        name: session.name,
        ready: true,
        blockers: [],
        counts: {},
        file_count: 2,
        known_bytes: 4096,
        unknown_size_count: 0,
        active_job_count: 0,
        fingerprint: 'a'.repeat(64)
      }
    });
  });
  const copy = {
    id: 'copy-1',
    kind: 'project.copy.current',
    state: 'running',
    progress: 0.4,
    detail: 'Copying project files',
    error: null,
    result: null as object | null
  };
  let started = 0;
  await page.route('**/api/v1/projects/project-1/copy', (route) => {
    started += 1;
    return route.fulfill({ status: 202, json: copy });
  });
  await page.route('**/api/v1/project-copies/copy-1', (route) =>
    route.fulfill({ json: copy })
  );
  await page.route('**/api/v1/jobs?**', (route) =>
    route.fulfill({
      json: {
        items: started
          ? [
              {
                id: copy.id,
                kind: copy.kind,
                session_id: null,
                project: null,
                status: copy.state,
                progress: copy.progress,
                progress_detail: copy.detail,
                created_at: '2026-12-30T12:00:00+00:00'
              }
            ]
          : []
      }
    })
  );

  await page.goto(`/sessions/${session.id}`);
  const open = page.getByRole('button', { name: 'Copy to workspace' });
  await open.click();
  const dialog = page.getByRole('dialog', {
    name: 'Copy project to a workspace'
  });
  await dialog.getByRole('button', { name: 'Make copy' }).click();
  await expect(dialog.getByText('Copying project…')).toBeVisible();
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(dialog).toHaveCount(0);

  // Not an invitation to make a second one, also after the page was loaded again.
  await page.reload();
  await open.click();
  await expect(dialog.getByText('Copying project…')).toBeVisible();
  await expect(dialog.getByText('will appear in My own')).toBeVisible();
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  expect(started).toBe(1);
  expect(previews).toBe(1);

  copy.state = 'succeeded';
  copy.progress = 1;
  copy.result = {
    project_id: 'project-2',
    source_session_id: finished.id,
    translation_project_id: null,
    workspace_id: 'personal',
    name: finished.name,
    fingerprint: 'a'.repeat(64)
  };
  await open.click();
  await expect(dialog.getByText('The copy is ready in My own.')).toBeVisible();
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await open.click();
  await expect(dialog.getByRole('button', { name: 'Make copy' })).toBeEnabled();
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();

  await page.goto('/activity');
  await page.getByRole('button', { name: 'Refresh' }).click();
  await page.getByRole('button', { name: 'Open copy' }).click();
  await expect(page).toHaveURL(new RegExp(`/sessions/${finished.id}`));
});

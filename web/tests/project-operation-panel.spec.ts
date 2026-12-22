import { expect, test } from '@playwright/test';

test('a tab keeps its finished export while the server restarts and forgets a deleted one', async ({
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
      name: `Export recovery ${crypto.randomUUID()}`,
      workflow_kind: 'subtitles',
      interface_mode: 'advanced'
    }
  });
  expect(created.ok()).toBeTruthy();
  const session = await created.json();
  const branch = {
    id: 'branch-1',
    session_id: 'branch-session-1',
    name: 'German',
    workflow_kind: 'subtitles',
    target_language: 'de',
    source_checkpoint_artifact_id: 'cp-1',
    source_content_hash: 'a'.repeat(64),
    status: 'idle',
    trashed_at: null,
    translation_artifact_id: 'translation-1',
    selected_translation: null,
    translation_status: 'completed',
    active_translation_run_id: null,
    created_at: '2026-12-14T09:00:00+00:00',
    holds: []
  };
  const operation = {
    id: 'operation-1',
    project_id: 'project-1',
    action: 'export',
    export_kind: 'subtitles',
    status: 'completed',
    preview_digest: 'b'.repeat(64),
    expired: false,
    expires_at: '2026-12-14T09:30:00+00:00',
    child_job_count: 1,
    eligible_count: 0,
    children: [
      {
        branch_id: branch.id,
        session_id: branch.session_id,
        target_language: 'de',
        state: 'completed',
        eligible: false
      }
    ]
  };
  await page.route(
    `**/api/v1/sessions/${session.id}/translation-project*`,
    (route) =>
      route.fulfill({
        json: {
          project: {
            id: operation.project_id,
            name: 'Languages',
            source_session_id: session.id,
            source_session_name: session.name,
            source_language: 'en',
            checkpoint_artifact_id: 'cp-1',
            checkpoint_role: 'correction',
            checkpoint_revision_id: 'rev-1',
            checkpoint_created_at: '2026-12-14T09:00:00+00:00',
            source_content_hash: 'a'.repeat(64),
            revision: 1,
            created_at: '2026-12-14T09:00:00+00:00',
            branches: [branch]
          },
          setup: null,
          setup_state: 'none',
          setup_blocked_reason: null,
          correction_checkpoint_artifact_id: 'cp-1',
          source_checkpoint_artifact_id: 'cp-1'
        }
      })
  );
  await page.route(
    `**/api/v1/translation-projects/${operation.project_id}/operations/preview`,
    (route) => route.fulfill({ status: 201, json: operation })
  );
  let answer: 'ready' | 'updating' | 'deleted' = 'updating';
  let reads = 0;
  await page.route(
    `**/api/v1/translation-project-operations/${operation.id}`,
    (route) => {
      reads += 1;
      if (answer === 'ready') return route.fulfill({ json: operation });
      const [status, code, message] =
        answer === 'updating'
          ? ([503, 'unavailable', 'Pandrator is updating.'] as const)
          : ([404, 'not_found', 'Project operation not found.'] as const);
      return route.fulfill({ status, json: { error: { code, message } } });
    }
  );

  const collect = page.getByRole('heading', { name: 'Collect outputs' });
  await page.goto(`/sessions/${session.id}/languages`);
  await page.getByLabel('Select German').check();
  await page.getByRole('button', { name: 'Export selected' }).click();
  await expect(collect).toBeVisible();

  await page.reload();
  await expect(page.getByText('Pandrator is updating.')).toBeVisible();
  await expect(collect).toHaveCount(0);

  answer = 'ready';
  await page.reload();
  await expect(collect).toBeVisible();

  answer = 'deleted';
  reads = 0;
  await page.reload();
  await expect.poll(() => reads).toBe(1);
  await page.reload();
  await expect(page.getByLabel('Select German')).toBeVisible();
  expect(reads).toBe(1);
});

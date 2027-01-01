import { expect, test, type Page } from '@playwright/test';

async function setup(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const headers = { 'X-CSRF-Token': auth.csrf_token };
  const response = await page.request.post('/api/v1/sessions', {
    headers,
    data: {
      name: `Holds review ${crypto.randomUUID()}`,
      workflow_kind: 'subtitles',
      interface_mode: 'advanced'
    }
  });
  expect(response.ok()).toBeTruthy();
  await page.route('**/api/v1/translation-projects/*/operations', (route) =>
    route.fulfill({ json: { items: [] } })
  );
  return { session: await response.json() };
}

test('a held branch names its hold and the owner releases it with a required note', async ({
  page
}) => {
  const { session } = await setup(page);
  const branchId = 'branch-hold-1';
  const branchSessionId = 'branch-session-1';
  const hold = {
    id: 'hold-1',
    revision: 1,
    holder: 'iarf-network',
    ref: 'subtitle.track-9:de',
    label: "Gudrun's review",
    created_at: '2026-12-14T10:00:00+00:00',
    expires_at: null,
    released_at: null,
    attribution: {
      actor: { user_id: 'user-1', via: 'token', token_id: null },
      on_behalf_of: null,
      note: ''
    }
  };
  let released = false;
  const payload = () => ({
    project: {
      id: 'project-hold-1',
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
      branches: [
        {
          id: branchId,
          session_id: branchSessionId,
          name: 'German',
          workflow_kind: 'subtitles',
          target_language: 'de',
          source_checkpoint_artifact_id: 'cp-1',
          source_content_hash: 'a'.repeat(64),
          status: 'idle',
          trashed_at: null,
          translation_artifact_id: 'translation-1',
          selected_translation: {
            artifact_id: 'translation-1',
            revision_id: 'revision-1',
            revision: 1,
            content_hash: 'b'.repeat(64),
            composition_hash: null
          },
          translation_status: 'completed',
          active_translation_run_id: null,
          created_at: '2026-12-14T09:00:00+00:00',
          holds: released ? [] : [hold]
        }
      ]
    },
    setup: null,
    setup_state: 'none',
    setup_blocked_reason: null,
    correction_checkpoint_artifact_id: 'cp-1',
    source_checkpoint_artifact_id: 'cp-1'
  });
  await page.route(
    `**/api/v1/sessions/${session.id}/translation-project*`,
    (route) => route.fulfill({ json: payload() })
  );
  await page.route(
    `**/api/v1/translation-branches/${branchId}/holds/${hold.id}/release`,
    async (route) => {
      expect(route.request().postDataJSON()).toEqual({
        expected_revision: 1,
        note: 'Reviewed by the owner.'
      });
      released = true;
      await route.fulfill({
        json: {
          hold: {
            ...hold,
            revision: 2,
            released_at: '2026-12-14T11:00:00+00:00'
          }
        }
      });
    }
  );

  await page.goto(`/sessions/${session.id}/languages`);
  await expect(
    page.getByText("Held for review: Gudrun's review")
  ).toBeVisible();
  const note = page.getByLabel("Release note for Gudrun's review");
  const release = page.getByRole('button', { name: 'Release' });
  await expect(release).toBeDisabled();
  await note.fill('Reviewed by the owner.');
  await expect(release).toBeEnabled();
  await release.click();
  await expect(page.getByText("Held for review: Gudrun's review")).toHaveCount(
    0
  );
});

test('a member sees the release form only for holds they created', async ({
  page
}) => {
  const { session } = await setup(page);
  const branchId = 'branch-hold-2';
  const branchSessionId = 'branch-session-2';
  const baseHold = {
    revision: 1,
    holder: 'iarf-network',
    ref: 'subtitle.track-9:de',
    created_at: '2026-12-14T10:00:00+00:00',
    expires_at: null,
    released_at: null,
    attribution: {
      actor: { user_id: 'user-creator', via: 'token', token_id: null },
      on_behalf_of: null,
      note: ''
    }
  };
  const creatorHold = {
    ...baseHold,
    id: 'hold-creator',
    label: 'Creator review'
  };
  const otherHold = {
    ...baseHold,
    id: 'hold-other',
    label: 'Other review',
    attribution: {
      ...baseHold.attribution,
      actor: { user_id: 'user-other', via: 'token', token_id: null }
    }
  };
  await page.route('**/api/v1/auth/status', async (route) => {
    const response = await route.fetch();
    const status = await response.json();
    status.installation = {
      ...(status.installation ?? {}),
      mode: 'collaboration',
      collaboration_enabled: true
    };
    status.principal = {
      ...status.principal,
      user_id: 'user-creator',
      role: 'user'
    };
    await route.fulfill({ response, json: status });
  });
  await page.route(`**/api/v1/sessions/${session.id}`, async (route) => {
    const response = await route.fetch();
    const record = await response.json();
    record.workspace_role = 'member';
    record.allowed_actions = ['read', 'edit'];
    await route.fulfill({ response, json: record });
  });
  await page.route(/\/api\/v1\/workspaces(?:\?.*)?$/, (route) =>
    route.fulfill({
      json: {
        items: [
          {
            id: session.workspace_id ?? 'workspace-member-1',
            kind: 'personal',
            name: 'Personal',
            state: 'active',
            revision: 1,
            role: 'member',
            allowed_actions: ['read', 'edit'],
            created_at: '2026-12-14T09:00:00+00:00',
            updated_at: '2026-12-14T09:00:00+00:00'
          }
        ]
      }
    })
  );
  await page.route(
    `**/api/v1/sessions/${session.id}/translation-project*`,
    (route) =>
      route.fulfill({
        json: {
          project: {
            id: 'project-hold-2',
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
            branches: [
              {
                id: branchId,
                session_id: branchSessionId,
                name: 'German',
                workflow_kind: 'subtitles',
                target_language: 'de',
                source_checkpoint_artifact_id: 'cp-1',
                source_content_hash: 'a'.repeat(64),
                status: 'idle',
                trashed_at: null,
                translation_artifact_id: 'translation-1',
                selected_translation: {
                  artifact_id: 'translation-1',
                  revision_id: 'revision-1',
                  revision: 1,
                  content_hash: 'b'.repeat(64),
                  composition_hash: null
                },
                translation_status: 'completed',
                active_translation_run_id: null,
                created_at: '2026-12-14T09:00:00+00:00',
                holds: [creatorHold, otherHold]
              }
            ]
          },
          setup: null,
          setup_state: 'none',
          setup_blocked_reason: null,
          correction_checkpoint_artifact_id: 'cp-1',
          source_checkpoint_artifact_id: 'cp-1'
        }
      })
  );

  await page.goto(`/sessions/${session.id}/languages`);
  await expect(page.getByText('Held for review: Creator review')).toBeVisible();
  await expect(
    page.getByLabel('Release note for Creator review')
  ).toBeVisible();
  await expect(page.getByText('Held for review: Other review')).toBeVisible();
  await expect(page.getByLabel('Release note for Other review')).toHaveCount(0);
});

test('a failed release keeps its error visible after the hold reload', async ({
  page
}) => {
  const { session } = await setup(page);
  const branchId = 'branch-hold-3';
  const hold = {
    id: 'hold-failed',
    revision: 1,
    holder: 'iarf-network',
    ref: 'subtitle.track-9:de',
    label: 'Stubborn review',
    created_at: '2026-12-14T10:00:00+00:00',
    expires_at: null,
    released_at: null,
    attribution: {
      actor: { user_id: 'user-1', via: 'token', token_id: null },
      on_behalf_of: null,
      note: ''
    }
  };
  await page.route(
    `**/api/v1/sessions/${session.id}/translation-project*`,
    (route) =>
      route.fulfill({
        json: {
          project: {
            id: 'project-hold-3',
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
            branches: [
              {
                id: branchId,
                session_id: 'branch-session-3',
                name: 'German',
                workflow_kind: 'subtitles',
                target_language: 'de',
                source_checkpoint_artifact_id: 'cp-1',
                source_content_hash: 'a'.repeat(64),
                status: 'idle',
                trashed_at: null,
                translation_artifact_id: 'translation-1',
                selected_translation: {
                  artifact_id: 'translation-1',
                  revision_id: 'revision-1',
                  revision: 1,
                  content_hash: 'b'.repeat(64),
                  composition_hash: null
                },
                translation_status: 'completed',
                active_translation_run_id: null,
                created_at: '2026-12-14T09:00:00+00:00',
                holds: [hold]
              }
            ]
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
    `**/api/v1/translation-branches/${branchId}/holds/${hold.id}/release`,
    (route) =>
      route.fulfill({
        status: 409,
        json: {
          error: {
            code: 'revision_conflict',
            message: 'The review hold changed in another request.',
            details: null
          }
        }
      })
  );

  await page.goto(`/sessions/${session.id}/languages`);
  await expect(
    page.getByText('Held for review: Stubborn review')
  ).toBeVisible();
  await page.getByLabel('Release note for Stubborn review').fill('Release it.');
  await page.getByRole('button', { name: 'Release' }).click();
  await expect(page.getByRole('alert')).toContainText(
    'The review hold changed in another request.'
  );
  await expect(
    page.getByText('Held for review: Stubborn review')
  ).toBeVisible();
});

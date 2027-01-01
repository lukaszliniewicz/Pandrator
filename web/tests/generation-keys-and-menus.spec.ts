import { expect, test, type Page } from '@playwright/test';
import { silentWav } from './helpers/silent-wav';

type Options = {
  operation?: Record<string, unknown>;
  rvcFails?: boolean;
};

async function fixture(page: Page, options: Options = {}) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  const csrf = (await (await page.request.get('/api/v1/auth/status')).json())
    .csrf_token;
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': csrf },
    data: {
      name: `Keys and menus ${crypto.randomUUID()}`,
      workflow_kind: 'audiobook',
      interface_mode: 'advanced'
    }
  });
  expect(created.ok()).toBeTruthy();
  const id = (await created.json()).id as string;
  const writes: string[] = [];
  const plan = { id: 'keys-plan', read: 0, expected: [] as string[] };
  const topology: Record<string, unknown>[] = [];
  const rows = [0, 1, 2].map((ordinal) => ({
    id: `row-${ordinal}`,
    ordinal,
    revision: 1,
    node_kind: 'paragraph',
    paragraph_break_after: false,
    text: `Block ${ordinal + 1} text.`,
    optimized_text: null,
    marked: false,
    removed: false,
    status: 'completed',
    source_segment_ids: [],
    takes: [
      {
        id: `take-${ordinal}`,
        artifact_id: `keys-artifact-${ordinal}`,
        generation_run_id: null,
        kind: 'tts',
        status: 'completed',
        is_active: true,
        revision: 1,
        created_at: '2026-01-01T00:00:00Z'
      }
    ]
  }));
  await page.route(`**/api/v1/sessions/${id}/generation-runs*`, (route) =>
    route.fulfill({ json: { items: [] } })
  );
  await page.route(
    `**/api/v1/sessions/${id}/generation-segments?*`,
    (route) => {
      plan.read += 1;
      return route.fulfill({
        json: {
          items:
            plan.id === 'keys-plan'
              ? rows
              : rows.map((row) => ({ ...row, text: `${row.text} Changed.` })),
          total: rows.length,
          next_cursor: null,
          plan_revision_id: plan.id,
          parent_revision_id: options.operation ? `${plan.id}-parent` : null,
          operation_json: options.operation ?? {}
        }
      });
    }
  );
  await page.route('**/api/v1/generation-segments/**', (route) => {
    writes.push(`${route.request().method()} ${route.request().url()}`);
    return route.fulfill({ json: { ...rows[0], revision: 2 } });
  });
  await page.route(
    `**/api/v1/sessions/${id}/generation-plan/topology*`,
    (route) => {
      topology.push(route.request().postDataJSON());
      plan.expected.push(route.request().headers()['if-match']);
      return route.fulfill({
        status: 409,
        json: { error: { code: 'revision_conflict', message: 'Changed.' } }
      });
    }
  );
  await page.route('**/api/v1/artifacts/keys-artifact-*/content', (route) =>
    route.fulfill({ contentType: 'audio/wav', body: silentWav() })
  );
  await page.route('**/api/v1/rvc/models', (route) =>
    options.rvcFails
      ? route.fulfill({
          status: 500,
          json: { error: { code: 'x', message: 'The folder is gone.' } }
        })
      : route.fulfill({ json: { items: ['narrator.pth'] } })
  );
  await page.goto(`/sessions/${id}/generation`);
  await expect(page.locator('tr[data-segment-id="row-2"]')).toBeVisible();
  return { id, writes, topology, plan, csrf };
}

const row = (page: Page, ordinal: number) =>
  page.locator(`tr[data-segment-id="row-${ordinal}"]`);

async function selectRow(page: Page, ordinal: number) {
  await row(page, ordinal)
    .locator('td')
    .nth(2)
    .click({ position: { x: 2, y: 2 } });
  await expect(row(page, ordinal)).toHaveClass(/selected/);
}

test('shortcuts leave the sidebar and an open dialog alone', async ({
  page
}) => {
  const f = await fixture(page);
  await selectRow(page, 1);
  const link = page.locator('#app-navigation a[href="/sessions"]').first();
  await link.focus();
  await page.keyboard.press('Delete');
  await page.keyboard.press('ArrowDown');
  await expect(row(page, 1)).toHaveClass(/selected/);
  await page.getByRole('button', { name: 'Generate', exact: true }).click();
  const dialog = page.locator('dialog[open]').first();
  await expect(dialog).toBeVisible();
  await dialog.getByRole('button').first().focus();
  await page.keyboard.press('Delete');
  await page.keyboard.press('ArrowDown');
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(row(page, 1)).toHaveClass(/selected/);
  expect(f.writes).toEqual([]);
  // In the list the shortcut still works.
  await selectRow(page, 1);
  await page.keyboard.press('Delete');
  await expect.poll(() => f.writes.length).toBe(1);
});

test('a row menu closes with its own button', async ({ page }) => {
  await fixture(page);
  for (const name of ['Options for segment 2', 'Regenerate segment 2']) {
    const button = row(page, 1).getByRole('button', { name, exact: true });
    await button.click();
    await expect(button).toHaveAttribute('aria-expanded', 'true');
    await button.click();
    await expect(button).toHaveAttribute('aria-expanded', 'false');
    // And opens again, by pointer and by keyboard.
    await button.click();
    await expect(button).toHaveAttribute('aria-expanded', 'true');
    await page.keyboard.press('Escape');
    await expect(button).toHaveAttribute('aria-expanded', 'false');
  }
});

test('a row preview plays when it is asked for, not on return', async ({
  page
}) => {
  await fixture(page);
  await row(page, 1)
    .getByRole('button', { name: /^Play audio for segment 2/ })
    .click();
  await expect(page.locator('audio')).toHaveCount(1);
  for (const view of ['Reading view', 'Segments table']) {
    await page
      .getByRole('button', { name: 'Display options', exact: true })
      .click();
    await page.getByRole('button', { name: view, exact: true }).click();
  }
  await expect(row(page, 1)).toBeVisible();
  await expect(
    row(page, 1).getByRole('button', { name: /^Play audio for segment 2/ })
  ).toBeVisible();
  await expect(page.locator('audio')).toHaveCount(0);
});

test('the search keeps its words after another page', async ({ page }) => {
  await fixture(page);
  await page.getByRole('button', { name: 'Search and replace' }).click();
  const find = page.getByLabel('Find in generation segments');
  await find.fill('Block');
  await page.getByRole('button', { name: 'Match whole word' }).click();
  await page.locator('a[href$="/output"]').first().click();
  await expect(find).toHaveCount(0);
  await page.goBack();
  await expect(find).toHaveValue('Block');
  await expect(
    page.getByRole('button', { name: 'Match whole word' })
  ).toHaveAttribute('aria-pressed', 'true');
});

test('undo of one split is named and does not ask', async ({ page }) => {
  const f = await fixture(page, { operation: { action: 'split' } });
  await page.getByRole('button', { name: 'Undo split', exact: true }).click();
  await expect.poll(() => f.topology.at(0)?.action).toBe('restore');
});

test('undo of anything larger is named plainly and asks first', async ({
  page
}) => {
  const f = await fixture(page, { operation: { action: 'prepare' } });
  const undo = page.getByRole('button', {
    name: 'Undo change of the plan',
    exact: true
  });
  await undo.click();
  const question = page.getByRole('alertdialog', {
    name: 'Undo change of the plan?'
  });
  await question.getByRole('button', { name: 'Cancel' }).click();
  expect(f.topology).toEqual([]);
  await undo.click();
  await question.getByRole('button', { name: 'Undo change' }).click();
  await expect.poll(() => f.topology.at(0)?.action).toBe('restore');
});

test('voice conversion closes with Escape and keeps its own errors', async ({
  page
}) => {
  await fixture(page);
  await page.route('**/api/v1/sessions/*/generation-admissions', (route) =>
    route.fulfill({
      status: 422,
      json: {
        error: { code: 'validation_error', message: 'No takes to convert.' }
      }
    })
  );
  await page
    .getByRole('button', { name: 'Settings and speech services' })
    .click();
  await page.getByRole('button', { name: 'RVC conversion…' }).click();
  const dialog = page.getByRole('dialog', { name: 'RVC conversion' });
  await expect(dialog).toBeVisible();
  await dialog.getByRole('button', { name: 'Convert all' }).click();
  await expect(dialog.getByRole('alert')).toContainText('No takes to convert.');
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
});

test('a list of models that cannot be read is not an empty one', async ({
  page
}) => {
  await fixture(page, { rvcFails: true });
  await page
    .getByRole('button', { name: 'Settings and speech services' })
    .click();
  await page.getByRole('button', { name: 'RVC conversion…' }).click();
  const dialog = page.getByRole('dialog', { name: 'RVC conversion' });
  await expect(dialog).toContainText(
    'The list of RVC models could not be read'
  );
  await expect(dialog).not.toContainText('No RVC models are available');
});

test('the reading view says which text it shows', async ({ page }) => {
  await fixture(page);
  await page
    .getByRole('button', { name: 'Display options', exact: true })
    .click();
  await page.getByRole('button', { name: 'Reading view', exact: true }).click();
  const reader = page.getByTestId('generation-reading-view');
  await expect(reader).toContainText('Speech text is shown');
  await reader.getByRole('button', { name: 'Display', exact: true }).click();
  await expect(reader).toContainText('Display text is shown');
});

test('undo answers for the plan that was shown when it asked', async ({
  page
}) => {
  const f = await fixture(page, { operation: { action: 'prepare' } });
  await page
    .getByRole('button', { name: 'Undo change of the plan', exact: true })
    .click();
  const question = page.getByRole('alertdialog', {
    name: 'Undo change of the plan?'
  });
  await expect(question).toBeVisible();
  // Somebody else changes the plan while the question is open.
  f.plan.id = 'other-plan';
  const planned = await page.request.post(
    `/api/v1/sessions/${f.id}/generation-plan`,
    {
      headers: { 'X-CSRF-Token': f.csrf },
      data: { segments: [{ text: 'Another block.' }] }
    }
  );
  expect(planned.ok(), await planned.text()).toBeTruthy();
  // The page has taken the other plan over, and not only asked for it.
  await expect(page.getByText('Block 1 text. Changed.').first()).toBeAttached();
  await question.getByRole('button', { name: 'Undo change' }).click();
  await expect.poll(() => f.plan.expected.at(0)).toContain('keys-plan');
  expect(f.topology.at(0)?.target_revision_id).toBe('keys-plan-parent');
});

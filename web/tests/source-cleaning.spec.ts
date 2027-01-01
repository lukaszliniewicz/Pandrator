import { expect, test, type Page } from '@playwright/test';

async function openCleaning(page: Page) {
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
  const { id } = await (
    await page.request.post('/api/v1/sessions', {
      headers,
      data: {
        name: `Cleaning ${crypto.randomUUID()}`,
        workflow_kind: 'audiobook'
      }
    })
  ).json();
  const uploaded = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: id,
      purpose: 'source',
      file: {
        name: 'letters.txt',
        mimeType: 'text/plain',
        buffer: Buffer.from('Page 1\n\nDear Marta, the ferry left at dawn.')
      }
    }
  });
  expect(uploaded.ok(), await uploaded.text()).toBeTruthy();

  const server = {
    status: '',
    steps: [] as unknown[],
    reads: 0,
    error: null as string | null,
    refuseAccept: false
  };
  const run = () => ({
    id: 'run-1',
    job_id: 'job-1',
    kind: 'source_cleaning',
    session_id: id,
    status: server.status,
    error_message: server.error,
    created_at: new Date().toISOString()
  });
  await page.route(`**/api/v1/sessions/${id}/agent-runs**`, async (route) => {
    if (route.request().method() === 'POST') {
      server.status = 'queued';
      return route.fulfill({ status: 202, json: run() });
    }
    server.reads += 1;
    if (server.reads === 3)
      return route.fulfill({ status: 502, body: 'Bad gateway' });
    await route.fulfill({ json: { items: server.status ? [run()] : [] } });
  });
  await page.route('**/api/v1/agent-runs/run-1/steps', (route) =>
    route.fulfill({ json: { items: server.steps } })
  );
  await page.route('**/api/v1/agent-runs/run-1/accept', (route) => {
    if (server.refuseAccept)
      return route.fulfill({
        status: 409,
        json: {
          error: {
            code: 'invalid_state',
            message: 'This result is not ready to be accepted.',
            details: null,
            request_id: 'test'
          }
        }
      });
    server.status = 'accepted';
    return route.fulfill({ json: run() });
  });
  await page.goto(`/sessions/${id}/cleaning`);
  return server;
}

test('a cleaning run shows its steps and its result without touching the page', async ({
  page
}) => {
  const server = await openCleaning(page);
  await page.getByRole('button', { name: 'Try a language model' }).click();
  await expect(page.getByRole('button', { name: 'Stop' })).toBeVisible();
  server.status = 'running';
  server.steps = [
    {
      id: 'step-1',
      agent_run_id: 'run-1',
      ordinal: 1,
      phase: 'boilerplate',
      status: 'completed',
      summary: 'Removed one page number.'
    }
  ];
  // One of the requests fails on the way.
  await expect(page.getByText('Removed one page number.')).toBeVisible();
  server.status = 'completed';
  const accept = page.getByRole('button', { name: 'Accept result' });
  await expect(accept).toBeVisible();
  await expect(page.getByRole('button', { name: 'Stop' })).toHaveCount(0);

  server.refuseAccept = true;
  await accept.click();
  await expect(page.getByRole('alert')).toContainText(
    'This result is not ready to be accepted.'
  );
  server.refuseAccept = false;
  await accept.click();
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(page.getByText('Accepted', { exact: true })).toBeVisible();
});

test('the text is cleaned by the settings, and again only after a question', async ({
  page
}) => {
  await openCleaning(page);
  await expect(page).toHaveTitle(/^Cleaning .* · Text cleaning · Pandrator$/);
  const started: string[] = [];
  let job = { id: 'clean-1', status: 'failed', error_message: 'No text.' };
  await page.route('**/stages/clean_source/run', (route) => {
    started.push(route.request().postData() ?? '');
    return route.fulfill({ status: 202, json: { ...job, status: 'queued' } });
  });
  await page.route('**/api/v1/jobs/clean-*', (route) =>
    route.fulfill({ json: job })
  );
  const clean = page.getByRole('button', { name: 'Clean the text' });
  await clean.click();
  await expect(page.getByRole('alert')).toHaveText('No text.');

  // The cleaned text of the second try is there: the next one asks first.
  job = { id: 'clean-2', status: 'succeeded', error_message: '' };
  await page.route('**/api/v1/sessions/*/workflow', async (route) => {
    const response = await route.fetch();
    const workflow = await response.json();
    const stage = workflow.stages.find(
      (item: { key: string }) => item.key === 'clean_source'
    );
    stage.artifact = { id: 'text-1', role: 'clean_text', metadata_json: {} };
    await route.fulfill({ response, json: workflow });
  });
  await page.route('**/artifacts/text-1/left-out*', (route) =>
    route.fulfill({ json: { entries: [], groups: [], kept: [] } })
  );
  await clean.click();
  const again = page.getByRole('button', { name: 'Clean the text again' });
  await expect(again).toBeVisible();
  await expect(page.getByRole('alert')).toHaveCount(0);
  await again.click();
  const question = page.getByRole('alertdialog');
  await question.getByRole('button', { name: 'Cancel' }).click();
  expect(started).toEqual(['{}', '{}']);
  await again.click();
  await question.getByRole('button', { name: 'Clean again' }).click();
  await expect.poll(() => started.length).toBe(3);
  await page.unrouteAll({ behavior: 'wait' });
});

test('scanned pages that were not read offer to install what reads them', async ({
  page
}) => {
  const warning =
    'Text recognition (OCR) is not installed, so these pages were left as they are: 2. Install Text recognition in the Manager, under Local components.';
  let installed = false;
  let operation = {
    id: 'operation-1',
    state: 'running',
    progress: 0.4,
    current_task_id: 'text_recognition:stage'
  };
  const sent: unknown[] = [];
  await page.route('**/api/v1/capabilities*', async (route) => {
    const response = await route.fetch();
    const found = await response.json();
    if (installed) found.services.text_recognition = true;
    await route.fulfill({ response, json: found });
  });
  await page.route('**/api/v1/manager/**', async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith('/status'))
      return route.fulfill({
        json: {
          available: true,
          configured: true,
          status: { configuration_revision: 1, active_operation_id: null }
        }
      });
    if (path.endsWith('/plans')) {
      sent.push(route.request().postDataJSON());
      return route.fulfill({
        json: {
          id: 'plan-1',
          digest: 'digest-1',
          kind: 'install',
          tasks: [
            { id: 'stage', label: 'Fetch Text recognition', kind: 'stage' }
          ],
          warnings: [],
          confirmations: [],
          estimated_download_bytes: 270_000_000,
          estimated_disk_bytes: 630_000_000
        }
      });
    }
    if (route.request().method() === 'POST')
      sent.push(route.request().postDataJSON());
    return route.fulfill({ json: operation });
  });
  await openCleaning(page);
  await page.route('**/api/v1/sessions/*/workflow', async (route) => {
    const response = await route.fetch();
    const workflow = await response.json();
    workflow.stages.find(
      (item: { key: string }) => item.key === 'clean_source'
    ).artifact = {
      id: 'text-1',
      role: 'clean_text',
      metadata_json: { source_warnings: [warning] }
    };
    await route.fulfill({ response, json: workflow });
  });
  await page.route('**/artifacts/text-1/left-out*', (route) =>
    route.fulfill({ json: { entries: [], groups: [], kept: [] } })
  );
  await page.reload();

  await expect(page.getByText(warning)).toBeVisible();
  await page.getByRole('button', { name: 'Install text recognition' }).click();
  const dialog = page.getByRole('dialog');
  await expect(dialog).toContainText('257 MB');
  await dialog
    .getByRole('button', { name: 'Install text recognition' })
    .click();
  await expect(
    page.getByRole('button', { name: 'Installing…' })
  ).toBeDisabled();
  expect(sent).toEqual([
    { kind: 'install', desired: { text_recognition: {} } },
    {
      plan_id: 'plan-1',
      plan_digest: 'digest-1',
      accepted_confirmations: []
    }
  ]);

  // Going to another page and back does not lose the installation.
  await page.locator('a[href$="/output"]').first().click();
  await expect(page.getByText(warning)).toHaveCount(0);
  await page.goBack();
  await expect(
    page.getByRole('button', { name: 'Installing…' })
  ).toBeDisabled();

  installed = true;
  operation = { ...operation, state: 'succeeded', progress: 1 };
  await expect(
    page.getByText('Text recognition is installed. Clean the text again')
  ).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Install text recognition' })
  ).toHaveCount(0);
  await page.unrouteAll({ behavior: 'wait' });
});

test('a cleaning with a language model that fails says why', async ({
  page
}) => {
  const server = await openCleaning(page);
  server.error =
    'Configure an enabled LLM provider and select a default model before running this stage.';
  server.status = 'failed';
  await page.reload();
  const alert = page.getByRole('alert');
  await expect(alert).toContainText('select a default model');
  await expect(
    alert.getByRole('link', { name: 'Open Providers & services' })
  ).toHaveAttribute('href', '/providers');
});

test('a cleaning page that cannot be loaded says so and tries again', async ({
  page
}) => {
  let broken = true;
  await page.route('**/api/v1/sessions/*/settings/output', (route) =>
    broken ? route.fulfill({ status: 500, body: '' }) : route.fallback()
  );
  await openCleaning(page);
  await expect(
    page.getByRole('heading', { name: 'Text cleaning could not be opened' })
  ).toBeVisible();
  broken = false;
  await page.getByRole('button', { name: 'Try again' }).click();
  await expect(
    page.getByRole('heading', { name: 'Text cleaning' })
  ).toBeVisible();
});

test('a passage left out of the narration is put back with one click', async ({
  page
}) => {
  const passage = (id: string, reason: string, text: string, more = {}) => ({
    id,
    reason,
    reason_words: reason.replace('_', ' '),
    text,
    first_words: text.split(' ').slice(0, 12).join(' ') + '...',
    place: 'before Chapter 1',
    count: 1,
    ...more
  });
  const foreword = `Foreword. ${'These letters lay in a tin box for sixty years. '.repeat(8)}`;
  const texts: Record<string, ReturnType<typeof passage>[]> = {
    'text-1': [
      passage('contents', 'table_of_contents', 'Contents'),
      passage('foreword', 'publishing_details', foreword),
      passage('imprint', 'publishing_details', 'Printed in Leeds.'),
      passage('mark', 'note', 'a', { part: true, place: 'Chapter 2, page 14' })
    ]
  };
  let current = 'text-1';
  let kept: object[] = [];
  const requests: Record<string, unknown>[] = [];
  const counts = (items: { reason: string }[]) =>
    items.reduce<Record<string, number>>(
      (sum, item) => ({ ...sum, [item.reason]: (sum[item.reason] ?? 0) + 1 }),
      {}
    );
  await page.route('**/api/v1/sessions/*/workflow', async (route) => {
    const answer = await route.fetch();
    const json = await answer.json();
    for (const stage of json.stages)
      if (stage.key === 'clean_source')
        stage.artifact = {
          id: current,
          role: 'clean_text',
          version: 1,
          metadata_json: {
            left_out_counts: counts(texts[current]),
            left_out_word_share: 0.031
          }
        };
    await route.fulfill({ response: answer, json });
  });
  await page.route('**/left-out?*', (route) => {
    const url = new URL(route.request().url());
    const id = url.pathname.split('/').at(-2) ?? '';
    const reason = url.searchParams.get('reason');
    const offset = Number(url.searchParams.get('offset') ?? 0);
    const items = texts[id].filter((item) => !reason || item.reason === reason);
    return route.fulfill({
      json: {
        clean_text_artifact_id: id,
        expected_content_hash: `hash-${id}`,
        total: items.length,
        has_more: false,
        groups: Object.entries(counts(items)).map(([key, count]) => ({
          reason: key,
          label: key.replaceAll('_', ' '),
          count
        })),
        entries: items.slice(offset),
        kept
      }
    });
  });
  await page.route('**/left-out/restore', (route) => {
    // Without this the real server reads no body.
    expect(route.request().headers()['content-type']).toBe('application/json');
    const body = route.request().postDataJSON();
    requests.push(body);
    if (requests.length === 1)
      return route.fulfill({
        status: 409,
        json: {
          error: {
            code: 'revision_conflict',
            message: 'Someone else has already changed the cleaned text.'
          }
        }
      });
    if (body.take_back) {
      kept = [];
      return route.fulfill({
        json: { taken_back: body.entry_ids, clean_text_artifact_id: current }
      });
    }
    texts['text-2'] = texts['text-1'].filter((item) => item.id !== 'foreword');
    kept = [
      {
        key: 'foreword-key',
        first_words: 'Foreword. These letters lay in a tin box...',
        place: 'before Chapter 1',
        reason: 'publishing_details'
      }
    ];
    current = 'text-2';
    return route.fulfill({
      json: {
        clean_text_artifact_id: current,
        restored_count: 1,
        placements: []
      }
    });
  });

  await openCleaning(page);
  const list = page.getByRole('region', { name: 'Left out of the narration' });
  await expect(list).toContainText('4 passages, 3 % of the text');
  await list.getByText('Publishing details', { exact: true }).click();
  const item = list
    .getByRole('listitem')
    .filter({ hasText: 'These letters lay' });
  await expect(item).toContainText('before Chapter 1');
  const back = item.getByRole('button', { name: 'Read it after all' });
  await back.click();
  // Somebody was faster: the list is read again and says so.
  await expect(list.getByRole('alert')).toContainText(
    'Someone else has already changed the cleaned text.'
  );
  await back.click();
  await expect(list.getByRole('status')).toHaveText(
    'The passage is back in the text. Prepare the text again to hear it.'
  );
  expect(requests[1]).toEqual({
    entry_ids: ['foreword'],
    expected_clean_text_artifact_id: 'text-1',
    expected_content_hash: 'hash-text-1'
  });
  await expect(list).toContainText('3 passages, 3 % of the text');
  await expect(list.getByText('These letters lay')).toBeHidden();
  await expect(list.getByText('Printed in Leeds.')).toBeVisible();

  // Words inside a passage are only named.
  await list.getByText('Notes', { exact: true }).click();
  const part = list
    .getByRole('listitem')
    .filter({ hasText: 'words inside a passage' });
  await expect(part).toContainText('Chapter 2, page 14');
  await expect(part.getByRole('button')).toHaveCount(0);

  await list.getByText('Put back by you', { exact: true }).click();
  await page.screenshot({
    path: test.info().outputPath('left-out.png'),
    fullPage: true
  });
  await list.getByRole('button', { name: 'Leave out next time' }).click();
  await expect(list.getByRole('status')).toContainText(
    'The next cleaning will leave this passage out again.'
  );
  expect(requests[2]).toMatchObject({
    entry_ids: ['foreword-key'],
    take_back: true
  });
});

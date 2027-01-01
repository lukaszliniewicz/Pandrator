import { expect, test, type Page } from '@playwright/test';

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
}

const HOUR = 3_600_000;
const ago = (hours: number) =>
  new Date(Date.now() - hours * HOUR).toISOString();

const connection = {
  here: true,
  ready: true,
  reason: null,
  programs: [
    {
      id: 'claude-code',
      name: 'Claude Code',
      kind: 'command',
      text: "claude mcp add --scope user pandrator -- '/home/a reader/pandrator' mcp-stdio",
      file: null,
      after: 'Start Claude Code again.'
    },
    {
      id: 'claude-desktop',
      name: 'Claude Desktop',
      kind: 'file',
      text: '{\n  "mcpServers": {}\n}\n',
      file: '~/.config/Claude/claude_desktop_config.json',
      after: 'Quit Claude Desktop and start it again.'
    }
  ],
  remote: null,
  calls: [] as { name: string; version: string | null; at: string }[],
  folders: false
};

test('a line to copy for each program, and the first call appears by itself', async ({
  page,
  context,
  browserName
}) => {
  if (browserName === 'chromium')
    await context.grantPermissions(['clipboard-read', 'clipboard-write']);
  await signIn(page);
  let calls: typeof connection.calls = [];
  await page.route('**/api/v1/automation/assistants', (route) =>
    route.fulfill({ json: { ...connection, calls } })
  );
  await page.goto('/settings');
  await page.getByRole('link', { name: 'AI assistants' }).click();
  await expect(
    page.getByRole('heading', { name: 'AI assistants', level: 1 })
  ).toBeVisible();
  await expect(page.getByText(/^claude mcp add/)).toBeVisible();
  if (browserName === 'chromium') {
    await page
      .getByRole('button', { name: 'Copy the text for Claude Code' })
      .click();
    await expect(page.getByText('Copied')).toBeVisible();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(
      connection.programs[0].text
    );
  }
  await page
    .getByRole('button', { name: 'Claude Desktop', exact: true })
    .click();
  await expect(
    page.getByText('~/.config/Claude/claude_desktop_config.json')
  ).toBeVisible();
  await expect(page.getByText('No assistant has called yet.')).toBeVisible();

  calls = [{ name: 'claude-code', version: '2.1.358', at: ago(0) }];
  const called = page.getByRole('listitem').filter({ hasText: 'Claude Code' });
  await expect(called).toContainText('just now', { timeout: 20_000 });
  // What was chosen stays while the page asks again.
  await expect(
    page.getByRole('button', { name: 'Claude Desktop', exact: true })
  ).toHaveAttribute('aria-pressed', 'true');
});

test('from another computer the page gives the steps instead', async ({
  page
}) => {
  await signIn(page);
  await page.route('**/api/v1/automation/assistants', (route) =>
    route.fulfill({
      json: {
        ...connection,
        here: false,
        ready: false,
        programs: [],
        remote: {
          origin: 'https://pandrator.example',
          steps: ['pipx install pandrator-mcp', 'pandrator-mcp target login x']
        }
      }
    })
  );
  await page.goto('/settings/assistants');
  await expect(page.getByText('pipx install pandrator-mcp')).toBeVisible();
  await expect(page.getByText(/^claude mcp add/)).toHaveCount(0);
});

test('access is withdrawn after one question, and an assistant is listed once', async ({
  page
}) => {
  await signIn(page);
  let clients = [
    {
      id: 'client-1',
      name: 'Codex on the laptop',
      allowed_scopes: ['app.read', 'app.write'],
      created_at: ago(200),
      last_used_at: ago(3),
      expires_at: null,
      revoked_at: null
    }
  ];
  await page.route('**/api/v1/auth/automation-clients**', (route) => {
    if (route.request().method() === 'DELETE') {
      clients = [];
      return route.fulfill({ status: 204 });
    }
    return route.fulfill({ json: { items: clients } });
  });
  await page.route('**/api/v1/auth/tokens', (route) =>
    route.fulfill({
      json: {
        items: clients.map((client) => ({
          id: 'token-1',
          label: 'Codex on the laptop',
          token_prefix: 'pdr_x',
          scopes_json: client.allowed_scopes,
          client_id: client.id,
          principal_kind: 'automation_client',
          created_at: client.created_at,
          last_used_at: client.last_used_at,
          expires_at: null,
          revoked_at: null
        }))
      }
    })
  );
  await page.goto('/settings/account');
  const entry = page.getByRole('listitem').filter({ hasText: 'Codex' });
  await expect(entry).toHaveCount(1);
  await expect(entry).toContainText('May read and change projects');
  await expect(entry).toContainText('Last used 3 hours ago');
  await entry.getByRole('button', { name: /^Withdraw the access/ }).click();
  await entry.getByRole('button', { name: 'Keep' }).click();
  await expect(entry).toHaveCount(1);
  await entry.getByRole('button', { name: /^Withdraw the access/ }).click();
  await entry.getByRole('button', { name: 'Withdraw access' }).click();
  await expect(entry).toHaveCount(0);
  await expect(page.getByText(/^Nothing has access/)).toBeVisible();
});

test('a new password does not stop running work unasked', async ({ page }) => {
  await signIn(page);
  const sent: Record<string, unknown>[] = [];
  // With several accounts the change makes the page read the workspaces again.
  await page.route('**/api/v1/auth/status', async (route) => {
    const answer = await route.fetch();
    const json = await answer.json();
    json.can_change_password = true;
    json.installation = { ...json.installation, collaboration_enabled: true };
    json.principal.auth_revision += sent.some((body) => body.stop_work) ? 1 : 0;
    await route.fulfill({ response: answer, json });
  });
  let listed = 0;
  await page.route(/\/api\/v1\/workspaces(\?.*)?$/, (route) => {
    listed += 1;
    return route.fulfill({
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
    });
  });
  await page.route('**/api/v1/auth/password', (route) => {
    const body = route.request().postDataJSON() as Record<string, unknown>;
    sent.push(body);
    return body.stop_work
      ? route.fulfill({
          json: {
            authenticated: true,
            csrf_token: 'next',
            access_withdrawn: false,
            withdrawn_assistants: 0,
            withdrawn_tokens: 0,
            withdrawn_links: 0
          }
        })
      : route.fulfill({
          status: 409,
          json: {
            error: {
              code: 'work_under_way',
              message: 'Work of yours is still running or waiting.',
              details: { jobs: 2 }
            }
          }
        });
  });
  await page.goto('/settings/account');
  await page.getByLabel('Your password now').fill('pandrator-e2e');
  const chosen = 'four words nobody guesses';
  await page.getByLabel('New password', { exact: true }).fill(chosen);
  await page.getByLabel('The new password again').fill(chosen);
  await page.getByRole('button', { name: 'Change password' }).click();
  const question = page.getByRole('alert').filter({ hasText: '2 things' });
  await expect(question).toContainText('Your password is not changed yet');
  await question.getByRole('button', { name: 'Change it later' }).click();
  await expect(page.getByLabel('Your password now')).toHaveValue(
    'pandrator-e2e'
  );
  await page.getByRole('button', { name: 'Change password' }).click();
  const before = listed;
  await question
    .getByRole('button', { name: 'Stop the work and change it' })
    .click();
  await expect.poll(() => listed).toBeGreaterThan(before);
  await expect(page.getByLabel('Your password now')).toBeVisible();
  await expect(page.getByText('Your password is changed.')).toBeVisible();
  await expect(page.getByLabel('Your password now')).toHaveValue('');
  expect(sent.map((body) => body.stop_work ?? false)).toEqual([
    false,
    false,
    true
  ]);
});

test('work that an assistant left is shown in the project and can be ended', async ({
  page
}) => {
  await signIn(page);
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': auth.csrf_token },
    data: {
      name: `Left ${crypto.randomUUID()}`,
      workflow_kind: 'subtitles',
      source_language: 'en',
      target_language: 'de'
    }
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const session = await created.json();
  let items = [
    {
      kind: 'subtitles',
      id: 'run-1',
      task: 'translation',
      target_language: 'de',
      status: 'running',
      completed: 3,
      total: 12,
      created_at: ago(80),
      last_activity_at: ago(50),
      working: false,
      idle: true,
      can_end: true
    }
  ];
  let ended: unknown;
  await page.route('**/assistant-work', (route) =>
    route.fulfill({ json: { items } })
  );
  await page.route('**/api/v1/dispatch-runs/run-1/terminate', (route) => {
    ended = route.request().postDataJSON();
    items = [];
    return route.fulfill({ json: { id: 'run-1', status: 'cancelled' } });
  });
  await page.goto(`/sessions/${session.id}`);
  const left = page.getByRole('region', {
    name: 'Unfinished work of assistants'
  });
  await expect(left).toContainText('Translation into German');
  await expect(left).toContainText(
    '3 of 12 parts done. Nobody has worked on it for 2 days.'
  );
  await left.getByRole('button', { name: /^End:/ }).click();
  await expect(left).toContainText('will not be put into the project');
  await left.getByRole('button', { name: 'End this work' }).click();
  await expect(left).toHaveCount(0);
  expect(ended).toMatchObject({
    expected_status: 'running',
    action: 'cancelled'
  });
});

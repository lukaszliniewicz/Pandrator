import { expect, test, type Page } from '@playwright/test';

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
}

const provider = (id: string, label: string) => ({
  id,
  label,
  provider_key: 'openai',
  base_url: 'http://127.0.0.1:9/v1',
  enabled: true,
  options_json: { profile_id: 'custom-openai' },
  revision: 1,
  credential_configured: true,
  credential_source: 'database'
});
const model = (providerId: string, isDefault: boolean) => ({
  id: `${providerId}-model`,
  provider_id: providerId,
  model_id: `${providerId}-large`,
  is_active: true,
  is_default: isDefault,
  input_modalities: ['text'],
  output_modalities: ['text'],
  context_window_tokens: 8192,
  options_json: {},
  revision: 1
});

async function connections(page: Page, ids: string[]) {
  const state = { ids, removed: [] as string[], refuse: '' };
  const label = (id: string) => `Provider ${id}`;
  await page.route(/\/api\/v1\/providers(\?.*)?$/, (route) =>
    route.fulfill({
      json: {
        items: state.ids.map((id) => provider(id, label(id))),
        can_manage: true,
        credential_backends: ['database']
      }
    })
  );
  await page.route(/\/api\/v1\/providers\/[^/]+\/models(\?.*)?$/, (route) => {
    const id = new URL(route.request().url()).pathname.split('/').at(-2)!;
    return route.fulfill({
      json: { items: [model(id, id === state.ids[0])] }
    });
  });
  await page.route(/\/api\/v1\/providers\/[^/?]+(\?.*)?$/, (route) => {
    if (route.request().method() !== 'DELETE') return route.fallback();
    if (state.refuse) {
      const message = state.refuse;
      state.refuse = '';
      return route.fulfill({
        status: 409,
        json: { error: { code: 'conflict', message } }
      });
    }
    const url = new URL(route.request().url());
    const id = url.pathname.split('/').at(-1)!;
    state.removed.push(`${id}${url.search}`);
    state.ids = state.ids.filter((item) => item !== id);
    return route.fulfill({ status: 204 });
  });
  await signIn(page);
  return state;
}

test('the page shows that it loads, never the view of somebody who may not change it', async ({
  page
}) => {
  await connections(page, ['a']);
  let release = () => {};
  const held = new Promise<void>((resolve) => (release = resolve));
  await page.route(/\/api\/v1\/providers(\?.*)?$/, async (route) => {
    await held;
    await route.fallback();
  });
  await page.goto('/providers?tab=llm');
  await expect(
    page.getByText('Loading language model connections…')
  ).toBeVisible();
  await expect(page.getByText('Workspace managers manage')).toHaveCount(0);
  release();
  await expect(
    page.getByRole('button', { name: 'Add provider' })
  ).toBeVisible();
});

test('refreshing all of them reports each one, also those that failed', async ({
  page
}) => {
  await connections(page, ['a', 'b']);
  await page.route(
    /\/api\/v1\/providers\/[^/]+\/models\/refresh/,
    async (route) =>
      route.fulfill(
        route.request().url().includes('/a/')
          ? {
              status: 502,
              json: {
                error: { code: 'provider_error', message: 'Key refused.' }
              }
            }
          : { json: { added: ['x'], detected: ['x'], source: 'endpoint' } }
      )
  );
  await page.goto('/providers?tab=llm');
  await page.getByRole('button', { name: 'Refresh catalogues' }).click();
  await expect(page.getByRole('alert')).toHaveText('Provider a: Key refused.');
  await expect(
    page.getByText('Provider b: 1 new model from its address.')
  ).toBeVisible();
});

test('a connection that leads to another place says that it needs a key', async ({
  page
}) => {
  await connections(page, ['a']);
  const message =
    'The saved key belongs to http://127.0.0.1:1234. Enter the key for openai.';
  await page.route(/\/api\/v1\/providers\/a(\?|$)/, (route) =>
    route.fulfill({
      json: {
        ...route.request().postDataJSON(),
        id: 'a',
        credential_configured: false,
        previous_credential_retained: true,
        credential_message: message
      }
    })
  );
  await page.goto('/providers?tab=llm');
  await page.getByRole('button', { name: 'Edit Provider a' }).click();
  await page.getByRole('button', { name: 'Save provider' }).click();
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await expect(page.getByRole('alert')).toHaveText(message);
});

test('the only connection can be removed, and a refusal is shown in the question', async ({
  page
}) => {
  const state = await connections(page, ['a']);
  await page.goto('/providers?tab=llm');
  await page.getByRole('button', { name: 'Delete Provider a' }).click();
  const question = page.getByRole('alertdialog', {
    name: 'Remove Provider a?'
  });
  await expect(
    question.getByText('Projects have no language model until you choose one.')
  ).toBeVisible();
  state.refuse = 'A run is using it.';
  await question.getByRole('button', { name: 'Remove provider' }).click();
  await expect(question.getByRole('alert')).toHaveText('A run is using it.');
  await question.getByRole('button', { name: 'Remove provider' }).click();
  await expect(question).toBeHidden();
  expect(state.removed).toHaveLength(1);
  await expect(
    page.getByRole('heading', { name: 'Connect your first LLM provider' })
  ).toBeVisible();
});

test('another active model takes over when the default goes', async ({
  page
}) => {
  await connections(page, ['a', 'b']);
  await page.goto('/providers?tab=llm');
  await page.getByRole('button', { name: 'Delete Provider a' }).click();
  const question = page.getByRole('alertdialog', {
    name: 'Remove Provider a?'
  });
  await expect(question.getByLabel('New default model')).toHaveValue('b-model');
});

test('a name that is missing is asked for in the dialog', async ({ page }) => {
  await connections(page, ['a']);
  await page.goto('/providers?tab=llm');
  await page.getByRole('button', { name: 'Edit Provider a' }).click();
  const dialog = page.getByRole('dialog', { name: 'Edit Provider a' });
  await dialog.getByLabel('Display name').fill(' ');
  await dialog.getByRole('button', { name: 'Save provider' }).click();
  await expect(dialog.getByRole('alert')).toHaveText(
    'Give the connection a name.'
  );
});

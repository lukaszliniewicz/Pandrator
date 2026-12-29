import { expect, test, type Page } from '@playwright/test';

type Service = Record<string, unknown> & {
  id: string;
  settings?: Record<string, unknown>;
};
type Catalogue = {
  profiles: Service[];
  value: { provider_configs?: Service[] };
  revision: number;
};

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
}

const read = async (page: Page) =>
  (await (await page.request.get('/api/v1/services/stt')).json()) as Catalogue;

/** Saves as another page would. */
async function save(page: Page, services: Service[]) {
  const { csrf_token } = await (
    await page.request.get('/api/v1/auth/status')
  ).json();
  const response = await page.request.put('/api/v1/settings/services.stt', {
    headers: {
      'X-CSRF-Token': csrf_token,
      'If-Match': `"${(await read(page)).revision}"`
    },
    data: { value: { provider_configs: services } }
  });
  expect(response.ok(), await response.text()).toBeTruthy();
}

test('a transcription service keeps its key and what somebody else saved', async ({
  page
}) => {
  await signIn(page);
  const profile = (await read(page)).profiles.find(
    (item) => item.id === 'azure_mai_transcribe_2_5'
  )!;
  await save(page, [
    {
      id: profile.id,
      name: profile.name,
      api_base: 'https://one.cognitiveservices.azure.com',
      model: profile.model,
      settings: { ...profile.settings, stt_cloud_max_chunk_seconds: 3600 },
      credential_backend: 'environment',
      credential_reference: 'PANDRATOR_E2E_STT_KEY'
    }
  ]);
  const saved = async () => (await read(page)).value.provider_configs![0];
  expect((await saved()).secret_ref).toBe('env:PANDRATOR_E2E_STT_KEY');

  try {
    await page.goto('/providers?tab=external&service=stt');
    await page
      .getByRole('button', { name: `Edit ${String(profile.name)}` })
      .click();
    const dialog = page.getByRole('dialog', { name: String(profile.name) });
    await dialog
      .getByLabel('Base URL')
      .fill('https://two.cognitiveservices.azure.com');
    const current = await saved();
    await save(page, [
      {
        ...current,
        settings: { ...current.settings, stt_cloud_max_chunk_seconds: 1200 }
      }
    ]);
    await dialog.getByRole('button', { name: /^Save/ }).click();
    await expect(dialog.getByRole('alert')).toContainText(
      'changed somewhere else meanwhile'
    );
    await dialog.getByRole('button', { name: /^Save/ }).click();
    await expect(dialog).toBeHidden();
    const merged = await saved();
    expect(merged.api_base).toBe('https://two.cognitiveservices.azure.com');
    expect(merged.settings?.stt_cloud_max_chunk_seconds).toBe(1200);
    expect(merged.secret_ref).toBe('env:PANDRATOR_E2E_STT_KEY');

    // A reset promises that the key stays.
    await page.getByText('Services Pandrator already knows').click();
    await page.getByRole('button', { name: 'Reset', exact: true }).click();
    await page
      .getByRole('alertdialog')
      .getByRole('button', { name: /Reset/ })
      .click();
    await expect(page.getByRole('alertdialog')).toBeHidden();
    const reset = await saved();
    expect(reset.secret_ref).toBe('env:PANDRATOR_E2E_STT_KEY');
    expect(reset.api_base).toBe(profile.api_base);

    // Taking the key away takes it away.
    await page
      .getByRole('button', { name: `Edit ${String(profile.name)}` })
      .click();
    await dialog.getByText('Remove this connection').click();
    await dialog.getByRole('button', { name: /^Save/ }).click();
    await expect(dialog).toBeHidden();
    expect((await saved()).secret_ref ?? '').toBe('');
  } finally {
    await save(page, []);
  }
});

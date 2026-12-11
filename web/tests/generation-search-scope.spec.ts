import { expect, test, type Page } from '@playwright/test';

async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const closeTour = page.getByRole('button', { name: 'Close tour' });
  if (await closeTour.isVisible()) await closeTour.click();
}

async function csrf(page: Page) {
  const status = await page.request.get('/api/v1/auth/status');
  expect(status.ok()).toBeTruthy();
  return (await status.json()).csrf_token as string;
}

async function createSession(
  page: Page,
  kind: 'audiobook' | 'voiceover',
  prefix: string
) {
  const token = await csrf(page);
  const response = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': token },
    data: {
      interface_mode: 'advanced',
      name: `${prefix} ${crypto.randomUUID()}`,
      workflow_kind: kind
    }
  });
  expect(response.ok()).toBeTruthy();
  return (await response.json()).id as string;
}

async function createPlan(
  page: Page,
  sessionId: string,
  segments: Array<{ text: string }>
) {
  const token = await csrf(page);
  const response = await page.request.post(
    `/api/v1/sessions/${sessionId}/generation-plan`,
    { headers: { 'X-CSRF-Token': token }, data: { segments } }
  );
  expect(response.ok()).toBeTruthy();
}

async function setOptimizedText(
  page: Page,
  sessionId: string,
  ordinal: number,
  optimizedText: string
) {
  const token = await csrf(page);
  const listed = await page.request.get(
    `/api/v1/sessions/${sessionId}/generation-segments?limit=250`
  );
  expect(listed.ok()).toBeTruthy();
  const items = (await listed.json()).items as Array<{
    id: string;
    ordinal: number;
    revision: number;
  }>;
  const target = items.find((item) => item.ordinal === ordinal);
  expect(target).toBeTruthy();
  const patched = await page.request.patch(
    `/api/v1/sessions/${sessionId}/generation-segments`,
    {
      headers: { 'X-CSRF-Token': token },
      data: {
        updates: [
          {
            id: target!.id,
            revision: target!.revision,
            changes: { optimized_text: optimizedText }
          }
        ]
      }
    }
  );
  expect(patched.ok()).toBeTruthy();
}

async function segmentTexts(page: Page, sessionId: string) {
  const listed = await page.request.get(
    `/api/v1/sessions/${sessionId}/generation-segments?limit=250`
  );
  expect(listed.ok()).toBeTruthy();
  return (await listed.json()).items as Array<{
    ordinal: number;
    text: string;
    optimized_text: string | null;
  }>;
}

async function openDrawer(page: Page, sessionId: string) {
  await page.goto(`/sessions/${sessionId}`);
  await page.getByRole('link', { name: 'Generation', exact: true }).click();
  await expect(
    page.getByRole('button', { name: 'Search and replace' })
  ).toBeVisible();
}

test('audiobook search hides behind a toggle and keeps single-text behavior', async ({
  page
}) => {
  await signIn(page);
  const sessionId = await createSession(page, 'audiobook', 'Search toggle');
  await createPlan(page, sessionId, [
    { text: 'A cat waits.' },
    { text: 'A catfish and cat.' }
  ]);
  await openDrawer(page, sessionId);

  const toggle = page.getByRole('button', { name: 'Search and replace' });
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');
  await expect(page.getByLabel('Find in generation segments')).toBeHidden();
  await page.screenshot({ path: test.info().outputPath('default-hidden.png') });

  await toggle.click();
  await expect(toggle).toHaveAttribute('aria-expanded', 'true');
  const find = page.getByLabel('Find in generation segments');
  await expect(find).toBeVisible();
  await expect(find).toBeFocused();
  await expect(page.getByRole('radio', { name: 'Cue text' })).toHaveCount(0);
  await expect(page.getByRole('radio', { name: 'TTS text' })).toHaveCount(0);

  await find.fill('cat');
  await page.getByLabel('Replace in generation segments').fill('dog');
  await page.getByRole('button', { name: 'Match whole word' }).click();
  await expect(page.getByText('1 / 2', { exact: true })).toBeVisible();
  await replaceAndWaitForSave(page, sessionId, 'Replace all');
  // The open search lists only matching rows, so once it refreshes after the
  // replace it lists none. The fields show the new text only until then;
  // check them in the full list after closing the search.
  await expect(page.getByText('No matches')).toBeVisible();
  await expect(page.locator('tbody tr[data-segment-id]')).toHaveCount(0);
  // In speech mode the replace writes the spoken text and keeps the script.
  const saved = (await segmentTexts(page, sessionId)).sort(
    (a, b) => a.ordinal - b.ordinal
  );
  expect(saved.map((item) => item.optimized_text)).toEqual([
    'A dog waits.',
    'A catfish and dog.'
  ]);
  expect(saved.map((item) => item.text)).toEqual([
    'A cat waits.',
    'A catfish and cat.'
  ]);
  await page.screenshot({
    path: test.info().outputPath('audiobook-no-scope.png')
  });

  await toggle.click();
  await expect(find).toBeHidden();
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');
  const fields = page.locator('.speech-editing-text');
  await expect(fields).toHaveCount(2);
  await expect(fields.nth(0)).toHaveText('A dog waits.');
  await expect(fields.nth(1)).toHaveText('A catfish and dog.');
});

test('voiceover scope selector targets cue text or TTS text only', async ({
  page
}) => {
  await signIn(page);
  const sessionId = await createSession(page, 'voiceover', 'Search scope');
  await createPlan(page, sessionId, [
    { text: 'Cueword opens the scene.' },
    { text: 'A plain second cue.' }
  ]);
  await setOptimizedText(page, sessionId, 0, 'Spokenword covers the scene.');
  await openDrawer(page, sessionId);

  await page.getByRole('button', { name: 'Search and replace' }).click();
  const cueRadio = page.getByRole('radio', { name: 'Cue text' });
  const ttsRadio = page.getByRole('radio', { name: 'TTS text' });
  await expect(cueRadio).toBeVisible();
  await expect(ttsRadio).toBeVisible();
  await expect(cueRadio).toHaveAttribute('aria-checked', 'true');

  const find = page.getByLabel('Find in generation segments');
  await find.fill('spokenword');
  await expect(page.getByText('No matches')).toBeVisible();

  await ttsRadio.click();
  await expect(page.getByText('1 / 1', { exact: true })).toBeVisible();
  await page.getByLabel('Replace in generation segments').fill('VOICEWORD');
  await replaceAndWaitForSave(page, sessionId);
  await expect(page.getByText('No matches')).toBeVisible();

  let saved = await segmentTexts(page, sessionId);
  expect(saved.find((item) => item.ordinal === 0)?.optimized_text).toContain(
    'VOICEWORD'
  );
  expect(saved.find((item) => item.ordinal === 0)?.text).toBe(
    'Cueword opens the scene.'
  );

  await cueRadio.click();
  await expect(cueRadio).toHaveAttribute('aria-checked', 'true');
  await find.fill('cueword');
  await expect(page.getByText('1 / 1', { exact: true })).toBeVisible();
  await page.getByLabel('Replace in generation segments').fill('CUEWORD');
  await replaceAndWaitForSave(page, sessionId);
  await page.screenshot({
    path: test.info().outputPath('voiceover-scope-replace.png')
  });

  saved = await segmentTexts(page, sessionId);
  expect(saved.find((item) => item.ordinal === 0)?.text).toContain('CUEWORD');
  // Cue-scope replacement must preserve the explicitly authored TTS text.
  expect(saved.find((item) => item.ordinal === 0)?.optimized_text).toContain(
    'VOICEWORD'
  );
});

async function replaceAndWaitForSave(
  page: Page,
  sessionId: string,
  button = 'Replace'
) {
  // The editor updates optimistically; persisted text is safe to read only
  // after the PATCH has committed.
  const [saved] = await Promise.all([
    page.waitForResponse(
      (response) =>
        new URL(response.url()).pathname ===
          `/api/v1/sessions/${sessionId}/generation-segments` &&
        response.request().method() === 'PATCH'
    ),
    page.getByRole('button', { name: button, exact: true }).click()
  ]);
  expect(saved.ok()).toBeTruthy();
}

test('Escape closes search and lifts the list filter', async ({ page }) => {
  await signIn(page);
  const sessionId = await createSession(page, 'audiobook', 'Search escape');
  await createPlan(page, sessionId, [
    { text: 'A cat naps.' },
    { text: 'A dog runs.' },
    { text: 'A bird sings.' }
  ]);
  await openDrawer(page, sessionId);

  await page.getByRole('button', { name: 'Search and replace' }).click();
  await page.getByLabel('Find in generation segments').fill('cat');
  await expect(page.getByText('1 / 1', { exact: true })).toBeVisible();
  await expect(page.locator('tbody tr[data-segment-id]')).toHaveCount(1);

  await page.getByLabel('Find in generation segments').press('Escape');
  await expect(page.getByLabel('Find in generation segments')).toBeHidden();
  await expect(page.locator('tbody tr[data-segment-id]')).toHaveCount(3);
});

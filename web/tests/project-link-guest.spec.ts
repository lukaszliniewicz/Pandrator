import { expect, test, type Page } from '@playwright/test';
import { elsewhere, signIn } from './fixtures/language-project';
import { tinyVideo } from './helpers/tiny-video';

const SHARING = '/api/v1/admin/public-sharing';

async function setSharing(
  page: Page,
  headers: Record<string, string>,
  enabled: boolean
) {
  const { revision } = await (await page.request.get(SHARING)).json();
  const answer = await page.request.put(SHARING, {
    headers,
    data: {
      enabled,
      public_origin: enabled
        ? await page.evaluate(() => location.origin)
        : null,
      expected_revision: revision
    }
  });
  expect(answer.ok(), await answer.text()).toBeTruthy();
}

test('a guest sees the service and model of the project and cannot change them', async ({
  page,
  browser
}) => {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(
    page.getByRole('button', { name: 'Sign out', exact: true })
  ).toBeVisible();
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const headers = { 'X-CSRF-Token': auth.csrf_token };
  const before = await (await page.request.get(SHARING)).json();
  if (!before.enabled) await setSharing(page, headers, true);
  const guest = await browser.newContext();
  try {
    const created = await page.request.post('/api/v1/sessions', {
      headers,
      data: {
        interface_mode: 'advanced',
        name: `With a guest ${crypto.randomUUID()}`,
        workflow_kind: 'audiobook'
      }
    });
    expect(created.ok(), await created.text()).toBeTruthy();
    const session = await created.json();
    const made = await page.request.post(
      `/api/v1/projects/${session.project_id}/links`,
      {
        headers,
        data: {
          label: 'A guest',
          mode: 'manage_project',
          expires_in_days: 7,
          request_key: crypto.randomUUID()
        }
      }
    );
    expect(made.ok(), await made.text()).toBeTruthy();

    const theirs = await guest.newPage();
    await theirs.goto((await made.json()).url);
    await theirs.getByRole('button', { name: 'Open shared work' }).click();
    await theirs.waitForURL(new RegExp(`/sessions/${session.id}`));
    await theirs
      .getByRole('heading', { name: 'Generate audio', exact: true })
      .locator('xpath=ancestor::article')
      .getByRole('button', { name: 'Settings' })
      .click();
    const dialog = theirs.getByRole('dialog');
    await expect(
      dialog.getByText('Chosen by the owner of this project.').first()
    ).toBeVisible();
    // Both are named, also where the service is not ready on this computer.
    const service = dialog.getByRole('combobox', { name: 'TTS service' });
    await expect(service).toBeDisabled();
    await expect(service.locator('option:checked')).toHaveText(/\w/);
    const model = dialog.getByRole('combobox', { name: 'TTS model' });
    await expect(model).toBeDisabled();
    await expect(model.locator('option:checked')).toHaveText(/\w/);
    await expect(
      dialog.getByRole('link', { name: 'Manage services' })
    ).toHaveCount(0);
  } finally {
    await guest.close();
    if (!before.enabled) await setSharing(page, headers, false);
  }
});

test('a reviewer reads the original and plays the video, where the link was made so', async ({
  page,
  browser
}) => {
  const headers = await signIn(page);
  const before = await (await page.request.get(SHARING)).json();
  if (!before.enabled) await setSharing(page, headers, true);
  const guest = await browser.newContext();
  try {
    const api = elsewhere(page, headers);
    const name = `For review ${crypto.randomUUID().slice(0, 8)}`;
    const id = await api.captions(name, 'de');
    await api.recording(id, 'film.webm', tinyVideo());
    const { items } = await api.get(`/sessions/${id}/subtitles/catalog`);
    await api.post(`/sessions/${id}/subtitles/translation/review`, {
      expected_revision: 0,
      translation_of_artifact_id: items[0].artifact_id,
      segments: [
        { start_ms: 0, end_ms: 3000, text: 'Eine Quelle für alle.' },
        { start_ms: 4000, end_ms: 6000, text: 'Sie hat zwei Untertitel.' }
      ]
    });
    // The copy for browsers would take the place of the file while this runs.
    await page.route('**/video-preview', (route) => route.abort());

    await page.goto(`/sessions/${id}`);
    const links: string[] = [];
    for (const video of [true, false]) {
      await page.getByRole('button', { name: /^Share/ }).click();
      const dialog = page.getByRole('dialog', { name: 'Share and review' });
      await dialog
        .getByLabel('Recipient or purpose')
        .fill(video ? 'With everything' : 'Translation only');
      const original = dialog.getByLabel('Show the original text');
      const film = dialog.getByLabel('Let them play the video');
      await expect(original).toBeChecked();
      await expect(film).toBeVisible();
      await expect(film).not.toBeChecked();
      if (video) await film.check();
      else await original.uncheck();
      await dialog.getByRole('button', { name: 'Create link' }).click();
      links.push(await dialog.getByLabel('New sharing link').inputValue());
      await expect(
        dialog.getByRole('listitem').filter({
          hasText: video
            ? 'Translation review with the original text and the video · Expires'
            : 'Translation review · Expires'
        })
      ).toBeVisible();
      await dialog
        .getByRole('button', { name: 'Close project sharing' })
        .click();
    }

    const theirs = await guest.newPage();
    await theirs.goto(links[0]);
    await theirs.getByRole('button', { name: 'Open shared work' }).click();
    const first = theirs.getByRole('article').first();
    await expect(first).toContainText('One shared source for every language.');
    await expect(
      theirs.getByLabel('Translation passage 1', { exact: true })
    ).toHaveAccessibleDescription('One shared source for every language.');
    const player = theirs.getByLabel('Video of this translation');
    await expect
      .poll(() =>
        player.evaluate((video: HTMLVideoElement) => video.videoWidth)
      )
      .toBe(32);

    await theirs.goto(links[1]);
    await theirs.getByRole('button', { name: 'Open shared work' }).click();
    await expect(
      theirs.getByLabel('Translation passage 1', { exact: true })
    ).toHaveValue('Eine Quelle für alle.');
    await expect(theirs.getByText('One shared source')).toHaveCount(0);
    await expect(player).toHaveCount(0);
  } finally {
    await guest.close();
    if (!before.enabled) await setSharing(page, headers, false);
  }
});

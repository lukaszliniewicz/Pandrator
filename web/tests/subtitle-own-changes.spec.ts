import { expect, test, type Page } from '@playwright/test';

// With the real server: what somebody typed while another person saved first.
async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const closeTour = page.getByRole('button', { name: 'Close tour' });
  if (await closeTour.isVisible()) await closeTour.click();
}

const srt = ['Good morning.', 'The boat is late.', 'We wait here.']
  .map(
    (text, index) =>
      `${index + 1}\n00:00:0${index * 2},000 --> 00:00:0${index * 2 + 1},500\n${text}\n`
  )
  .join('\n');

test('own changes come along to a version that somebody else saved first', async ({
  page
}, info) => {
  await signIn(page);
  const { csrf_token } = await (
    await page.request.get('/api/v1/auth/status')
  ).json();
  const headers = { 'X-CSRF-Token': csrf_token };
  const created = await page.request.post('/api/v1/sessions', {
    headers,
    data: {
      name: `Two people, one text ${crypto.randomUUID()}`,
      workflow_kind: 'subtitles'
    }
  });
  const endpoint = `/api/v1/sessions/${(await created.json()).id}`;
  const upload = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: endpoint.split('/').at(-1)!,
      purpose: 'source',
      file: {
        name: 'harbour.srt',
        mimeType: 'application/x-subrip',
        buffer: Buffer.from(srt)
      }
    }
  });
  expect(upload.ok(), await upload.text()).toBeTruthy();
  const catalog = async () =>
    (await (await page.request.get(`${endpoint}/subtitles/catalog`)).json())
      .items as { artifact_id: string; revision: number }[];
  const [first] = await catalog();

  await page.goto(
    `/sessions/${endpoint.split('/').at(-1)}/text?review=${first.artifact_id}`
  );
  const review = page.getByRole('dialog', { name: 'Compare and refine' });
  const texts = review.getByLabel('Subtitle text');
  await expect(texts).toHaveCount(3);

  // A time that cannot be is named with its subtitle, and the field is entered.
  const end = review.locator('[data-review-focus="cue-1-end_ms"]');
  await end.fill('1000');
  await review.getByRole('button', { name: 'Save revision' }).click();
  const refusal = review.getByRole('alert');
  await expect(refusal).toContainText('Subtitle 2 at 0:02.0');
  await expect(end).toBeFocused();
  await expect(end).toHaveAttribute('aria-invalid', 'true');
  await end.fill('3500');
  await expect(refusal).toHaveCount(0);

  await texts.nth(1).fill('The boat is late again.');

  // Meanwhile somebody corrects the first subtitle.
  const current = await (
    await page.request.get(
      `${endpoint}/subtitles/review?artifact_id=${first.artifact_id}`
    )
  ).json();
  const other = await page.request.post(
    `${endpoint}/subtitles/transcription/review`,
    {
      headers,
      data: {
        source_artifact_id: first.artifact_id,
        expected_revision: current.columns[0].revision,
        segments: current.columns[0].segments.map(
          (
            { start_ms, end_ms, text }: Record<string, unknown>,
            index: number
          ) => ({ start_ms, end_ms, text: index ? text : 'Good evening.' })
        )
      }
    }
  );
  expect(other.ok(), await other.text()).toBeTruthy();

  await review.getByRole('button', { name: 'Save revision' }).click();
  await expect(refusal).toContainText('Somebody saved a newer version');
  await review
    .getByRole('button', {
      name: 'Load the latest and keep my changes beside it'
    })
    .click();
  await expect(texts.nth(0)).toHaveValue('Good evening.');
  await expect(texts.nth(1)).toHaveValue('The boat is late.');
  const own = review.getByRole('region', {
    name: 'One change of yours is not in this version yet'
  });
  await expect(own).toContainText('again');
  await page.screenshot({ path: info.outputPath('own-changes.png') });

  // Closing the review does not lose them.
  await review.getByRole('button', { name: 'Close subtitle review' }).click();
  await expect(review).toBeHidden();
  await page.getByRole('button', { name: 'Compare subtitles' }).first().click();
  await expect(own).toContainText('again');

  await own.getByRole('button', { name: /^Put back/ }).click();
  await expect(own).toHaveCount(0);
  await expect(texts.nth(0)).toHaveValue('Good evening.');
  await expect(texts.nth(1)).toHaveValue('The boat is late again.');
  await review.getByRole('button', { name: 'Save revision' }).click();
  await expect(
    review.getByText('Saved. Exports use this version.')
  ).toBeVisible();

  const newest = (await catalog()).reduce((best, item) =>
    item.revision > best.revision ? item : best
  );
  expect(newest.revision).toBe(first.revision + 2);
  const saved = await (
    await page.request.get(
      `${endpoint}/subtitles/review?artifact_id=${newest.artifact_id}`
    )
  ).json();
  expect(
    saved.columns[0].segments.map((item: { text: string }) => item.text)
  ).toEqual(['Good evening.', 'The boat is late again.', 'We wait here.']);
});

test('captions that are hard to read are marked, filtered and judged anew while typing', async ({
  page
}, info) => {
  await signIn(page);
  const { csrf_token } = await (
    await page.request.get('/api/v1/auth/status')
  ).json();
  const headers = { 'X-CSRF-Token': csrf_token };
  const { id } = await (
    await page.request.post('/api/v1/sessions', {
      headers,
      data: {
        name: `Hard to read ${crypto.randomUUID()}`,
        workflow_kind: 'subtitles'
      }
    })
  ).json();
  const fast =
    'The harbour master explained at some length why the ferry could not possibly leave before the fog had lifted.';
  const upload = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: id,
      purpose: 'source',
      file: {
        name: 'fog.srt',
        mimeType: 'application/x-subrip',
        buffer: Buffer.from(srt.replace('The boat is late.', fast))
      }
    }
  });
  expect(upload.ok(), await upload.text()).toBeTruthy();
  const { items } = await (
    await page.request.get(`/api/v1/sessions/${id}/subtitles/catalog`)
  ).json();
  await page.goto(`/sessions/${id}/text?review=${items[0].artifact_id}`);
  const review = page.getByRole('dialog', { name: 'Compare and refine' });
  const texts = review.getByLabel('Subtitle text');
  await expect(texts).toHaveCount(3);
  await expect(
    review.getByText(/Too fast to read: 73 characters/)
  ).toBeVisible();

  const notice = review.getByText(/1 caption is hard to read/);
  await notice.getByRole('button', { name: 'Show only these' }).click();
  await expect(texts).toHaveCount(1);
  await expect(texts).toHaveValue(fast);
  await page.screenshot({ path: info.outputPath('hard-to-read.png') });

  // Shortened, it is no longer over the limit, and the list is whole again.
  await texts.fill('No ferry in this fog.');
  await expect(review.getByText(/Too fast to read/)).toHaveCount(0);
  await expect(notice).toHaveCount(0);
  await expect(texts).toHaveCount(3);
});

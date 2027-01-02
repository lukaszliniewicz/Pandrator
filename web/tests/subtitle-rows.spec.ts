import { expect, test, type Page } from '@playwright/test';

// With the real server: what stands on the page is what an export contains.
async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const closeTour = page.getByRole('button', { name: 'Close tour' });
  if (await closeTour.isVisible()) await closeTour.click();
}

const long =
  'The harbour master explained at some length why the ferry could not possibly leave before the fog had lifted.';
const srt = ['Good morning. The boat', 'is late.', 'We wait here.', 'Again.']
  .map(
    (text, index) =>
      `${index + 1}\n00:00:${String(index * 8).padStart(2, '0')},000 --> 00:00:${String(index * 8 + 6).padStart(2, '0')},000\n${text}\n`
  )
  .join('\n');

async function openReview(page: Page) {
  await signIn(page);
  const { csrf_token } = await (
    await page.request.get('/api/v1/auth/status')
  ).json();
  const headers = { 'X-CSRF-Token': csrf_token };
  const created = await page.request.post('/api/v1/sessions', {
    headers,
    data: {
      name: `Rows as they are ${crypto.randomUUID()}`,
      workflow_kind: 'subtitles'
    }
  });
  const id = (await created.json()).id as string;
  const endpoint = `/api/v1/sessions/${id}`;
  const upload = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: id,
      purpose: 'source',
      file: {
        name: 'harbour.srt',
        mimeType: 'application/x-subrip',
        buffer: Buffer.from(srt)
      }
    }
  });
  expect(upload.ok(), await upload.text()).toBeTruthy();
  const newest = async () => {
    const { items } = await (
      await page.request.get(`${endpoint}/subtitles/catalog`)
    ).json();
    const { artifact_id } = items.reduce(
      (best: { revision: number }, item: { revision: number }) =>
        item.revision > best.revision ? item : best
    );
    const { columns } = await (
      await page.request.get(
        `${endpoint}/subtitles/review?artifact_id=${artifact_id}`
      )
    ).json();
    return columns[0] as {
      artifact_id: string;
      captions_exact: boolean;
      segments: { text: string; start_ms: number; end_ms: number }[];
    };
  };
  const first = await newest();
  await page.goto(`/sessions/${id}/text?review=${first.artifact_id}`);
  const review = page.getByRole('dialog', { name: 'Compare and refine' });
  return { newest, review };
}

test('a subtitle is divided at the times of its words where the recording has them', async ({
  page
}) => {
  const place = (after_word: number, left_end_ms: number) => ({
    id: `sb-${after_word}`,
    after_word,
    left_end_ms,
    right_start_ms: left_end_ms + 100
  });
  await page.route('**/subtitles/split-boundaries', (route) =>
    route.fulfill({
      json: {
        status: 'available',
        reason: null,
        next_offset: null,
        boundaries: [place(1, 16500), place(2, 19000)]
      }
    })
  );
  const { review } = await openReview(page);
  await review
    .getByRole('button', { name: 'Split', exact: true })
    .nth(2)
    .click();
  const where = review.getByLabel('Where to divide it');
  await expect(where.locator('option', { hasText: '|' })).toContainText([
    'We | wait here. · 16.50s',
    'We wait | here. · 19.00s'
  ]);
  await where.selectOption({ index: 2 });
  await review.getByRole('button', { name: 'Apply split' }).click();
  const field = (name: string) =>
    review.locator(`[data-review-focus="cue-${name}"]`);
  await expect(field('2-end_ms')).toHaveValue('19000');
  await expect(field('3-start_ms')).toHaveValue('19100');
});

test('what is written while the places to divide are open is not lost', async ({
  page
}) => {
  const { review } = await openReview(page);
  const texts = review.getByLabel('Subtitle text');
  await review
    .getByRole('button', { name: 'Split', exact: true })
    .first()
    .click();
  const where = review.getByLabel('Where to divide it');
  await where.selectOption({ index: 1 });
  await expect(
    review.getByRole('button', { name: 'Apply split' })
  ).toBeVisible();
  await texts.first().fill('Good morning, dear listeners.');
  await expect(review.getByRole('button', { name: 'Apply split' })).toHaveCount(
    0
  );
  await where.selectOption(
    (await where
      .locator('option', { hasText: 'Good morning, | dear listeners.' })
      .getAttribute('value'))!
  );
  await review.getByRole('button', { name: 'Apply split' }).click();
  await expect(texts.first()).toHaveValue('Good morning,');
  await expect(texts.nth(1)).toHaveValue('dear listeners.');
});

test('any subtitle can be divided, joined and broken into lines, and is saved like that', async ({
  page
}, info) => {
  const { newest, review } = await openReview(page);
  const texts = review.getByLabel('Subtitle text');
  await expect(texts).toHaveCount(4);

  // Divide the first one after the sentence, join the rest of it with the next.
  await review
    .getByRole('button', { name: 'Split', exact: true })
    .first()
    .click();
  const place = review.getByLabel('Where to divide it');
  await place.selectOption(
    (await place
      .locator('option', { hasText: 'Good morning. | The boat' })
      .getAttribute('value'))!
  );
  await expect(review.getByLabel('Second part', { exact: true })).toHaveValue(
    'The boat'
  );
  await review.getByRole('button', { name: 'Apply split' }).click();
  await expect(texts).toHaveCount(5);
  await review.getByRole('button', { name: 'Merge next' }).nth(1).click();
  await expect(texts).toHaveCount(4);
  await expect(texts.nth(1)).toHaveValue('The boat is late.');

  await texts.nth(2).fill('We\nwait here.');
  await texts.nth(3).fill(long);
  const end = review.locator('[data-review-focus="cue-2-end_ms"]');
  await end.fill('21500');
  await page.screenshot({ path: info.outputPath('rows.png') });
  await review.getByRole('button', { name: 'Save revision' }).click();
  await expect(
    review.getByText('Saved. Exports use this version.')
  ).toBeVisible();

  const saved = await newest();
  expect(saved.captions_exact).toBe(true);
  const [one, two, three, four] = saved.segments;
  expect([one.text, two.text, three.text]).toEqual([
    'Good morning.',
    'The boat is late.',
    'We\nwait here.'
  ]);
  expect(one.end_ms).toBe(two.start_ms);
  expect([two.end_ms, three.end_ms]).toEqual([14000, 21500]);
  expect(four.text.split('\n')).toHaveLength(2);
  expect(four.text.replace('\n', ' ')).toBe(long);

  // The way back: the program divides the text again, and says what goes.
  await review.getByRole('button', { name: /^Tools/ }).click();
  await review.getByRole('button', { name: 'Lay out again…' }).click();
  const question = page.getByRole('alertdialog', {
    name: 'Lay out all subtitles again?'
  });
  // The first answer is lost on its way; asked again, it is not done twice.
  const keys: string[] = [];
  await page.route('**/subtitles/*/layout', async (route) => {
    keys.push(route.request().headers()['idempotency-key']);
    if (keys.length > 1) return route.continue();
    await route.fetch();
    await route.abort();
  });
  const layOut = question.getByRole('button', { name: 'Lay out again' });
  await layOut.click();
  await expect.poll(() => keys.length).toBe(1);
  await expect(layOut).toBeEnabled();
  await layOut.click();
  await expect(question).toHaveCount(0);
  await expect(
    review.getByRole('button', { name: 'Lay out again…' })
  ).toHaveCount(0);
  expect(keys).toHaveLength(2);
  expect(keys[1]).toBe(keys[0]);
  const again = await newest();
  expect(again.captions_exact).toBe(false);
  expect(again.segments.map((item) => item.text.replace('\n', ' '))).toContain(
    'We wait here.'
  );
});

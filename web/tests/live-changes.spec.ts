import {
  expect,
  test,
  type BrowserContext,
  type Locator,
  type Page
} from '@playwright/test';
import { showGenerationTextLayer } from './fixtures/generation-editing';

declare global {
  interface Window {
    __streamsOfTab?: EventSource[];
  }
}

test.beforeEach(async ({ context }) => {
  await context.addInitScript(() => {
    const Original = window.EventSource;
    window.__streamsOfTab = [];
    window.EventSource = class extends Original {
      constructor(url: string | URL, options?: EventSourceInit) {
        super(url, options);
        window.__streamsOfTab!.push(this);
      }
    };
  });
});

/** An audiobook of a few blocks, and the requests of somebody who is no tab. */
async function audiobook(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const closeTour = page.getByRole('button', { name: 'Close tour' });
  if (await closeTour.isVisible()) await closeTour.click();
  const { csrf_token } = await (
    await page.request.get('/api/v1/auth/status')
  ).json();
  const headers = { 'X-CSRF-Token': csrf_token };
  const name = `Heard elsewhere ${crypto.randomUUID().slice(0, 8)}`;
  const created = await page.request.post('/api/v1/sessions', {
    headers,
    data: {
      name,
      workflow_kind: 'audiobook',
      source_language: 'en',
      interface_mode: 'advanced'
    }
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const { id } = await created.json();
  const planned = await page.request.post(
    `/api/v1/sessions/${id}/generation-plan`,
    {
      headers,
      data: {
        segments: [1, 2, 3].map((number) => ({ text: `Block ${number}.` }))
      }
    }
  );
  expect(planned.ok(), await planned.text()).toBeTruthy();
  return {
    id,
    name,
    headers,
    async edit(ordinal: number, text: string) {
      const { items } = await (
        await page.request.get(`/api/v1/sessions/${id}/generation-segments`)
      ).json();
      const block = items[ordinal - 1];
      const edited = await page.request.patch(
        `/api/v1/generation-segments/${block.id}`,
        {
          headers: { ...headers, 'If-Match': `"${block.revision}"` },
          data: { text }
        }
      );
      expect(edited.ok(), await edited.text()).toBeTruthy();
    },
    async rename(value: string, project = id) {
      const session = await (
        await page.request.get(`/api/v1/sessions/${project}`)
      ).json();
      const renamed = await page.request.patch(`/api/v1/sessions/${project}`, {
        headers: { ...headers, 'If-Match': `"${session.revision}"` },
        data: { name: value }
      });
      expect(renamed.ok(), await renamed.text()).toBeTruthy();
    }
  };
}

/** How many tabs hold a stream; between two answers a stream is still held. */
async function streams(context: BrowserContext) {
  const open = await Promise.all(
    context
      .pages()
      .map((page) =>
        page.evaluate(
          () =>
            (window.__streamsOfTab ?? []).filter(
              (stream) => stream.readyState !== EventSource.CLOSED
            ).length
        )
      )
  );
  return open.reduce((sum, count) => sum + count, 0);
}

test('an edit made elsewhere shows in every tab and leaves half-written text alone', async ({
  page,
  context
}) => {
  const book = await audiobook(page);
  const second = await context.newPage();
  for (const tab of [page, second]) {
    await tab.goto(`/sessions/${book.id}/generation?mode=editing`);
    await showGenerationTextLayer(tab, 'display');
  }
  await expect.poll(() => streams(context)).toBe(1);
  await page.getByLabel(/^(Subtitle text|Text) for segment 2$/).dblclick();
  const field = page.getByLabel('Script text for segment 2', { exact: true });
  await field.fill('Half of a sentence that');

  await book.edit(1, 'Changed by an assistant.');
  await Promise.all(
    [page, second].map((tab) =>
      expect(tab.getByText('Changed by an assistant.')).toBeVisible({
        timeout: 3_000
      })
    )
  );
  await expect(field).toHaveValue('Half of a sentence that');
  await expect(field).toBeFocused();

  // What this tab writes reaches the other one, and stays as it was typed here.
  await field.fill('Half of a sentence that has an end.');
  await field.blur();
  await expect(
    second.getByText('Half of a sentence that has an end.')
  ).toBeVisible({ timeout: 5_000 });
  await expect(page.getByRole('alert')).toHaveCount(0);
});

test('eight tabs share one stream, and go on without the tab that had it', async ({
  page,
  context
}) => {
  test.setTimeout(120_000);
  const book = await audiobook(page);
  await page.goto('/');
  while (context.pages().length < 8) {
    const tab = await context.newPage();
    await tab.goto('/');
  }
  const shows = (text: string) =>
    Promise.all(
      context
        .pages()
        .map((tab) => expect(named(tab, text)).toBeVisible({ timeout: 10_000 }))
    );
  const named = (tab: Page, text: string): Locator =>
    tab.getByText(text, { exact: true }).first();
  await shows(book.name);
  await expect.poll(() => streams(context)).toBe(1);
  await book.rename(`${book.name}, second edition`);
  await shows(`${book.name}, second edition`);
  expect(await streams(context)).toBe(1);

  // The tab that was opened last has the stream.
  await context.pages().at(-1)!.close();
  await expect.poll(() => streams(context)).toBe(1);
  await book.rename(`${book.name}, third edition`);
  await shows(`${book.name}, third edition`);

  await page.getByRole('button', { name: 'Sign out' }).click();
  for (const tab of context.pages())
    await expect(tab.getByLabel('Owner password')).toBeVisible({
      timeout: 10_000
    });
  expect(await streams(context)).toBe(0);
});

test('a cast changed by an assistant appears, and leaves a draft of it alone', async ({
  page
}) => {
  const book = await audiobook(page);
  const path = `/api/v1/sessions/${book.id}/generation-controls`;
  const cast = async (name: string) => {
    const { revision } = await (await page.request.get(path)).json();
    const saved = await page.request.put(path, {
      headers: { ...book.headers, 'Idempotency-Key': crypto.randomUUID() },
      data: {
        expected_revision: revision,
        characters: [{ id: 'c-one', display_name: name }],
        cast: {}
      }
    });
    expect(saved.ok(), await saved.text()).toBeTruthy();
  };
  await page.goto(`/sessions/${book.id}`);
  const card = page.getByRole('region', { name: 'Voices', exact: true });
  await card.getByRole('radio', { name: /Multiple voices/ }).check();
  await expect(card.getByTestId('cast-summary')).toContainText('0 characters');

  await cast('Alice');
  const names = card.getByLabel('Speaker name', { exact: true });
  await expect(names).toHaveValue('Alice', { timeout: 5_000 });

  await names.fill('Alice, halfway');
  await cast('Alicia');
  await expect(card.getByTestId('cast-message')).toContainText(
    'The saved cast changed elsewhere.',
    { timeout: 5_000 }
  );
  await expect(names).toHaveValue('Alice, halfway');
  await expect(names).toBeFocused();
  await card.getByRole('button', { name: 'Discard cast changes' }).click();
  await expect(names).toHaveValue('Alicia');
  await expect(card.getByTestId('cast-message')).toHaveCount(0);
});

test('the list of projects shows what happens to them elsewhere', async ({
  page
}) => {
  const book = await audiobook(page);
  await page.goto('/sessions');
  await expect(
    page.getByText(book.name, { exact: true }).first()
  ).toBeVisible();
  await book.rename(`${book.name}, renamed`);
  await expect(
    page.getByText(`${book.name}, renamed`, { exact: true }).first()
  ).toBeVisible({ timeout: 5_000 });
  const made = await page.request.post('/api/v1/sessions', {
    headers: book.headers,
    data: {
      name: `${book.name}, the sequel`,
      workflow_kind: 'audiobook',
      source_language: 'en'
    }
  });
  expect(made.ok(), await made.text()).toBeTruthy();
  await expect(
    page.getByText(`${book.name}, the sequel`, { exact: true }).first()
  ).toBeVisible({ timeout: 5_000 });
});

test('work that an assistant begins appears on the open project, and ends there', async ({
  page
}) => {
  const { headers, rename } = await audiobook(page);
  const created = await page.request.post('/api/v1/sessions', {
    headers,
    data: {
      name: `Corrected elsewhere ${crypto.randomUUID().slice(0, 8)}`,
      workflow_kind: 'subtitles',
      source_language: 'en'
    }
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const { id } = await created.json();
  const uploaded = await page.request.post('/api/v1/uploads', {
    headers,
    multipart: {
      session_id: id,
      file: {
        name: 'talk.srt',
        mimeType: 'application/x-subrip',
        buffer: Buffer.from(
          '1\n00:00:00,000 --> 00:00:03,000\nA sentence to corect.\n'
        )
      }
    }
  });
  expect(uploaded.ok(), await uploaded.text()).toBeTruthy();
  const adopted = await page.request.post(
    `/api/v1/sessions/${id}/sources/adopt-subtitles`,
    {
      headers,
      data: {
        source_asset_id: (await uploaded.json()).source_asset_id,
        role: 'primary'
      }
    }
  );
  expect(adopted.ok(), await adopted.text()).toBeTruthy();

  await page.goto(`/sessions/${id}`);
  await expect(page.getByRole('heading', { level: 1 })).toBeVisible();
  const work = page.getByRole('region', {
    name: 'Unfinished work of assistants'
  });
  await expect(work).toHaveCount(0);
  const begun = await page.request.post(
    `/api/v1/sessions/${id}/dispatch-runs`,
    { headers, data: { kind: 'correction' } }
  );
  expect(begun.ok(), await begun.text()).toBeTruthy();
  await expect(work).toContainText('0 of 1', { timeout: 5_000 });

  await work.getByRole('button', { name: /^End:/ }).click();
  // The question stays open while the page reads the project again.
  await rename('Renamed meanwhile', id);
  await expect(page.getByRole('heading', { level: 1 })).toContainText(
    'Renamed meanwhile',
    { timeout: 5_000 }
  );
  await work.getByRole('button', { name: 'End this work' }).click();
  await expect(work).toHaveCount(0);
  const { items } = await (
    await page.request.get(`/api/v1/sessions/${id}/dispatch-runs`)
  ).json();
  expect(items[0].status).toBe('cancelled');
});

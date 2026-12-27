import { expect, test, type Page } from '@playwright/test';
import { showGenerationTextLayer } from './fixtures/generation-editing';
import { openGeneration } from './fixtures/generation-rows';

const projects = (page: Page) =>
  page
    .locator('#app-navigation')
    .getByRole('link', { name: 'Projects', exact: true });

test.afterEach(async ({ page }) => {
  await page.unrouteAll({ behavior: 'ignoreErrors' });
});

test('a mark can be taken off again after another recording was chosen', async ({
  page
}) => {
  const server = await openGeneration(page, 5);
  const mark = page.getByLabel('Mark segment 3', { exact: true });
  await mark.check();
  await expect.poll(() => server.rows[2].marked).toBe(true);
  await page
    .getByLabel('Recording for segment 3', { exact: true })
    .selectOption('t2-2');
  await expect.poll(() => server.rows[2].revision).toBe(3);
  await mark.uncheck();
  await expect.poll(() => server.rows[2].marked).toBe(false);
  await expect(page.getByRole('alert')).toHaveCount(0);
  expect(server.writes.map((item) => item.revision)).toEqual([1, 2, 3]);
});

test('a refused edit names its segment and can be tried again or dropped', async ({
  page
}, info) => {
  const server = await openGeneration(page, 5);
  await showGenerationTextLayer(page, 'display');
  const mark = page.getByLabel('Mark segment 4', { exact: true });
  server.refuse = true;
  await mark.check();
  const notice = page
    .getByRole('alert')
    .filter({ hasText: 'Segment 4 was not saved.' });
  await expect(notice).toBeVisible();
  await expect(page.getByRole('alert')).toHaveCount(1);
  await page.screenshot({ path: info.outputPath('refused.png') });
  // A second refusal says the same, and it still says it.
  await notice.getByRole('button', { name: 'Try again' }).click();
  await expect.poll(() => server.writes.length).toBe(2);
  await expect(notice).toContainText('changed in another client');

  // The old text must not be recorded while the edit hangs in the air.
  await page.getByRole('button', { name: 'Generate', exact: true }).click();
  await expect(page.getByTestId('generation-start-dialog')).toHaveCount(0);

  // Another client raised the revision; the next try reads the row first.
  server.refuse = false;
  server.rows[3].revision = 9;
  await notice.getByRole('button', { name: 'Try again' }).click();
  await expect(notice).toHaveCount(0);
  expect(server.rows[3].marked).toBe(true);

  server.refuse = true;
  await mark.uncheck();
  await expect(notice).toBeVisible();
  await notice.getByRole('button', { name: 'Discard my change' }).click();
  await expect(notice).toHaveCount(0);
  await expect(mark).toBeChecked();
  await page.getByRole('button', { name: 'Generate', exact: true }).click();
  await expect(page.getByTestId('generation-start-dialog')).toBeVisible();
});

test('a refused edit does not silently replace a newer one', async ({
  page
}) => {
  const server = await openGeneration(page, 5);
  await showGenerationTextLayer(page, 'display');
  await page.getByLabel(/^(Subtitle text|Text) for segment 4$/).dblclick();
  const field = page.getByLabel('Script text for segment 4', { exact: true });
  server.refuse = true;
  await field.fill('My words.');
  await field.blur();
  const notice = page
    .getByRole('alert')
    .filter({ hasText: 'Segment 4 was not saved.' });
  await expect(notice).toBeVisible();

  server.refuse = false;
  server.rows[3].revision = 9;
  server.rows[3].text = 'Their words.';
  const again = notice.getByRole('button', { name: 'Try again' });
  await again.click();
  await expect(notice).toContainText('It now reads “Their words.”');
  expect(server.rows[3].text).toBe('Their words.');
  await again.click();
  await expect(notice).toHaveCount(0);
  expect(server.rows[3].text).toBe('My words.');
});

test('leaving with a refused edit asks once', async ({ page }) => {
  const server = await openGeneration(page, 5);
  server.refuse = true;
  await page.getByLabel('Mark segment 4', { exact: true }).check();
  await expect(page.getByRole('alert')).toContainText('Segment 4');
  const question = page.getByRole('alertdialog', {
    name: 'Leave without your change?'
  });
  await projects(page).click();
  await question.getByRole('button', { name: 'Stay here' }).click();
  await expect(page).toHaveURL(/\/generation$/);
  await projects(page).click();
  await question.getByRole('button', { name: 'Leave without it' }).click();
  await expect(page).toHaveURL(/\/sessions$/);
});

test('an emptied script text goes back to the stored one', async ({ page }) => {
  const server = await openGeneration(page, 5);
  await showGenerationTextLayer(page, 'display');
  await page.getByLabel(/^(Subtitle text|Text) for segment 2$/).dblclick();
  const field = page.getByLabel('Script text for segment 2', { exact: true });
  await field.fill('');
  await field.blur();
  await expect(field).toHaveValue('Block 2 text.');
  await expect(page.getByRole('alert')).toContainText(
    'Segment 2 cannot be empty. Remove it instead.'
  );
  expect(server.writes).toHaveLength(0);
});

test('Regenerate marked covers the whole plan', async ({ page }) => {
  await openGeneration(page, 300, {
    row: (n) => (n % 15 === 0 ? { marked: true } : {})
  });
  const admissions: Record<string, unknown>[] = [];
  await page.route('**/generation-admissions', async (route) => {
    admissions.push(route.request().postDataJSON());
    await route.fulfill({
      status: 422,
      json: { error: { code: 'stop', message: 'Enough for this test.' } }
    });
  });
  await page.getByRole('button', { name: 'Regeneration options' }).click();
  await page
    .getByRole('button', { name: 'Regenerate marked (20)', exact: true })
    .click();
  await expect.poll(() => admissions.length).toBe(1);
  expect(admissions[0].segment_ids).toEqual(
    Array.from({ length: 20 }, (_, n) => `s${n * 15}`)
  );
});

const XML = '<segment id="s2"><ins>Calm and slow.</ins>Block 3 text.</segment>';

/** The routes that the speech editor of segment 3 reads and writes. */
async function speechRoutes(page: Page, id: string, sent: unknown[] = []) {
  const preview = {
    revision_id: 'plan-a',
    segment_id: 's2',
    source: 'current_plan',
    text: 'Block 3 text.',
    service: 'x',
    model: 'm',
    casting_enabled: false,
    performance_enabled: true,
    spans: [],
    parts: [
      {
        start: 0,
        end: 13,
        delivery: { instruction: 'Calm and slow.' },
        voice: 'v',
        instructions: '',
        report: []
      }
    ],
    events: []
  };
  await page.route(`**/sessions/${id}/generation-controls`, (route) =>
    route.fulfill({
      json: {
        revision: 1,
        characters: [],
        cast: {
          narrator: {},
          characters: {},
          categories: {},
          source_speakers: {}
        }
      }
    })
  );
  await page.route(
    `**/sessions/${id}/speech-plan/selection-context`,
    (route) => {
      const { start, end } = route.request().postDataJSON();
      return route.fulfill({
        json: {
          revision_id: 'plan-a',
          segment_id: 's2',
          segment_revision: 1,
          selection: { start, end, text: 'Block 3 text.' },
          service: 'x',
          model: 'm',
          editable: true,
          locked: false,
          edit_blocked_reason: null,
          speech_xml: XML,
          current: {
            speaker: 'narrator',
            character_id: null,
            voice: null,
            voice_category: null,
            delivery: { instruction: 'Calm and slow.' },
            mixed_fields: []
          },
          inherited: { general_direction: '', characters: [] },
          current_flags: {
            casting_enabled: false,
            performance_enabled: true,
            allow_vocalizations: true
          },
          capabilities: { instructions: 'native' },
          preview,
          markup_reference: {
            element_tags: [],
            element_attributes: {},
            control_tags: {},
            delivery_schema: { properties: {} },
            vocal_event_schema: { properties: {} },
            limits: {}
          }
        }
      });
    }
  );
  await page.route(
    `**/sessions/${id}/speech-plan/selection-preview`,
    (route) => {
      sent.push(route.request().postDataJSON());
      return route.fulfill({
        json: { preview_revision: 'a'.repeat(64), locked: false, preview }
      });
    }
  );
  await page.route(`**/sessions/${id}/speech-plan/preview`, (route) =>
    route.fulfill({ json: preview })
  );
}

const speechRow = (n: number) =>
  n === 2
    ? { speech_plan: { speech_xml: XML }, speech_annotation_xml: XML }
    : {};

test('search and a filter ask before they take a speech draft away', async ({
  page
}) => {
  await openGeneration(page, 5, {
    row: speechRow,
    routes: (id) => speechRoutes(page, id)
  });
  await page
    .locator('tr[data-segment-id="s2"] button[data-speech-xml]')
    .first()
    .click();
  const draft = page.locator('textarea[data-speech-xml]');
  const text = XML.replace('Block', 'Bright block');
  await draft.fill(text);
  const question = page.getByRole('dialog', {
    name: 'Keep your speech changes?'
  });

  await draft.press('Control+k');
  await expect(question).toBeVisible();
  await question.getByRole('button', { name: 'Keep editing' }).click();
  await expect(draft).toHaveValue(text);
  await expect(page.locator('#generation-search-panel')).toHaveCount(0);

  const filter = async () => {
    await page.getByRole('button', { name: 'Display options' }).click();
    await page.getByLabel('Segments to display').selectOption('marked');
  };
  await filter();
  await question.getByRole('button', { name: 'Keep editing' }).click();
  await expect(draft).toHaveValue(text);
  await filter();
  await question.getByRole('button', { name: 'Discard and continue' }).click();
  await expect(page.locator('tr[data-segment-id="s2"]')).toHaveCount(0);

  // Nothing is left behind that would hold the page.
  await projects(page).click();
  await expect(page).toHaveURL(/\/sessions$/);
});

test('dropping a refused edit asks before it takes a speech draft away', async ({
  page
}) => {
  const server = await openGeneration(page, 5, {
    row: speechRow,
    routes: (id) => speechRoutes(page, id)
  });
  server.refuse = true;
  await page.getByLabel('Mark segment 3', { exact: true }).check();
  const notice = page
    .getByRole('alert')
    .filter({ hasText: 'Segment 3 was not saved.' });
  await expect(notice).toBeVisible();
  await page
    .locator('tr[data-segment-id="s2"] button[data-speech-xml]')
    .first()
    .click();
  const draft = page.locator('textarea[data-speech-xml]');
  const text = XML.replace('Block', 'Bright block');
  await draft.fill(text);
  const question = page.getByRole('dialog', {
    name: 'Keep your speech changes?'
  });
  const drop = notice.getByRole('button', { name: 'Discard my change' });
  await drop.click();
  await question.getByRole('button', { name: 'Keep editing' }).click();
  await expect(draft).toHaveValue(text);
  await expect(notice).toBeVisible();
  await drop.click();
  await question.getByRole('button', { name: 'Discard and continue' }).click();
  await expect(notice).toHaveCount(0);
});

test('the Instruction field shows the instruction that it will replace', async ({
  page
}) => {
  const sent: Record<string, unknown>[] = [];
  await openGeneration(page, 5, {
    row: speechRow,
    routes: (id) => speechRoutes(page, id, sent)
  });
  const choose = async (name: string) => {
    await page
      .locator('tr[data-segment-id="s2"] [data-speech-block]')
      .first()
      .click();
    await page
      .getByRole('toolbar', { name: 'Block speech actions' })
      .getByRole('button', { name, exact: true })
      .click();
  };
  const field = page.locator(
    '.speech-inspector [data-delivery-input="instruction"]'
  );
  await choose('Emotion');
  await expect(
    page.locator('.speech-inspector [data-delivery-input="emotion"]')
  ).toBeVisible();
  await choose('Instruction');
  await expect(field).toHaveValue('Calm and slow.');
  await choose('More delivery controls');
  await expect(field).toHaveValue('');
  await field.fill('Whisper.');
  await page
    .locator('.speech-inspector')
    .getByRole('button', { name: 'Preview', exact: true })
    .click();
  await expect.poll(() => sent.length).toBe(1);
  // Said once, with what the block already had.
  expect(
    (sent[0].delivery as { instruction: string }).instruction.match(
      /Calm and slow/g
    )
  ).toHaveLength(1);
});

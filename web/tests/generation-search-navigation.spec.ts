import { expect, test, type Page } from '@playwright/test';
import { showGenerationTextLayer } from './fixtures/generation-editing';
import { openGeneration } from './fixtures/generation-rows';

/** The words that are marked as the match on show. */
const marked = (page: Page) =>
  page.evaluate(() =>
    [...(CSS.highlights.get('search-match') ?? [])].map((range) => {
      const node = range.startContainer.parentElement;
      return {
        row: node?.closest('tr')?.getAttribute('data-segment-id'),
        words: range.toString()
      };
    })
  );

test('Enter in Find goes from match to match and never changes the text', async ({
  page
}, info) => {
  const server = await openGeneration(page, 40, {
    row: (n) =>
      n % 10 === 3 ? { text: `On a paper morning ${n} it rained.` } : {}
  });
  await showGenerationTextLayer(page, 'display');
  await page.keyboard.press('ControlOrMeta+k');
  const find = page.getByLabel('Find in generation segments');
  await find.fill('paper morning');
  await expect(page.getByText('1 / 4', { exact: true })).toBeVisible();

  for (const [position, row] of [
    ['1 / 4', 's3'],
    ['2 / 4', 's13'],
    ['3 / 4', 's23'],
    ['4 / 4', 's33'],
    ['1 / 4', 's3']
  ]) {
    await page.keyboard.press('Enter');
    await expect(page.getByText(position, { exact: true })).toBeVisible();
    await expect
      .poll(() => marked(page))
      .toEqual([{ row, words: 'paper morning' }]);
    await expect(find).toBeFocused();
  }
  await page.screenshot({ path: info.outputPath('match.png') });
  await page.keyboard.press('Shift+Enter');
  await expect.poll(async () => (await marked(page))[0].row).toBe('s33');

  // F2 opens the editor there, with the words selected.
  await page.keyboard.press('F2');
  const field = page.getByLabel('Script text for segment 34', { exact: true });
  await expect(field).toBeFocused();
  expect(
    await field.evaluate((node: HTMLTextAreaElement) =>
      node.value.slice(node.selectionStart, node.selectionEnd)
    )
  ).toBe('paper morning');
  await page.keyboard.press('Escape');

  await page
    .locator('#app-navigation')
    .getByRole('link', { name: 'Projects', exact: true })
    .click();
  await expect(page).toHaveURL(/\/sessions$/);
  expect(server.writes).toHaveLength(0);
  await page.unrouteAll({ behavior: 'ignoreErrors' });
});

test('F2 opens the editor of a match whose row was not loaded yet', async ({
  page
}) => {
  await openGeneration(page, 260, {
    row: (n) => (n === 240 ? { text: 'A paper morning, far below.' } : {})
  });
  await showGenerationTextLayer(page, 'display');
  await expect(page.locator('tr[data-segment-id="s240"]')).toHaveCount(0);
  await page.keyboard.press('ControlOrMeta+k');
  await page.getByLabel('Find in generation segments').fill('paper morning');
  await expect(page.getByText('1 / 1', { exact: true })).toBeVisible();
  await page.keyboard.press('F2');
  await expect(
    page.getByLabel('Script text for segment 241', { exact: true })
  ).toBeFocused();
  await page.unrouteAll({ behavior: 'ignoreErrors' });
});

test('a match in a long pasted text is shown where it is', async ({
  page
}, info) => {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.locator('.app-shell')).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  await page.getByRole('button', { name: 'New project' }).first().click();
  await page
    .getByRole('dialog')
    .getByRole('button', { name: /Generate an audiobook/ })
    .click();
  await page.getByRole('button', { name: /^Paste/ }).click();
  const text = Array.from(
    { length: 400 },
    (_, n) => `Line ${n + 1} of the pasted story.`
  ).join('\n');
  const field = page.getByPlaceholder('Paste text here…');
  await field.fill(text);
  const find = page.getByLabel('Find in pasted source');
  await find.fill('Line 300 of');
  for (let press = 0; press < 5; press += 1) await page.keyboard.press('Enter');
  await expect(find).toBeFocused();
  await expect(field).toHaveValue(text);
  await expect(field).toHaveCSS('background-image', /gradient/);
  await page.screenshot({ path: info.outputPath('pasted.png') });
  // The marked line is inside the part of the field that is scrolled to.
  // On a slow computer Firefox scrolls a field that was just filled to its end
  // only after the first keys, so the search is asked again.
  await expect(async () => {
    await page.keyboard.press('Enter');
    const place = await field.evaluate((node: HTMLTextAreaElement) => {
      const top = parseFloat(node.style.backgroundPosition.split(' ')[1]);
      return (top - node.scrollTop) / node.clientHeight;
    });
    expect(place).toBeGreaterThan(0);
    expect(place).toBeLessThan(1);
  }).toPass({ timeout: 10_000 });

  // After a replacement the next match is on show, and Enter goes past it.
  await find.fill('Line 39');
  await expect(page.getByText('1 / 11', { exact: true })).toBeVisible();
  await page.getByLabel('Replace in pasted source').fill('Row 39');
  await page.getByRole('button', { name: 'Replace', exact: true }).click();
  await expect(page.getByText('1 / 10', { exact: true })).toBeVisible();
  await find.press('Enter');
  await expect(page.getByText('2 / 10', { exact: true })).toBeVisible();
  // With nothing left to find, nothing stays marked.
  await page.getByRole('button', { name: 'Replace all' }).click();
  await expect(field).not.toHaveValue(/Line 39/);
  await expect(field).toHaveCSS('background-image', 'none');
});

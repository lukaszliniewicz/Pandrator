import { expect, type Page } from '@playwright/test';

export async function showGenerationTextLayer(
  page: Page,
  layer: 'display' | 'speech'
) {
  const options = page.getByRole('button', {
    name: 'Display options',
    exact: true
  });
  // The toolbar is drawn again when the plan changes, and a click in that
  // moment is lost.
  await expect(async () => {
    if ((await options.getAttribute('aria-expanded')) !== 'true')
      await options.click();
    await expect(options).toHaveAttribute('aria-expanded', 'true', {
      timeout: 1000
    });
  }).toPass();
  await page
    .getByRole('button', {
      name:
        layer === 'display'
          ? 'Script / subtitle text'
          : 'Speech text · optimized where available',
      exact: true
    })
    .click();
}

export async function editGenerationWords(page: Page, ordinal: number) {
  await page
    .getByRole('button', {
      name: `Edit words for segment ${ordinal}`,
      exact: true
    })
    .click();
}

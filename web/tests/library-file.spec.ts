import { expect, test } from '@playwright/test';

const GB = 1024 ** 3;

test('an administrator can have the library made smaller at the next start', async ({
  page
}) => {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.locator('.app-shell')).toBeVisible();
  const file = {
    bytes: 8 * GB,
    unused_bytes: 3 * GB,
    free_disk_bytes: 5 * GB,
    needed_disk_bytes: 11 * GB,
    enough_room: false,
    compact_at_next_start: false
  };
  const asked: unknown[] = [];
  await page.route('**/api/v1/library-file', async (route) => {
    if (route.request().method() === 'PUT') {
      // The server reads nothing from a body that is not called JSON.
      expect(route.request().headers()['content-type']).toBe(
        'application/json'
      );
      asked.push(route.request().postDataJSON());
      Object.assign(file, route.request().postDataJSON());
    }
    await route.fulfill({ json: file });
  });

  await page.goto('/settings');
  await expect(
    page.getByText('takes 8.0 GB, of which 3.0 GB are no longer used.')
  ).toBeVisible();
  const smaller = page.getByRole('button', {
    name: 'Make it smaller at the next start'
  });
  await expect(smaller).toBeDisabled();
  await expect(
    page.getByText('This needs 11.0 GB of free space')
  ).toBeVisible();

  file.enough_room = true;
  await page.reload();
  await smaller.click();
  await expect(
    page.getByText('Pandrator makes it smaller at its next start.')
  ).toBeVisible();
  await page.getByRole('button', { name: 'Leave it as it is' }).click();
  await expect(smaller).toBeVisible();
  expect(asked).toEqual([
    { compact_at_next_start: true },
    { compact_at_next_start: false }
  ]);

  // A few gaps are filled again soon: nothing to do, so nothing to press.
  file.unused_bytes = GB / 2;
  await page.reload();
  await expect(page.getByText('takes 8.0 GB.')).toBeVisible();
  await expect(smaller).toHaveCount(0);
});

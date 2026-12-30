import { mkdtempSync, readFileSync, realpathSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { expect, test } from '@playwright/test';

test('an administrator backs up the library and prepares a restore', async ({
  page
}) => {
  // Windows may give a short name such as RUNNER~1, and the page shows the full one.
  const folder = realpathSync.native(
    mkdtempSync(path.join(tmpdir(), 'pandrator-backup-'))
  );
  try {
    await page.goto('/');
    await page.getByLabel('Owner password').fill('pandrator-e2e');
    await page.getByRole('button', { name: 'Sign in', exact: true }).click();
    await expect(page.locator('.app-shell')).toBeVisible();
    await page.goto('/settings');

    const backup = page.getByRole('region', { name: 'Backup' });
    const start = backup.getByRole('button', { name: 'Back up now' });
    await expect(start).toBeDisabled();
    await backup.getByLabel('Folder on the computer').fill('backup');
    await start.click();
    await expect(backup.getByRole('alert')).toContainText('whole path');

    await backup.getByLabel('Folder on the computer').fill(folder);
    await backup.getByLabel('Leave out what can be made again').check();
    await start.click();
    await expect(backup.getByText('Last backup:')).toContainText(folder, {
      timeout: 60_000
    });
    const list = JSON.parse(
      readFileSync(path.join(folder, 'pandrator-library.json'), 'utf-8')
    );
    expect(list.work_only).toBe(true);
    expect(list.files['pandrator.sqlite3']).toBeTruthy();

    await backup.getByText('Restore a backup').click();
    await backup.getByLabel('Folder with the backup').fill(folder);
    await backup.getByRole('button', { name: 'Look at it' }).click();
    await expect(backup.getByText('without exports')).toBeVisible();
    page.once('dialog', (dialog) => dialog.accept());
    await backup
      .getByRole('button', { name: 'Restore it at the next start' })
      .click();
    await expect(
      backup.getByText('when Pandrator is started again')
    ).toBeVisible({ timeout: 60_000 });
    await backup.getByRole('button', { name: 'Do not restore it' }).click();
    await expect(start).toBeVisible();
  } finally {
    rmSync(folder, { recursive: true, force: true });
  }
});

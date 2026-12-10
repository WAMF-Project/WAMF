const { test, expect, openAdmin, noHorizontalOverflow } = require('./helpers.cjs');

test('Settings retains media retention without the obsolete configuration-history control', async ({ page }) => {
  await openAdmin(page, '/admin/config#storage-retention');
  const storage = page.locator('#storage-retention');
  await expect(storage).toBeVisible();
  await expect(storage.locator('#snapshots_days')).toBeVisible();
  await expect(storage.locator('#clips_days')).toBeVisible();
  await expect(page.locator('[name="config_backups_max_files"]')).toHaveCount(0);
  await expect(page.locator('#config_backups_max_files_help')).toHaveCount(0);
  await noHorizontalOverflow(page);
});

import { defineConfig, devices } from '@playwright/test';

const PORT = 4173;
/**
 * 本地没下载 Playwright 自带 Chromium 时，可复用系统 Chrome：
 *   PLAYWRIGHT_CHANNEL=chrome npm run e2e
 * CI 用 `npx playwright install --with-deps chromium` 安装自带浏览器。
 */
const channel = process.env.PLAYWRIGHT_CHANNEL || undefined;

export default defineConfig({
  testDir: './e2e',
  fullyParallel: true,
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 1 : 0,
  workers: process.env.CI ? 1 : undefined,
  reporter: process.env.CI ? [['list'], ['html', { open: 'never' }]] : [['list']],
  use: {
    baseURL: `http://127.0.0.1:${PORT}`,
    trace: 'retain-on-failure',
  },
  projects: [
    {
      name: 'chromium',
      use: {
        ...devices['Desktop Chrome'],
        reducedMotion: 'reduce',
        ...(channel ? { channel } : {}),
      },
    },
  ],
  webServer: {
    command: `npm run preview -- --host 127.0.0.1 --port ${PORT}`,
    url: `http://127.0.0.1:${PORT}`,
    reuseExistingServer: !process.env.CI,
    timeout: 120_000,
  },
});

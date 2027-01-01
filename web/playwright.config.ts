import { defineConfig, devices } from '@playwright/test';
import { fileURLToPath } from 'node:url';

// One port for the server the tests start and the URL they open, so a busy
// default port can be moved from the environment. PANDRATOR_E2E_SPEECH_PORT
// moves the speech service of real-audiobook.spec.ts (8198).
const port = process.env.PANDRATOR_E2E_PORT ?? '8098';
const baseURL = `http://127.0.0.1:${port}`;

export default defineConfig({
  testDir: './tests',
  // A test.only left in a spec would make a run green without the others.
  forbidOnly: Boolean(process.env.CI),
  fullyParallel: false,
  workers: 1,
  // Routed pages bypass the browser cache. Cold Windows loads can consume
  // 20-30 seconds per view, so multi-page flows need a separate total budget.
  timeout: process.platform === 'win32' ? 120_000 : 45_000,
  // Cold Windows pages can spend 20-30 seconds loading the static bundle
  // before hydration begins. Keep a bounded platform budget, not retries.
  expect: { timeout: process.platform === 'win32' ? 35_000 : 8_000 },
  // GitHub ends the job after 30 minutes and then keeps neither log nor trace.
  globalTimeout: process.env.CI ? 24 * 60_000 : undefined,
  reporter: [
    ['list'],
    ['html', { open: 'never', outputFolder: 'playwright-report' }]
  ],
  snapshotPathTemplate:
    '{testDir}/__screenshots__/{testFilePath}/{arg}-{projectName}{ext}',
  use: {
    baseURL,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    video: 'retain-on-failure'
  },
  webServer: {
    command: 'python -m scripts.run_web_e2e_server',
    cwd: fileURLToPath(new URL('..', import.meta.url)),
    url: `${baseURL}/api/v1/health`,
    reuseExistingServer: !process.env.CI,
    // A computer that does other work at the same time needs longer.
    timeout: process.env.CI ? 45_000 : 180_000,
    // Time to delete its data folder; without this it is killed outright.
    gracefulShutdown: { signal: 'SIGTERM', timeout: 8_000 }
  },
  projects: [
    {
      name: 'chromium',
      use: {
        ...devices['Desktop Chrome'],
        // Use an installed browser for local checks without downloading a bundle.
        channel: process.env.PANDRATOR_E2E_CHROME_CHANNEL,
        permissions: ['microphone'],
        launchOptions: {
          args: [
            '--use-fake-ui-for-media-stream',
            '--use-fake-device-for-media-stream',
            '--autoplay-policy=no-user-gesture-required'
          ]
        }
      }
    },
    {
      name: 'firefox',
      use: {
        ...devices['Desktop Firefox'],
        launchOptions: {
          firefoxUserPrefs: {
            'media.navigator.streams.fake': true,
            'media.navigator.permission.disabled': true
          }
        }
      }
    }
  ]
});

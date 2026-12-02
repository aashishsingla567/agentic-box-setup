// Launch settings for any browser that talks to Google. Headless Brave reports
// itself as "HeadlessChrome" with navigator.webdriver=true, and Google revokes
// sessions that look like that, so run it headed (under Xvfb when scheduled)
// without Playwright's automation markers.
export const BRAVE = process.env.BRAVE_BIN ?? '/opt/brave.com/brave/brave';

export const humanLaunch = {
  executablePath: BRAVE,
  headless: false,
  viewport: { width: 1280, height: 800 },
  ignoreDefaultArgs: ['--enable-automation'],
  args: ['--disable-blink-features=AutomationControlled', '--window-size=1280,900'],
};

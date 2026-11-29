/**
 * Capture the permission-governance admin screens for local review or external docs.
 *
 * Prerequisite: a running demo server, e.g.
 *   python scripts/serve_permission_demo.py --port 8899
 * Then:
 *   node frontend/tests/capture_permission_demo.mjs
 */
import {chromium} from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const project = path.resolve(here, '../..');
const out = process.env.OUT_DIR || path.join(project, '.agent-base/permission-demo/screenshots');
const base = process.env.BASE_URL || 'http://127.0.0.1:8899';
const adminPassword = process.env.DEMO_ADMIN_PASSWORD || 'demo-admin-pw';
fs.mkdirSync(out, {recursive: true});

const chrome = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
const browser = await chromium.launch(fs.existsSync(chrome) ? {executablePath: chrome} : {});
const context = await browser.newContext({
  baseURL: base,
  viewport: {width: 1440, height: 1000},
  reducedMotion: 'reduce',
  colorScheme: 'light',
});
const page = await context.newPage();
page.on('pageerror', error => console.error('pageerror:', error.message));

async function shot(name, fullPage = true) {
  await page.waitForTimeout(350);
  await page.screenshot({path: path.join(out, name), fullPage});
  console.log('captured', name);
}

await page.goto('/login');
await page.locator('#login-username').waitFor({state: 'visible'});
await shot('01-login.png');

await page.locator('#login-username').fill('admin');
await page.locator('#login-password').fill(adminPassword);
await page.getByRole('button', {name: /登录工作空间/}).click();
await page.waitForURL(/\/dashboard$/, {timeout: 15000});

await page.goto('/chat');
await page.getByRole('button', {name: '权限治理', exact: true}).click();
await page.getByRole('heading', {name: '管理员权限治理面'}).waitFor({timeout: 15000});

// 成员授权（默认页签）
await page.getByRole('heading', {name: '成员授权'}).waitFor();
await page.locator('.member-table, table').first().waitFor();
await shot('02-admin-members.png');

await page.getByRole('button', {name: '管理权限', exact: true}).click();
await page.getByRole('heading', {name: '管理权限矩阵'}).waitFor();
await shot('03-admin-role-management.png');

await page.getByRole('button', {name: '业务权限', exact: true}).click();
await page.getByRole('heading', {name: '业务权限矩阵'}).waitFor();
await shot('04-admin-role-business.png');

// 修改角色的确认框：勾选一个组开关，不落库。
await page.getByRole('checkbox', {name: '支付运营 · 报表服务组'}).click();
await page.locator('.matrix-table tbody tr').filter({hasText: '支付运营'})
  .getByRole('button', {name: '保存', exact: true}).click();
await page.getByRole('dialog', {name: /保存角色「支付运营」/}).waitFor();
await shot('05-role-change-confirm.png');
await page.getByRole('dialog', {name: /保存角色「支付运营」/})
  .getByRole('button', {name: '取消', exact: true}).click();

await page.getByRole('button', {name: '服务与分组', exact: true}).click();
await page.getByRole('heading', {name: '服务与分组'}).waitFor();
await shot('06-service-groups.png');

await page.getByRole('button', {name: '直授例外', exact: true}).click();
await page.getByRole('heading', {name: '直授例外'}).waitFor();
await shot('07-direct-grants.png');

await page.getByRole('button', {name: '管理员赋权', exact: true}).click();
await page.getByRole('heading', {name: '管理员赋权'}).waitFor();
await shot('08-admin-grant.png');

await page.getByRole('button', {name: '服务 / Gateway', exact: true}).click();
await page.getByRole('heading', {name: /服务 \/ Gateway/}).waitFor();
await shot('09-services.png');

await page.getByRole('button', {name: '审计', exact: true}).click();
await page.getByRole('heading', {name: '审计日志'}).waitFor();
await shot('10-audit.png');

await browser.close();
console.log('done:', out);

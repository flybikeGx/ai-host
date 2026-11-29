import {test,expect} from '@playwright/test';

test.beforeEach(async ({page})=>{
  await page.request.post('/fixture/auth/setup');
});

test('read-only member sees the visible service catalog without admin actions',async({page})=>{
  const errors=[];
  page.on('pageerror',error=>errors.push(error.message));

  await page.goto('/login');
  await page.locator('#login-username').fill('service-viewer');
  await page.locator('#login-password').fill('fixture-viewer-password');
  await page.getByRole('button',{name:/登录工作空间/}).click();
  await expect(page).toHaveURL(/\/chat$/);

  await expect(page.getByRole('button',{name:'共享服务',exact:true})).toBeVisible();
  await expect(page.getByRole('button',{name:'权限治理',exact:true})).toHaveCount(0);
  await page.getByRole('button',{name:'共享服务',exact:true}).click();
  await expect(page).toHaveURL(/\/services$/);
  await expect(page.getByRole('heading',{name:'共享服务',exact:true})).toBeVisible();
  await expect(page.getByText('VISIBLE SERVICES',{exact:true})).toBeVisible();
  await expect(page.getByText('项目知识库',{exact:true})).toBeVisible();
  // 只读成员看不到部署运维操作。
  await expect(page.getByRole('button',{name:'启动',exact:true})).toHaveCount(0);

  expect(errors).toEqual([]);
});

test('knowledge page exposes the same service tab for members',async({page})=>{
  await page.goto('/login');
  await page.locator('#login-username').fill('service-viewer');
  await page.locator('#login-password').fill('fixture-viewer-password');
  await page.getByRole('button',{name:/登录工作空间/}).click();
  await expect(page).toHaveURL(/\/chat$/);

  await page.getByRole('button',{name:'知识库',exact:true}).click();
  await expect(page.getByRole('tab',{name:'服务',exact:true})).toBeVisible();
  await page.getByRole('tab',{name:'服务',exact:true}).click();
  await expect(page.getByText('VISIBLE SERVICES',{exact:true})).toBeVisible();
  await expect(page.getByText('项目知识库',{exact:true})).toBeVisible();
});

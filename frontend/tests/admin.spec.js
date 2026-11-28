import {test,expect} from '@playwright/test';

test.beforeEach(async ({page})=>{
  // Admin console needs a real session once accounts exist; bootstrapping is idempotent.
  await page.request.post('/fixture/auth/setup');
  await page.goto('/login');
  // React 渲染有延迟：显式等待登录表单或已登录跳转，避免 count() 抢跑。
  await page.locator('#login-username').waitFor({state:'visible',timeout:5000}).catch(()=>{});
  if(await page.locator('#login-username').isVisible()){
    await page.locator('#login-username').fill('admin');
    await page.locator('#login-password').fill('fixture-browser-password');
    await page.getByRole('button',{name:/登录工作空间/}).click();
    await expect(page).toHaveURL(/\/dashboard$/);
  }
});

test('role matrix edits a custom role and saves after confirmation',async({page})=>{
  const errors=[];
  page.on('pageerror',error=>errors.push(error.message));

  await page.goto('/chat');
  await page.getByRole('button',{name:'权限治理',exact:true}).click();
  await expect(page.getByRole('heading',{name:'管理员权限治理面',exact:true})).toBeVisible();
  await page.getByRole('button',{name:'角色权限',exact:true}).click();
  await expect(page.getByRole('heading',{name:'角色权限矩阵',exact:true})).toBeVisible();

  const roleName='ui-role-'+Date.now();
  await page.getByLabel('新角色名称').fill(roleName);
  await page.getByRole('button',{name:'新建角色',exact:true}).click();
  await expect(page.locator('.notice-banner')).toContainText(roleName);

  const row=page.locator('.matrix-table tbody tr').filter({hasText:roleName});
  await expect(row).toBeVisible();
  // 内置角色只读：新建的自定义角色可编辑。
  const taskRead=row.getByRole('checkbox',{name:new RegExp('任务读')}).first();
  await expect(taskRead).toHaveAttribute('aria-checked','false');
  await taskRead.click();
  await expect(taskRead).toHaveAttribute('aria-checked','true');

  await row.getByRole('button',{name:'保存',exact:true}).click();
  const dialog=page.getByRole('dialog',{name:new RegExp(roleName)});
  await expect(dialog).toContainText('新增 1 项');
  await dialog.getByRole('button',{name:'保存',exact:true}).click();
  await expect(page.locator('.notice-banner')).toContainText('已更新');

  // 刷新后仍是已勾选，矩阵按预期从服务端回读。
  await page.locator('.matrix-toolbar').getByRole('button',{name:'刷新',exact:true}).click();
  await expect(page.locator('.matrix-table tbody tr').filter({hasText:roleName})
    .getByRole('checkbox',{name:new RegExp('任务读')}).first()).toHaveAttribute('aria-checked','true');

  // 管理员赋权是单独页面，仅平台管理员可见。
  await page.getByRole('button',{name:'管理员赋权',exact:true}).click();
  await expect(page.getByRole('heading',{name:'管理员赋权',exact:true})).toBeVisible();
  await expect(page.getByText(/这里只处理管理员级角色/)).toBeVisible();

  expect(errors).toEqual([]);
});

test('service group page adds a service to multiple groups',async({page})=>{
  const errors=[];
  page.on('pageerror',error=>errors.push(error.message));

  await page.goto('/chat');
  await page.getByRole('button',{name:'权限治理',exact:true}).click();
  await page.getByRole('button',{name:'服务与分组',exact:true}).click();
  await expect(page.getByRole('heading',{name:'服务与分组',exact:true})).toBeVisible();

  const row=page.locator('.admin-table tbody tr').filter({hasText:'ui-echo'});
  await expect(row).toBeVisible();
  await expect(row).toContainText('UI 服务组');

  const groupName='ui-group-'+Date.now();
  await page.getByPlaceholder('服务组名称').fill(groupName);
  await page.getByRole('button',{name:'创建',exact:true}).click();
  await expect(page.locator('.notice-banner')).toContainText(groupName);

  await row.getByRole('button',{name:'编辑',exact:true}).click();
  const dialog=page.getByRole('dialog',{name:/编辑「ui-echo」的分组/});
  await expect(dialog).toContainText('UI 服务组');      // 原有分组保留
  await dialog.getByRole('checkbox',{name:groupName}).check();
  await dialog.getByRole('button',{name:'保存',exact:true}).click();
  await expect(page.locator('.notice-banner')).toContainText('已更新');
  // 一个服务可以同时属于多个组。
  await expect(page.locator('.admin-table tbody tr').filter({hasText:'ui-echo'})).toContainText('UI 服务组');
  await expect(page.locator('.admin-table tbody tr').filter({hasText:'ui-echo'})).toContainText(groupName);

  expect(errors).toEqual([]);
});

test('member page assigns roles and domains through the drawer',async({page})=>{
  const errors=[];
  page.on('pageerror',error=>errors.push(error.message));

  await page.goto('/chat');
  await page.getByRole('button',{name:'权限治理',exact:true}).click();
  await page.getByRole('button',{name:'成员授权',exact:true}).click();
  await expect(page.getByRole('heading',{name:'成员授权',exact:true})).toBeVisible();

  const username='ui-member-'+Date.now();
  await page.getByLabel('新用户账号').fill(username);
  await page.getByLabel('新用户初始密码').fill('member-pw');
  await page.getByRole('button',{name:'创建',exact:true}).click();
  await expect(page.locator('.notice-banner')).toContainText(username);

  await page.getByLabel('搜索姓名或工号').fill(username);
  await page.getByRole('button',{name:'搜索',exact:true}).click();
  const row=page.locator('.member-table tbody tr').filter({hasText:username});
  await expect(row).toBeVisible();
  await row.click();

  const dialog=page.getByRole('dialog',{name:new RegExp(username)});
  await expect(dialog).toBeVisible();
  await dialog.getByRole('checkbox',{name:/^viewer/}).check();
  await dialog.getByRole('button',{name:'保存',exact:true}).click();
  await expect(page.locator('.notice-banner')).toContainText('成员授权已更新');

  const updated=page.locator('.member-table tbody tr').filter({hasText:username});
  await expect(updated).toContainText('viewer');

  // 重新打开抽屉，勾选状态应来自服务端。
  await updated.click();
  const reopened=page.getByRole('dialog',{name:new RegExp(username)});
  await expect(reopened.getByRole('checkbox',{name:/^viewer/})).toBeChecked();
  await reopened.getByRole('button',{name:'关闭',exact:true}).click();

  expect(errors).toEqual([]);
});

test('direct grant page adds a service exception after confirmation',async({page})=>{
  const errors=[];
  page.on('pageerror',error=>errors.push(error.message));

  await page.goto('/chat');
  await page.getByRole('button',{name:'权限治理',exact:true}).click();
  await page.getByRole('button',{name:'成员授权',exact:true}).click();
  const username='ui-direct-'+Date.now();
  await page.getByLabel('新用户账号').fill(username);
  await page.getByLabel('新用户初始密码').fill('member-pw');
  await page.getByRole('button',{name:'创建',exact:true}).click();
  await expect(page.locator('.notice-banner')).toContainText(username);

  await page.getByRole('button',{name:'直授例外',exact:true}).click();
  await expect(page.getByRole('heading',{name:'直授例外',exact:true})).toBeVisible();
  await page.getByLabel('搜索直授用户').fill(username);
  await page.getByRole('button',{name:'搜索',exact:true}).click();

  const row=page.locator('.matrix-table tbody tr').filter({hasText:username});
  await expect(row).toBeVisible();
  const cell=row.getByRole('checkbox',{name:new RegExp('ui-echo')});
  await expect(cell).toHaveAttribute('aria-checked','false');
  await cell.click();
  await expect(cell).toHaveAttribute('aria-checked','true');

  await row.getByRole('button',{name:'保存',exact:true}).click();
  const dialog=page.getByRole('dialog',{name:new RegExp(username)});
  await expect(dialog).toContainText('新增 1 个服务');
  await dialog.getByRole('button',{name:'保存',exact:true}).click();
  await expect(page.locator('.notice-banner')).toContainText('直授例外');

  await page.locator('.member-toolbar').getByRole('button',{name:'刷新',exact:true}).click();
  await expect(page.locator('.matrix-table tbody tr').filter({hasText:username})
    .getByRole('checkbox',{name:new RegExp('ui-echo')})).toHaveAttribute('aria-checked','true');

  expect(errors).toEqual([]);
});

test('admin grant page manages SSO department mappings',async({page})=>{
  const errors=[];
  page.on('pageerror',error=>errors.push(error.message));

  await page.goto('/chat');
  await page.getByRole('button',{name:'权限治理',exact:true}).click();
  await page.getByRole('button',{name:'管理员赋权',exact:true}).click();
  await expect(page.getByRole('heading',{name:'管理员赋权',exact:true})).toBeVisible();

  const department='平台部-'+Date.now();
  await page.getByLabel('IdP 部门名').fill(department);
  await page.getByLabel('映射角色').selectOption({label:'viewer'});
  await page.getByRole('button',{name:'添加映射',exact:true}).click();
  await expect(page.locator('.notice-banner')).toContainText('SSO 部门映射已添加');

  const row=page.locator('.admin-table tbody tr').filter({hasText:department});
  await expect(row).toBeVisible();
  await expect(row).toContainText('viewer');
  await row.getByRole('button',{name:'删除',exact:true}).click();
  await expect(page.locator('.notice-banner')).toContainText('SSO 部门映射已删除');
  await expect(page.locator('.admin-table tbody tr').filter({hasText:department})).toHaveCount(0);

  expect(errors).toEqual([]);
});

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

test('role matrix splits management and business permissions',async({page})=>{
  const errors=[];
  page.on('pageerror',error=>errors.push(error.message));

  await page.goto('/chat');
  await page.getByRole('button',{name:'权限治理',exact:true}).click();
  await expect(page.getByRole('heading',{name:'管理员权限治理面',exact:true})).toBeVisible();

  // 预置一个 Agent 组，验证业务页同时有服务组和 Agent 组。
  await page.request.post('/api/v1/groups',{data:{kind:'agent',name:'ui-agent-group-'+Date.now()}});

  // 管理权限：只展示平台管理列。
  await page.getByRole('button',{name:'管理权限',exact:true}).click();
  await expect(page.getByRole('heading',{name:'管理权限矩阵',exact:true})).toBeVisible();
  const roleName='ui-role-'+Date.now();
  await page.getByLabel('新角色名称').fill(roleName);
  await page.getByRole('button',{name:'新建角色',exact:true}).click();
  await expect(page.locator('.notice-banner')).toContainText(roleName);

  const row=()=>page.locator('.matrix-table tbody tr').filter({hasText:roleName});
  await expect(row()).toBeVisible();
  // 业务列不在管理页出现。
  await expect(row().getByRole('checkbox',{name:/任务读/})).toHaveCount(0);
  const audit=row().getByRole('checkbox',{name:new RegExp('审计')}).first();
  await expect(audit).toHaveAttribute('aria-checked','false');
  await audit.click();
  await row().getByRole('button',{name:'保存',exact:true}).click();
  let dialog=page.getByRole('dialog',{name:new RegExp(roleName)});
  await expect(dialog).toContainText('新增 1 项');
  await dialog.getByRole('button',{name:'保存',exact:true}).click();
  await expect(page.locator('.notice-banner')).toContainText('已更新');

  // 业务权限：单独子页，组开关与任务/文件列都在这里。
  await page.getByRole('button',{name:'业务权限',exact:true}).click();
  await expect(page.getByRole('heading',{name:'业务权限矩阵',exact:true})).toBeVisible();
  const sectionHeaders=page.locator('.matrix-sections').first();
  await expect(sectionHeaders).toContainText('任务/资源/文件');
  await expect(sectionHeaders).toContainText('服务组');
  await expect(sectionHeaders).toContainText('Agent 组');
  await expect(row().getByRole('checkbox',{name:new RegExp('审计')})).toHaveCount(0);
  const taskRead=row().getByRole('checkbox',{name:new RegExp('任务读')}).first();
  await expect(taskRead).toHaveAttribute('aria-checked','false');
  await taskRead.click();
  await row().getByRole('button',{name:'保存',exact:true}).click();
  dialog=page.getByRole('dialog',{name:new RegExp(roleName)});
  await dialog.getByRole('button',{name:'保存',exact:true}).click();
  await expect(page.locator('.notice-banner')).toContainText('已更新');

  // 刷新后业务列仍勾选，且管理列没有被业务页覆盖。
  await page.locator('.matrix-toolbar').getByRole('button',{name:'刷新',exact:true}).click();
  await expect(row().getByRole('checkbox',{name:new RegExp('任务读')}).first())
    .toHaveAttribute('aria-checked','true');
  await page.getByRole('button',{name:'管理权限',exact:true}).click();
  await expect(row().getByRole('checkbox',{name:new RegExp('审计')}).first())
    .toHaveAttribute('aria-checked','true');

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

  const row=()=>page.locator('.matrix-table tbody tr').filter({hasText:'ui-echo'});
  await expect(row()).toBeVisible();
  await expect(row().getByRole('checkbox',{name:'ui-echo · UI 服务组'}))
    .toHaveAttribute('aria-checked','true');

  const groupName='ui-group-'+Date.now();
  await page.getByPlaceholder('服务组名称').fill(groupName);
  await page.getByRole('button',{name:'创建',exact:true}).click();
  await expect(page.locator('.notice-banner')).toContainText(groupName);

  // 勾选只是草稿；点该行「保存」并在确认框确认后才写入。
  await row().getByRole('checkbox',{name:`ui-echo · ${groupName}`}).click();
  await expect(row().getByRole('checkbox',{name:`ui-echo · ${groupName}`}))
    .toHaveAttribute('aria-checked','true');
  await row().getByRole('button',{name:'保存',exact:true}).click();
  const dialog=page.getByRole('dialog',{name:/保存「ui-echo」的分组/});
  await expect(dialog).toContainText('新增分组 1 个');
  await dialog.getByRole('button',{name:'确认保存',exact:true}).click();
  await expect(page.locator('.notice-banner')).toContainText('已更新');
  await expect(row().getByRole('checkbox',{name:`ui-echo · ${groupName}`}))
    .toHaveAttribute('aria-checked','true');
  await expect(row().getByRole('checkbox',{name:'ui-echo · UI 服务组'}))
    .toHaveAttribute('aria-checked','true');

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

test('service group columns stay visible when no services exist',async({page})=>{
  const errors=[];
  page.on('pageerror',error=>errors.push(error.message));

  // 先清空治理服务，模拟“只建了分组、还没注册服务”的状态。
  const services=await (await page.request.get('/api/v1/registry/services')).json();
  for(const service of services){
    await page.request.delete(`/api/v1/registry/services/${service.id}`);
  }

  await page.goto('/chat');
  await page.getByRole('button',{name:'权限治理',exact:true}).click();
  await page.getByRole('button',{name:'服务与分组',exact:true}).click();
  await expect(page.getByRole('heading',{name:'服务与分组',exact:true})).toBeVisible();

  const groupName='empty-group-'+Date.now();
  await page.getByPlaceholder('服务组名称').fill(groupName);
  await page.getByRole('button',{name:'创建',exact:true}).click();
  await expect(page.locator('.notice-banner')).toContainText(groupName);

  // 分组仍应作为列出现，即使当前没有任何服务。
  await expect(page.locator('.matrix-columns th').filter({hasText:groupName})).toBeVisible();
  await expect(page.locator('.matrix-table')).toContainText('暂无已注册服务');

  const groups=await (await page.request.get('/api/v1/groups')).json();
  const created=groups.find(group=>group.name===groupName);
  if(created)await page.request.delete(`/api/v1/groups/${created.id}`);
  expect(errors).toEqual([]);
});

import {test,expect} from '@playwright/test';

test.beforeEach(async({request})=>{await request.post('/fixture/auth/setup');});
test.afterEach(async({request})=>{await request.post('/fixture/auth/reset');});

async function signIn(page,username,password){
  await page.goto('/login?next=/chat');
  await page.getByLabel('账号',{exact:true}).fill(username);
  await page.getByLabel('密码',{exact:true}).fill(password);
  await page.getByRole('button',{name:'登录工作空间',exact:true}).click();
}

test('a viewer chats with the Default Agent and sets a personal model endpoint',async({page})=>{
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
  await signIn(page,'service-viewer','fixture-viewer-password');
  await expect(page).toHaveURL(/\/chat/);
  const agents=page.getByRole('navigation',{name:'Agent 列表'});
  await expect(agents.getByRole('button',{name:'与 Default Agent 新建对话'})).toBeVisible();
  await expect(agents.getByRole('button',{name:'与 Admin Agent 新建对话'})).toHaveCount(0);

  await agents.getByRole('button',{name:'与 Default Agent 新建对话'}).click();
  await expect(page.getByRole('heading',{name:'和 Default Agent 开始对话'})).toBeVisible();
  await page.getByRole('textbox',{name:'消息'}).fill('你好，介绍一下你自己');
  await page.getByRole('button',{name:'发送消息'}).click();
  await expect(page.getByText('fixture completed')).toBeVisible({timeout:20000});
  await expect(page.getByText('已完成')).toBeVisible();

  await page.getByRole('button',{name:'模型设置'}).click();
  const dialog=page.locator('form.model-settings');
  await expect(dialog.getByRole('heading',{name:'个人模型端点'})).toBeVisible();
  await expect(dialog).toContainText('fixture-model');
  await dialog.getByLabel('Base URL').fill('http://127.0.0.1:9/v1');
  await dialog.getByRole('textbox',{name:'API Key'}).fill('fixture-browser-user-key');
  await dialog.getByLabel('模型 ID').fill('local-model');
  await dialog.getByRole('button',{name:'获取模型'}).click();
  await expect(dialog.getByRole('alert')).toContainText('无法从服务器连接该端点');
  await dialog.getByRole('button',{name:'保存',exact:true}).click();
  await expect(dialog.getByRole('status')).toContainText('从下一轮起使用你的个人端点');
  await expect(dialog.getByRole('textbox',{name:'API Key'})).toHaveValue('');
  await expect(dialog.getByRole('textbox',{name:'API Key'})).toHaveAttribute('placeholder','已保存（留空则不修改）');
  const settings=await (await page.request.get('/api/me/model-settings')).text();
  expect(settings).not.toContain('fixture-browser-user-key');
  await page.screenshot({path:'test-results/default-agent-model-settings.png'});
  await dialog.getByRole('button',{name:'关闭模型设置'}).click();

  await expect(page.getByText('fixture completed')).toBeVisible();
  await expect(page.locator('.endpoint-badge')).toHaveText('个人端点');
  await expect(page.getByLabel('模型',{exact:true})).toHaveValue('local-model');
  await expect(page.getByLabel('模型',{exact:true})).toBeDisabled();

  await page.getByRole('button',{name:'模型设置'}).click();
  await page.getByRole('button',{name:'删除个人端点，恢复平台默认'}).click();
  await expect(page.locator('form.model-settings').getByRole('status')).toContainText('从下一轮起使用平台模型');
  await page.getByRole('button',{name:'关闭模型设置'}).click();
  await expect(page.locator('.endpoint-badge')).toHaveCount(0);
  expect(errors).toEqual([]);
});

test('default agent stays usable on a phone',async({page})=>{
  await page.setViewportSize({width:390,height:844});
  await signIn(page,'service-viewer','fixture-viewer-password');
  await page.getByRole('button',{name:'打开侧栏'}).click();
  await page.getByRole('button',{name:'模型设置'}).click();
  const dialog=page.locator('form.model-settings');
  await expect(dialog.getByRole('button',{name:'保存',exact:true})).toBeInViewport();
  const box=await dialog.boundingBox();
  expect(box.width).toBeLessThanOrEqual(390);
  await page.screenshot({path:'test-results/default-agent-model-settings-phone.png'});
});

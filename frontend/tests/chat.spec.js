import {test,expect} from '@playwright/test';
import {newClientKey} from '../../first_party/_shared/frontend/api.js';

test('sidebar feedback submits from the mobile menu and retries the same entry', async ({page}) => {
  await page.setViewportSize({width: 390, height: 720});
  await page.addInitScript(() => Object.defineProperty(Crypto.prototype, 'randomUUID', {value: undefined}));
  await page.goto('/chat');
  await page.getByRole('button', {name: '打开侧栏'}).click();
  const entry = page.getByRole('button', {name: '一键反馈'});
  await entry.click();
  const dialog = page.getByRole('dialog', {name: '一键反馈'});
  const content = dialog.getByRole('textbox', {name: '反馈内容'});
  const submit = dialog.getByRole('button', {name: '提交反馈'});
  await expect(content).toBeFocused();
  await expect(submit).toBeDisabled();

  const ids = [];
  await page.route('**/api/feedback', async route => {
    ids.push(route.request().postDataJSON().id);
    const response = await route.fetch();
    expect(response.status()).toBe(201);
    await route.fulfill(ids.length === 1 ? {status: 503} : {response});
  });
  await content.fill('希望增加消息搜索。');
  await submit.click();
  await expect(dialog.getByRole('alert')).toHaveText('提交失败，请重试。');
  await expect(content).toHaveValue('希望增加消息搜索。');
  await submit.click();
  await expect(dialog.getByRole('status')).toHaveText('已收到你的反馈。');
  expect(ids).toEqual([ids[0], ids[0]]);
  await dialog.getByRole('button', {name: '完成'}).click();
  await expect(dialog).toBeHidden();
  await expect(entry).toBeFocused();
  await entry.click();
  await expect(content).toHaveValue('');
});

test('client keys detect crypto capabilities and remain unique without crypto',()=>{
  expect(newClientKey({randomUUID:()=> '5e4f13a2-5f4b-4f0b-b94f-c9ce23de3a53'})).toBe('5e4f13a2-5f4b-4f0b-b94f-c9ce23de3a53');
  const random={getRandomValues(bytes){for(let index=0;index<bytes.length;index+=1)bytes[index]=index;return bytes;}};
  expect(newClientKey({randomUUID(){throw new Error('unavailable');},...random})).toBe('msg-000102030405060708090a0b0c0d0e0f');
  expect(newClientKey({getRandomValues:random.getRandomValues})).toBe('msg-000102030405060708090a0b0c0d0e0f');
  const now=Date.now,randomValue=Math.random;
  let keys;
  try{
    Date.now=()=>1700000000000;Math.random=()=>0;
    keys=Array.from({length:5000},(_,index)=>newClientKey(index%2?null:{randomUUID(){throw new Error('denied');},getRandomValues(){throw new Error('denied');}}));
  }finally{Date.now=now;Math.random=randomValue;}
  expect(new Set(keys).size).toBe(keys.length);
  for(const key of keys){expect(key).toMatch(/^msg-/);expect(key.length).toBeLessThanOrEqual(200);}
});

test('HTTP chat works without randomUUID and legacy clipboard copy succeeds',async({page})=>{
  const errors=[];page.on('pageerror',error=>errors.push(error.message));
  await page.addInitScript(()=>{
    Object.defineProperty(globalThis.crypto,'randomUUID',{value:undefined,configurable:true});
    Object.defineProperty(navigator,'clipboard',{value:undefined,configurable:true});
    document.execCommand=()=>true;
  });
  await page.goto('/chat');
  await page.getByRole('button',{name:/与 Admin Agent 新建对话/}).click();
  await page.getByRole('textbox',{name:'消息',exact:true}).fill('FIXTURE_MARKDOWN');
  const request=page.waitForRequest(value=>value.method()==='POST'&&value.url().includes('/messages'));
  await page.getByRole('button',{name:'发送消息',exact:true}).click();
  const body=(await request).postDataJSON();
  expect(body.client_key).toMatch(/^msg-[0-9a-f]{32}$/);
  await expect(page.getByRole('button',{name:'复制回复',exact:true})).toBeVisible();
  await page.getByRole('button',{name:'复制回复',exact:true}).click();
  await expect(page.getByText('已复制',{exact:true})).toBeVisible();
  await expect(page.getByRole('dialog')).toHaveCount(0);
  expect(errors).toEqual([]);
});

test('missing crypto and denied clipboard permission have usable fallbacks',async({page})=>{
  const errors=[];page.on('pageerror',error=>errors.push(error.message));
  await page.addInitScript(()=>{
    Object.defineProperty(globalThis,'crypto',{value:undefined,configurable:true});
    Object.defineProperty(navigator,'clipboard',{value:{writeText:()=>Promise.reject(new DOMException('denied','NotAllowedError'))},configurable:true});
    document.execCommand=()=>false;
  });
  await page.goto('/chat');
  await page.getByRole('button',{name:/与 Admin Agent 新建对话/}).click();
  await page.getByRole('textbox',{name:'消息',exact:true}).fill('hello');
  const request=page.waitForRequest(value=>value.method()==='POST'&&value.url().includes('/messages'));
  await page.getByRole('button',{name:'发送消息',exact:true}).click();
  expect((await request).postDataJSON().client_key).toMatch(/^msg-/);
  await expect(page.locator('.markdown')).toContainText('fixture completed');
  await page.getByRole('button',{name:'复制回复',exact:true}).click();
  const dialog=page.getByRole('dialog',{name:'手动复制'});
  await expect(dialog).toBeVisible();
  const text=dialog.getByRole('textbox',{name:'待复制文本'});
  await expect(text).toHaveValue(/fixture completed/);
  expect(await text.evaluate(node=>node.selectionStart===0&&node.selectionEnd===node.value.length)).toBeTruthy();
  await dialog.getByRole('button',{name:'完成',exact:true}).click();
  await expect(dialog).toHaveCount(0);
  expect(errors).toEqual([]);
});

test('retry after a failed request and reload reuses the same client key',async({page})=>{
  const keys=[];
  await page.route('**/api/conversations/*/messages',async route=>{
    keys.push(route.request().postDataJSON().client_key);
    if(keys.length===1)await route.abort('failed');else await route.continue();
  });
  await page.goto('/chat');
  await page.getByRole('button',{name:/与 Admin Agent 新建对话/}).click();
  await page.getByRole('textbox',{name:'消息',exact:true}).fill('hello');
  await page.getByRole('button',{name:'发送消息',exact:true}).click();
  await expect(page.getByRole('alert')).toBeVisible();
  await page.reload();
  await expect(page.getByRole('textbox',{name:'消息',exact:true})).toHaveValue('hello');
  await page.getByRole('button',{name:'发送消息',exact:true}).click();
  await expect(page.locator('.user-message')).toHaveCount(1);
  expect(keys).toHaveLength(2);
  expect(keys[1]).toBe(keys[0]);
});

test('multi-turn admin, history, Markdown safety and reload',async({page})=>{
  const errors=[];page.on('pageerror',error=>errors.push(error.message));
  await page.goto('/chat');
  await expect(page.getByRole('button',{name:/与 Admin Agent 新建对话/})).toBeVisible();
  await page.getByRole('button',{name:/与 Admin Agent 新建对话/}).click();
  await page.getByRole('textbox',{name:'消息',exact:true}).fill('FIXTURE_MARKDOWN');
  await page.getByRole('button',{name:'发送消息',exact:true}).click();
  await expect(page.getByRole('heading',{name:'测试回复',exact:true})).toBeVisible();
  await expect(page.locator('.markdown pre')).toContainText("print('hello')");
  expect(await page.evaluate(()=>window.__xss)).toBeUndefined();
  await expect(page.locator('.markdown a')).not.toHaveAttribute('href',/^javascript:/);
  const hash=new URL(page.url()).hash;
  await page.reload();
  await expect(page.getByRole('heading',{name:'测试回复',exact:true})).toBeVisible();
  expect(new URL(page.url()).hash).toBe(hash);
  await page.getByRole('textbox',{name:'消息',exact:true}).fill('继续对话');
  await page.getByRole('button',{name:'发送消息',exact:true}).click();
  await expect(page.locator('.markdown').last()).toContainText('fixture completed');
  await expect(page.locator('.user-message')).toHaveCount(2);
  await page.screenshot({path:'test-results/admin-chat.png',fullPage:true,animations:'disabled'});
  expect(errors).toEqual([]);
});

test('reload reconnects to active generation without sending it again',async({page,request})=>{
  await page.goto('/chat');
  await page.getByRole('button',{name:/与 Admin Agent 新建对话/}).click();
  await page.getByRole('textbox',{name:'消息',exact:true}).fill('FIXTURE_STREAM');
  await page.getByRole('button',{name:'发送消息',exact:true}).click();
  await expect(page.locator('.markdown')).toContainText('正在生成测试回复');
  const id=new URL(page.url()).hash.slice(1);
  await page.reload();
  await expect(page.locator('.markdown')).toContainText('fixture completed',{timeout:15000});
  const snapshot=await (await request.get('/api/conversations/'+id)).json();
  expect(snapshot.turns).toHaveLength(1);
  expect(snapshot.turns[0].status).toBe('succeeded');
});

test('repo tools, shared resources and switching while a chat runs',async({page})=>{
  await page.goto('/chat');
  await page.getByRole('button',{name:/与 finance-agent 新建对话/}).click();
  await page.getByRole('textbox',{name:'消息',exact:true}).fill('运行示例');
  await page.getByRole('button',{name:'发送消息',exact:true}).click();
  await expect(page.locator('.markdown')).toContainText('fixture completed',{timeout:20000});
  await page.locator('.tool-group>summary').click();
  await expect(page.locator('.tool>summary code')).toHaveText(['read_skill','domain__analyze','write_report']);
  await page.locator('.tool').first().locator('summary').click();
  await expect(page.locator('.tool-body').first()).toContainText('FINANCE_SKILL_OK');
  await page.getByRole('button',{name:'对话信息'}).click();
  await expect(page.locator('.info-panel')).toContainText('analysis');
  await expect(page.locator('.artifact-files')).toContainText('artifacts/report.json');
  const downloadPromise=page.waitForEvent('download');
  await page.locator('.artifact-files button').click();
  expect((await downloadPromise).suggestedFilename()).toBe('report.json');
  await page.screenshot({path:'test-results/repo-chat.png',fullPage:true,animations:'disabled'});
  await page.getByRole('textbox',{name:'消息',exact:true}).fill('FIXTURE_SLEEP');
  await page.getByRole('button',{name:'发送消息',exact:true}).click();
  await expect(page.getByRole('button',{name:'停止回复',exact:true})).toBeVisible();
  await page.getByRole('button',{name:/与 Admin Agent 新建对话/}).click();
  await expect(page.getByRole('heading',{name:'和 Admin Agent 开始对话'})).toBeVisible();
  await page.getByRole('button',{name:/与 finance-agent 新建对话/}).click();
  await page.locator('.history-list button').first().click();
  await expect(page.getByRole('button',{name:'停止回复',exact:true})).toBeVisible();
  await page.getByRole('button',{name:'停止回复',exact:true}).click();
  await expect(page.getByText('已停止',{exact:true})).toBeVisible();
});

test('mobile composer and sidebar remain usable',async({page})=>{
  await page.setViewportSize({width:390,height:844});
  await page.goto('/chat');
  await expect(page.getByRole('heading',{name:'选择一个 Agent，开始新对话'})).toBeVisible();
  await page.getByRole('button',{name:'打开侧栏'}).click();
  await expect(page.getByRole('button',{name:/与 finance-agent 新建对话/})).toBeVisible();
  await page.getByRole('button',{name:/与 finance-agent 新建对话/}).click();
  await expect(page.getByRole('heading',{name:'和 finance-agent 开始对话'})).toBeVisible();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBeTruthy();
  const composer=page.getByRole('textbox',{name:'消息',exact:true});
  await composer.fill('中文输入法');
  await composer.dispatchEvent('keydown',{key:'Enter',isComposing:true});
  await expect(page.locator('.user-message')).toHaveCount(0);
  await composer.fill('');
  await page.screenshot({path:'test-results/mobile-chat.png',fullPage:true,animations:'disabled'});
});

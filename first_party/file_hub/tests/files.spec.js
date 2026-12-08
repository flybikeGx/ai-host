import {test,expect} from '@playwright/test';
import {createHash} from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

// The File Hub page is exercised against the real fixture backend: the local
// management cookie (same grant `/api/files/connect` issues) enables the write
// paths, while the read-only, quota, Range and error branches are stubbed so
// each one is deterministic.
const BIG_TOTAL=10*1024**3;

async function openFiles(page){
  await page.goto('/files');
  await expect(page.getByRole('heading',{name:'文件中转站',exact:true})).toBeVisible();
}
async function upload(page,input,{name,mimeType='text/plain',buffer}){
  // Status (and therefore the write permission) must be rendered first; the
  // upload control stays disabled until then.
  await expect(page.locator('.fh-quota')).toBeVisible();
  await input.setInputFiles({name,mimeType,buffer});
  await expect(page.locator('.fh-task').filter({hasText:name})).toBeVisible();
}
const statusPayload=overrides=>{
  const value={
    service:{state:'healthy'},permissions:['file.read'],can_read:true,can_write:false,can_delete:false,can_manage_quota:false,
    spaces:[{id:'s1',slug:'default',name:'Default',description:'',enabled:1,quota_bytes:107374182400,used_bytes:2048,reserved_bytes:0,file_count:1,created:0,updated:0}],
    usage:{file_count:1,used_bytes:2048,reserved_bytes:0,active_uploads:0},
    limits:{max_file_bytes:BIG_TOTAL,inline_put_bytes:32*1024**2},
    namespace_mode:'shadow',can_assign_agents:false,
    ...overrides,
  };
  // Rights are per domain; the stubbed domain mirrors the top-level flags.
  value.domains=value.domains||[{id:'d1',code:'default',name:'默认域',state:'active',space_id:'s1',slug:'default',enabled:true,
    quota_bytes:107374182400,used_bytes:2048,reserved_bytes:0,file_count:1,default:true,
    can_read:value.can_read,can_write:value.can_write,can_delete:value.can_delete,can_manage_quota:value.can_manage_quota,
    agents:[{kind:'repo',id:'r1',name:'报表 Agent',rights:['read','write'],enabled:true},{kind:'default',id:'default',name:'Default Agent',rights:['read','write']},{kind:'admin',id:'admin',name:'Admin Agent',rights:['manage']}]}];
  return value;
};
const filePayload={id:'f1',space_id:'s1',space:'default',path:'报告.txt',name:'报告.txt',mime:'text/plain',size:12,sha256:'a'.repeat(64),revision:1,uploader:'local-admin',uploader_kind:'human',created:1700000000,updated:1700000000};

test.beforeEach(async ({page})=>{
  // Local (account-free) workspace so the File Hub management cookie applies.
  // `page.request` shares the browser context cookie jar, unlike the standalone
  // `request` fixture, so the page itself carries the files_admin grant.
  await page.request.post('/fixture/auth/reset');
  await page.request.post('/fixture/files-login');
});

test('files page uploads, previews, downloads, moves and deletes',async({page})=>{
  const errors=[];page.on('pageerror',error=>errors.push(error.message));
  await page.addInitScript(()=>{
    window.__written=[];window.__closed=false;
    window.showSaveFilePicker=async()=>({createWritable:async()=>({
      write:async chunk=>{window.__written.push(chunk instanceof Blob?new Uint8Array(await chunk.arrayBuffer()):new Uint8Array(chunk));},
      close:async()=>{window.__closed=true;},
      abort:async()=>{},
    })});
  });
  await page.goto('/chat');
  await page.getByRole('button',{name:'文件',exact:true}).click();
  await expect(page).toHaveURL(/\/files\?domain=default$/);
  await expect(page.getByRole('heading',{name:'文件中转站',exact:true})).toBeVisible();
  await expect(page.getByRole('button',{name:'文件',exact:true})).toHaveClass(/active/);
  await expect(page.locator('.fh-quota')).toBeVisible();
  const name='说明-'+Date.now()+'.txt',content='# 结算\n北京时间零点结算。\n';
  const input=page.locator('input[aria-label="选择要上传的文件"]');
  await upload(page,input,{name,buffer:Buffer.from(content)});
  await expect(page.locator('.fh-notice').filter({hasText:'已上传'})).toBeVisible({timeout:30000});
  await expect(page.locator('.fh-task')).toContainText('SHA-256 已校验');
  const row=page.locator('.fh-file').filter({hasText:name});
  await expect(row).toBeVisible();
  await expect(page.locator('.fh-quota')).toContainText('个文件');
  await page.getByRole('button',{name:'预览 '+name,exact:true}).click();
  await expect(page.locator('.fh-preview-text')).toContainText('北京时间零点结算');
  await page.getByRole('button',{name:'关闭预览',exact:true}).click();
  await page.getByRole('button',{name:'下载 '+name,exact:true}).click();
  await expect.poll(()=>page.evaluate(()=>window.__closed)).toBe(true);
  expect(await page.evaluate(async()=>new TextDecoder().decode(await new Blob(window.__written).arrayBuffer()))).toBe(content);
  await page.getByRole('button',{name:'移动 '+name,exact:true}).click();
  await page.getByLabel('新路径',{exact:true}).fill('归档/'+name);
  await page.getByRole('button',{name:'保存',exact:true}).click();
  // The file now lives in a folder: open it from the listing.
  await page.getByRole('button',{name:'打开文件夹 归档',exact:true}).click();
  await expect(page).toHaveURL(/folder=/);
  await expect(page.locator('.fh-file').filter({hasText:name})).toBeVisible();
  // Delete needs a second confirmation and Escape cancels it.
  await page.getByRole('button',{name:'删除 归档/'+name,exact:true}).click();
  await expect(page.getByRole('dialog',{name:'删除文件',exact:true})).toContainText('不可撤销');
  await page.keyboard.press('Escape');
  await expect(page.getByRole('dialog',{name:'删除文件',exact:true})).toHaveCount(0);
  await page.getByRole('button',{name:'删除 归档/'+name,exact:true}).click();
  await page.getByRole('dialog',{name:'删除文件',exact:true}).getByRole('button',{name:'删除',exact:true}).click();
  await expect(page.locator('.fh-file').filter({hasText:name})).toHaveCount(0);
  // The emptied folder stays until it is removed; the root crumb goes back.
  await expect(page.getByText('这个文件夹是空的')).toBeVisible();
  await page.locator('.fh-crumbs button').first().click();
  // The upload control stays keyboard reachable.
  const chooser=page.waitForEvent('filechooser');
  await page.getByRole('button',{name:'选择文件',exact:true}).focus();
  await page.keyboard.press('Enter');
  await chooser;
  expect(errors).toEqual([]);
  await page.screenshot({path:'test-results/files-desktop.png',fullPage:true,animations:'disabled'});
});

test('a 409 offset correction re-sends from the server offset without duplicating bytes',async({page})=>{
  const name='offset-'+Date.now()+'.bin',buffer=Buffer.alloc(20*1024*1024,7),sha=createHash('sha256').update(buffer).digest('hex');
  let puts=0;
  await page.route('**/api/files/uploads/*',async route=>{
    if(route.request().method()==='PUT'){
      puts+=1;
      if(puts===2)return route.fulfill({status:409,json:{error:'Chunk offset does not match received bytes',code:'upload_offset_mismatch',received:8*1024*1024}});
    }
    return route.continue();
  });
  await openFiles(page);
  await upload(page,page.locator('input[aria-label="选择要上传的文件"]'),{name,mimeType:'application/octet-stream',buffer});
  await expect(page.locator('.fh-notice').filter({hasText:'已上传'})).toBeVisible({timeout:60000});
  const list=await(await page.request.get('/api/files?space=default&query='+encodeURIComponent(name))).json();
  expect(list.items).toHaveLength(1);
  expect(list.items[0].size).toBe(buffer.length);
  expect(list.items[0].sha256).toBe(sha);
  await page.unroute('**/api/files/uploads/*');
});

test('a failed chunk retries from the stored session without restarting the file',async({page})=>{
  const name='retry-'+Date.now()+'.bin',buffer=Buffer.alloc(1536*1024,9);
  let failed=false;
  await page.route('**/api/files/uploads/*',async route=>{
    if(route.request().method()==='PUT'&&!failed){
      failed=true;
      return route.fulfill({status:500,json:{error:'fixture chunk failure',code:'storage_error',status:500}});
    }
    return route.continue();
  });
  await openFiles(page);
  await upload(page,page.locator('input[aria-label="选择要上传的文件"]'),{name,mimeType:'application/octet-stream',buffer});
  await expect(page.locator('.fh-task')).toContainText('fixture chunk failure');
  await expect(page.locator('.fh-task')).toContainText('失败');
  await page.getByRole('button',{name:'重试上传 '+name,exact:true}).click();
  await expect(page.locator('.fh-notice').filter({hasText:'已上传'})).toBeVisible({timeout:30000});
  const list=await(await page.request.get('/api/files?space=default&query='+encodeURIComponent(name))).json();
  expect(list.items[0].size).toBe(buffer.length);
  await page.unroute('**/api/files/uploads/*');
});

test('an interrupted upload resumes from the stored server offset after a reload',async({page})=>{
  const name='resume-'+Date.now()+'.bin',buffer=Buffer.alloc(20*1024*1024,3),sha=createHash('sha256').update(buffer).digest('hex');
  let puts=0,interrupted=false;
  await page.route('**/api/files/uploads/*',async route=>{
    if(route.request().method()==='PUT'){
      puts+=1;
      if(puts===2&&!interrupted){interrupted=true;return route.abort('connectionfailed');}
    }
    return route.continue();
  });
  await openFiles(page);
  await upload(page,page.locator('input[aria-label="选择要上传的文件"]'),{name,mimeType:'application/octet-stream',buffer});
  await expect(page.locator('.fh-task').filter({hasText:'失败'})).toBeVisible({timeout:60000});
  await expect(page.locator('.fh-resume')).toContainText('1 个未完成的上传');
  await page.unroute('**/api/files/uploads/*');
  await page.reload();
  await expect(page.getByRole('heading',{name:'文件中转站',exact:true})).toBeVisible();
  await expect(page.locator('.fh-resume')).toContainText('1 个未完成的上传');
  const offsets=[];
  page.on('request',request=>{if(request.method()==='PUT'&&request.url().includes('/api/files/uploads/'))offsets.push(Number(request.headers()['upload-offset']));});
  const chooser=page.waitForEvent('filechooser');
  await page.getByRole('button',{name:'继续上传',exact:true}).click();
  (await chooser).setFiles({name,mimeType:'application/octet-stream',buffer});
  await expect(page.locator('.fh-notice').filter({hasText:'已上传'})).toBeVisible({timeout:60000});
  expect(offsets[0]).toBe(8*1024*1024);
  const list=await(await page.request.get('/api/files?space=default&query='+encodeURIComponent(name))).json();
  expect(list.items[0].size).toBe(buffer.length);
  expect(list.items[0].sha256).toBe(sha);
});

test('a real 100 MiB upload streams in slices and verifies its SHA-256',async({page})=>{
  test.setTimeout(240000);
  // Playwright refuses in-memory buffers above 50 MB, so the real 100 MiB file
  // is written to disk and handed to the browser like a user's file.
  const file='hundred-'+Date.now()+'.bin',source=path.join('test-results',file);
  fs.mkdirSync('test-results',{recursive:true});
  const buffer=Buffer.alloc(100*1024*1024,11);
  fs.writeFileSync(source,buffer);
  const sha=createHash('sha256').update(buffer).digest('hex');
  const chunkSizes=[];
  page.on('request',request=>{if(request.method()==='PUT'&&request.url().includes('/api/files/uploads/'))chunkSizes.push(request.postDataBuffer()?.length||0);});
  await openFiles(page);
  await expect(page.locator('.fh-quota')).toBeVisible();
  const input=page.locator('input[aria-label="选择要上传的文件"]');
  await input.setInputFiles(source);
  await expect(page.locator('.fh-task').filter({hasText:file})).toBeVisible();
  await expect(page.locator('.fh-notice').filter({hasText:'已上传'})).toBeVisible({timeout:120000});
  await expect(page.locator('.fh-task')).toContainText('SHA-256 已校验');
  expect(chunkSizes.length).toBeGreaterThan(1);
  expect(chunkSizes.every(size=>size<=8*1024*1024)).toBe(true);
  const list=await(await page.request.get('/api/files?space=default&query='+encodeURIComponent(file))).json();
  expect(list.items[0].size).toBe(buffer.length);
  expect(list.items[0].sha256).toBe(sha);
  fs.rmSync(source,{force:true});
});

test('a 10 GiB file is accepted, sliced and resumed with >4 GiB offsets, 10 GiB+1 is refused',async({page})=>{
  const offsets=[],sizes=[];
  await page.route('**/api/files/uploads',route=>{
    if(route.request().method()!=='POST')return route.continue();
    return route.fulfill({json:{upload_id:'big-upload',id:'big-upload',received:0,state:'active',size:BIG_TOTAL,path:'big.bin',space:'default',mime:'application/octet-stream'}});
  });
  await page.route('**/api/files/uploads/big-upload/commit',route=>route.fulfill({json:{id:'big-file',space:'default',path:'big.bin',name:'big.bin',mime:'application/octet-stream',size:BIG_TOTAL,sha256:'b'.repeat(64),revision:1,uploader:'local-admin',uploader_kind:'human',created:0,updated:0}}));
  await page.route('**/api/files/uploads/big-upload',route=>{
    const request=route.request();
    if(request.method()==='HEAD')return route.fulfill({status:200,headers:{'Upload-Offset':'0','Upload-Length':String(BIG_TOTAL),'Upload-State':'active'}});
    if(request.method()==='PUT'){
      const offset=Number(request.headers()['upload-offset']);
      offsets.push(offset);sizes.push(request.postDataBuffer()?.length||0);
      return route.fulfill({json:{upload_id:'big-upload',received:offset===0?BIG_TOTAL-8*1024*1024:BIG_TOTAL,size:BIG_TOTAL,state:'active'}});
    }
    return route.continue();
  });
  await openFiles(page);
  await expect(page.locator('.fh-quota')).toBeVisible();
  const dispatch=size=>page.evaluate(value=>{
    const input=document.querySelector('input[aria-label="选择要上传的文件"]');
    const file=new File([new Uint8Array(0)],'big.bin',{type:'application/octet-stream',lastModified:1700000000000});
    Object.defineProperty(file,'size',{value});
    Object.defineProperty(input,'files',{value:[file],configurable:true});
    input.dispatchEvent(new Event('change',{bubbles:true}));
  },size);
  await dispatch(BIG_TOTAL+1);
  await expect(page.locator('.error-banner')).toContainText('超过单文件上限 10.0 GiB');
  await expect(page.locator('.fh-task')).toHaveCount(0);
  await dispatch(BIG_TOTAL);
  await expect(page.locator('.fh-task').filter({hasText:'big.bin'})).toBeVisible();
  await expect(page.locator('.fh-task')).toContainText('已完成',{timeout:30000});
  expect(offsets[0]).toBe(0);
  expect(offsets[1]).toBeGreaterThan(4*1024**3);
  expect(sizes.every(total=>total<=8*1024*1024)).toBe(true);
});

test('permission flags from the status API hide every mutating control',async({page})=>{
  await page.route('**/api/files/status',route=>route.fulfill({json:statusPayload({})}));
  await page.route(url=>url.pathname==='/api/files',route=>route.fulfill({json:{items:[filePayload],next_offset:null,total:1}}));
  await openFiles(page);
  await expect(page.locator('.fh-connect')).toContainText('只读浏览');
  await expect(page.getByRole('button',{name:'选择文件',exact:true})).toBeDisabled();
  await expect(page.getByRole('button',{name:'新建文件夹',exact:true})).toHaveCount(0);
  await expect(page.locator('.fh-agents')).toContainText('报表 Agent');
  await expect(page.locator('.fh-shadow')).toContainText('影子模式');
  await expect(page.getByRole('button',{name:'移动 报告.txt',exact:true})).toHaveCount(0);
  await expect(page.getByRole('button',{name:'删除 报告.txt',exact:true})).toHaveCount(0);
  await expect(page.getByRole('button',{name:'下载 报告.txt',exact:true})).toBeVisible();
  await expect(page.getByRole('button',{name:'预览 报告.txt',exact:true})).toBeVisible();
  await page.unroute('**/api/files/status');
  await page.route('**/api/files/status',route=>route.fulfill({json:statusPayload({permissions:['file.read','file.write'],can_write:true,can_delete:false})}));
  await page.reload();
  await expect(page.getByRole('button',{name:'选择文件',exact:true})).toBeEnabled();
  await expect(page.getByRole('button',{name:'移动 报告.txt',exact:true})).toBeVisible();
  await expect(page.getByRole('button',{name:'删除 报告.txt',exact:true})).toHaveCount(0);
  await expect(page.locator('.fh-connect')).toHaveCount(0);
});

test('a transient status failure is retried and an outage keeps pending uploads visible',async({page})=>{
  let calls=0;
  await page.route('**/api/files/status',route=>{calls+=1;return calls<=2?route.fulfill({status:500,json:{error:'busy',code:'storage_error'}}):route.fulfill({json:statusPayload({})});});
  await page.route(url=>url.pathname==='/api/files',route=>route.fulfill({json:{items:[filePayload],next_offset:null,total:1}}));
  await openFiles(page);
  await expect(page.getByRole('button',{name:'预览 报告.txt',exact:true})).toBeVisible();
  await expect(page.getByText('文件服务暂不可用')).toHaveCount(0);
  await page.unroute('**/api/files/status');
  await page.route('**/api/files/status',route=>route.fulfill({status:500,json:{error:'Unable to secure file storage database',code:'storage_error'}}));
  await page.evaluate(()=>localStorage.setItem('agent-base-file-uploads',JSON.stringify([{uploadId:'u1',space:'default',path:'big.bin',name:'big.bin',size:10,lastModified:0,sha256:''}])));
  await page.reload();
  await expect(page.getByText('文件服务暂不可用')).toBeVisible({timeout:10000});
  await expect(page.locator('.fh-resume')).toContainText('1 个未完成的上传');
  await expect(page.locator('.fh-resume')).toContainText('未丢失');
});

test('read failures and quota rejections surface the documented 401/403/413 errors',async({page})=>{
  await page.route('**/api/files/status',route=>route.fulfill({status:401,json:{error:'Authentication is required',code:'unauthorized',status:401}}));
  await openFiles(page);
  await expect(page.getByRole('alert')).toContainText('需要管理连接');
  await page.unroute('**/api/files/status');
  await page.route('**/api/files/status',route=>route.fulfill({status:403,json:{error:'Missing permission: file.read',code:'forbidden',status:403}}));
  await page.reload();
  await expect(page.getByRole('alert')).toContainText('无权限');
  await expect(page.getByRole('alert')).toContainText('file.read');
  await page.unroute('**/api/files/status');
  // A real quota rejection: a 1 MiB domain cannot take a 2 MiB upload.
  const space=(await(await page.request.get('/api/files/spaces')).json()).find(row=>row.slug==='default');
  const setQuota=quota=>page.request.put('/api/files/spaces/'+space.id,{data:{quota_bytes:quota}});
  const used=space.used_bytes+space.reserved_bytes;
  expect((await setQuota(used+1024*1024)).ok()).toBeTruthy();
  try{
    await page.reload();
    await expect(page.getByRole('heading',{name:'文件中转站',exact:true})).toBeVisible();
    await expect(page.locator('.fh-quota')).toBeVisible();
    await upload(page,page.locator('input[aria-label="选择要上传的文件"]'),{name:'too-big.bin',mimeType:'application/octet-stream',buffer:Buffer.alloc(2*1024*1024)});
    await expect(page.locator('.fh-task')).toContainText('域配额不足',{timeout:30000});
    await expect(page.locator('.fh-task')).toContainText('本次需要 2.0 MiB');
  }finally{await setQuota(107374182400);}
});

test('domain quota edits drive the quota bar',async({page})=>{
  await openFiles(page);
  await expect(page.locator('.fh-quota')).toContainText('/ 100.0 GiB');
  await expect(page.getByRole('button',{name:'新建空间',exact:true})).toHaveCount(0);
  try{
    await page.getByRole('button',{name:'编辑域配额',exact:true}).click();
    await page.getByLabel('域配额',{exact:true}).fill('5000');
    await page.getByRole('button',{name:'保存配额',exact:true}).click();
    await expect(page.locator('.fh-quota')).toContainText('4.9 TiB');
    await page.getByRole('button',{name:'编辑域配额',exact:true}).click();
    await page.getByLabel('域配额',{exact:true}).fill('');
    await page.getByRole('button',{name:'保存配额',exact:true}).click();
    await expect(page.locator('.fh-quota')).toContainText('不限配额');
    // Invalid quotas are caught before the request leaves the page.
    await page.getByRole('button',{name:'编辑域配额',exact:true}).click();
    await page.getByLabel('域配额',{exact:true}).fill('-1');
    await page.getByRole('button',{name:'保存配额',exact:true}).click();
    await expect(page.getByRole('alert')).toContainText('配额必须是非负数字');
    await page.getByRole('button',{name:'关闭配额表单',exact:true}).click();
  }finally{
    const space=(await(await page.request.get('/api/files/spaces')).json()).find(row=>row.slug==='default');
    await page.request.put('/api/files/spaces/'+space.id,{data:{quota_bytes:107374182400}});
  }
});

test('folders organize files: create, copy, move and delete recursively',async({page})=>{
  const errors=[];page.on('pageerror',error=>errors.push(error.message));
  const stamp=Date.now(),base='项目-'+stamp;
  await openFiles(page);
  await expect(page.locator('.fh-quota')).toBeVisible();
  await page.getByRole('button',{name:'新建文件夹',exact:true}).click();
  await page.getByLabel('文件夹路径',{exact:true}).fill(base+'/资料');
  await page.getByRole('button',{name:'新建',exact:true}).click();
  await page.getByRole('button',{name:'打开文件夹 '+base,exact:true}).click();
  await page.getByRole('button',{name:'打开文件夹 '+base+'/资料',exact:true}).click();
  await expect(page.getByText('这个文件夹是空的')).toBeVisible();
  const name='笔记.txt';
  await upload(page,page.locator('input[aria-label="选择要上传的文件"]'),{name,buffer:Buffer.from('folder body')});
  await expect(page.locator('.fh-notice').filter({hasText:base+'/资料/'+name})).toBeVisible({timeout:30000});
  // Copy the folder next to itself (same domain here; across domains uses the same dialog).
  await page.locator('.fh-crumbs button').nth(1).click();
  await page.getByRole('button',{name:'复制文件夹 '+base+'/资料',exact:true}).click();
  await page.getByLabel('目标路径',{exact:true}).fill(base+'/副本');
  await page.getByRole('dialog',{name:'复制到',exact:true}).getByRole('button',{name:'复制',exact:true}).click();
  await expect(page.locator('.fh-notice')).toContainText('已复制 1 个文件');
  await expect(page.getByRole('button',{name:'打开文件夹 '+base+'/副本',exact:true})).toBeVisible();
  // A second copy without overwrite is refused as a whole.
  await page.getByRole('button',{name:'复制文件夹 '+base+'/资料',exact:true}).click();
  await page.getByLabel('目标路径',{exact:true}).fill(base+'/副本');
  await page.getByRole('dialog',{name:'复制到',exact:true}).getByRole('button',{name:'复制',exact:true}).click();
  await expect(page.getByRole('dialog',{name:'复制到',exact:true}).getByRole('alert')).toContainText('同名文件');
  await page.getByRole('button',{name:'关闭复制表单',exact:true}).click();
  await page.getByRole('button',{name:'移动文件夹 '+base+'/副本',exact:true}).click();
  await page.getByLabel('新路径',{exact:true}).fill(base+'/归档/副本');
  await page.getByRole('button',{name:'保存',exact:true}).click();
  await expect(page.locator('.fh-notice')).toContainText('文件夹已移动');
  await page.locator('.fh-crumbs button').first().click();
  await page.getByRole('button',{name:'删除文件夹 '+base,exact:true}).click();
  await expect(page.getByRole('dialog',{name:'删除文件夹',exact:true})).toContainText('全部文件和子文件夹');
  await page.getByRole('dialog',{name:'删除文件夹',exact:true}).getByRole('button',{name:'删除',exact:true}).click();
  await expect(page.locator('.fh-notice')).toContainText('2 个文件');
  await expect(page.getByRole('button',{name:'打开文件夹 '+base,exact:true})).toHaveCount(0);
  expect(errors).toEqual([]);
});

test('a resumable download pauses and continues with a Range request',async({page})=>{
  const name='range-'+Date.now()+'.bin',body=Buffer.alloc(2*1024*1024,5);
  const response=await page.request.put('/api/files/content?domain=default&path='+encodeURIComponent(name)+'&mime=application/octet-stream',{headers:{'Content-Type':'application/octet-stream'},data:body});
  expect(response.ok()).toBeTruthy();
  const created=await response.json();
  await page.addInitScript(()=>{
    window.__chunks=[];window.__closed=false;
    window.showSaveFilePicker=async()=>({createWritable:async()=>({
      write:async chunk=>{window.__chunks.push(chunk instanceof Blob?new Uint8Array(await chunk.arrayBuffer()):new Uint8Array(chunk));},
      close:async()=>{window.__closed=true;},
      abort:async()=>{},
    })});
  });
  const ranges=[];
  await page.route('**/api/files/*/download',route=>{
    const range=route.request().headers()['range'];
    ranges.push(range||'');
    const start=range?Number(/bytes=(\d+)-/.exec(range)[1]):0;
    const end=Math.min(start+1024*1024,body.length)-1;
    return route.fulfill({status:206,contentType:'application/octet-stream',
      headers:{'Content-Range':`bytes ${start}-${end}/${body.length}`,'Accept-Ranges':'bytes'},
      body:body.subarray(start,end+1)});
  });
  await openFiles(page);
  const row=page.locator('.fh-file').filter({hasText:name});
  await expect(row).toBeVisible();
  await row.getByRole('button',{name:'下载 '+name,exact:true}).click();
  // The first partial body ends before `Content-Range` says it should, so the
  // page keeps what it wrote and offers to continue from that offset.
  await expect(page.locator('.fh-task.download')).toContainText('连接中断，可继续下载',{timeout:20000});
  await page.getByRole('button',{name:'继续下载 '+name,exact:true}).click();
  await expect.poll(()=>page.evaluate(()=>window.__closed)).toBe(true);
  expect(ranges[0]).toBe('');
  expect(ranges[1]).toBe('bytes=1048576-');
  const written=await page.evaluate(async()=>{
    const buffer=await new Blob(window.__chunks).arrayBuffer();
    const hash=await crypto.subtle.digest('SHA-256',buffer);
    return Array.from(new Uint8Array(hash)).map(value=>value.toString(16).padStart(2,'0')).join('');
  });
  expect(written).toBe(createHash('sha256').update(body).digest('hex'));
  expect(created.size).toBe(body.length);
});

test('files page stays usable on a phone and keeps the drawer navigation',async({page})=>{
  await page.setViewportSize({width:390,height:844});
  await openFiles(page);
  await expect(page.getByRole('heading',{name:'文件中转站',exact:true})).toBeVisible();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth-document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({path:'test-results/files-mobile.png',animations:'disabled'});
  await page.getByRole('button',{name:'打开侧栏',exact:true}).click();
  await expect(page.getByRole('button',{name:'文件',exact:true})).toBeVisible();
  await page.getByRole('button',{name:'关闭侧栏',exact:true}).click();
  const overflow=await page.evaluate(()=>document.documentElement.scrollWidth-document.documentElement.clientWidth);
  expect(overflow).toBeLessThanOrEqual(1);
});

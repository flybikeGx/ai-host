import {test,expect} from '@playwright/test';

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

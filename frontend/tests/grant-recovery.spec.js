import { test, expect } from '@playwright/test'
import { login } from './helpers'

test('details reissue an operator grant and close an offline session with a reason', async ({ page }) => {
  await login(page)
  await page.getByRole('button', { name: '新建会话' }).click()
  await page.getByLabel('客户环境标识').fill('grant-recovery-case')
  await page.getByRole('button', { name: '创建会话', exact: true }).click()
  await expect(page.getByText('synthetic-grant', { exact: false }).first()).toBeVisible()
  await page.reload()
  await expect(page.getByRole('heading', { name: '会话详情', exact: true })).toBeVisible()
  await expect(page.getByText('synthetic-grant', { exact: false })).toHaveCount(0)
  await page.getByRole('button', { name: '重新生成控制机命令' }).click()
  await expect(page.getByText('synthetic-rotated-2', { exact: false }).first()).toBeVisible()
  await expect(page.getByText('旧设备已领取的凭据在会话关闭前仍有效。', { exact: false })).toBeVisible()
  await page.getByRole('button', { name: '关闭会话', exact: true }).click()
  await page.getByRole('button', { name: '强制关闭', exact: true }).click()
  await expect(page.getByRole('button', { name: '确认强制关闭' })).toBeDisabled()
  await page.getByLabel('强制关闭原因').fill('客户隧道离线')
  await page.getByRole('button', { name: '确认强制关闭' }).click()
  await expect(page.getByText('已关闭', { exact: true }).first()).toBeVisible()
})

import { useEffect, useState } from 'react'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { ManagedDialogContent, Busy, ErrorNotice, Field } from './shared'
import type { ConsoleModel } from '@/lib/use-console'

export function SessionDialogs({ model: m }: { model: ConsoleModel }) {
  const [form, setForm] = useState({ customer: '', purpose: '' })
  const [force, setForce] = useState(false)
  const [reason, setReason] = useState('')
  const canForce = Boolean(m.closeTarget && (m.user?.is_admin || m.closeTarget.tunnel_reachable === false))
  useEffect(() => {
    setForce(false)
    setReason('')
  }, [m.closeTarget?.id])
  return (
    <>
      <Dialog
        open={m.newOpen}
        onOpenChange={(open) => {
          if (!m.busy) m.setNewOpen(open)
        }}
      >
        <ManagedDialogContent busy={m.busy}>
          <DialogHeader>
            <DialogTitle>新建远程会话</DialogTitle>
            <DialogDescription>使用固定的环境标识，每次连接都会生成独立会话。</DialogDescription>
          </DialogHeader>
          <form
            className="grid gap-3"
            onSubmit={async (event) => {
              event.preventDefault()
              if (await m.createSession(form)) setForm({ customer: '', purpose: '' })
            }}
          >
            <Field
              id="customer"
              label="客户环境标识"
              placeholder="例如 customer-srm-prod-01"
              pattern="[a-z0-9][a-z0-9-]{0,47}"
              maxLength={48}
              autoComplete="off"
              value={form.customer}
              onChange={(event) => setForm({ ...form, customer: event.target.value })}
              required
            />
            <Field
              id="purpose"
              label="支持用途（可选）"
              placeholder="例如升级系统、排查问题"
              maxLength={200}
              value={form.purpose}
              onChange={(event) => setForm({ ...form, purpose: event.target.value })}
            />
            <ErrorNotice error={m.error} />
            <DialogFooter>
              <Button
                type="button"
                variant="outline"
                disabled={m.busy}
                onClick={() => m.setNewOpen(false)}
              >
                取消
              </Button>
              <Button type="submit" disabled={m.busy}>
                <Busy active={m.busy}>{m.busy ? '正在创建…' : '创建会话'}</Busy>
              </Button>
            </DialogFooter>
          </form>
        </ManagedDialogContent>
      </Dialog>
      <Dialog
        open={!!m.closeTarget}
        onOpenChange={(open) => {
          if (!m.busy && !open) m.setCloseTarget(null)
        }}
      >
        <ManagedDialogContent busy={m.busy}>
          <DialogHeader>
            <DialogTitle>{force ? '强制关闭这个会话？' : '关闭这个会话？'}</DialogTitle>
            <DialogDescription>
              {force
                ? '撤销连接可能留下客户机上的临时配置。关闭原因和操作者将记录在审计中。'
                : '系统会先确认客户侧清理，再撤销连接。正在操作的终端会断开，此操作无法恢复。'}
            </DialogDescription>
          </DialogHeader>
          <code className="rounded-md border bg-muted p-3 font-mono text-xs">
            {m.closeTarget?.id}
          </code>
          {force && (
            <Field id="force-reason" label="强制关闭原因" value={reason} maxLength={200}
              onChange={(event) => setReason(event.target.value)} required />
          )}
          <ErrorNotice error={m.error} />
          <DialogFooter>
            <Button variant="outline" disabled={m.busy} onClick={() => m.setCloseTarget(null)}>
              继续保留
            </Button>
            {canForce && (
              <Button variant="outline" disabled={m.busy} onClick={() => { m.setError(null); setForce(!force) }}>
                {force ? '改为正常关闭' : '强制关闭'}
              </Button>
            )}
            <Button variant="destructive" disabled={m.busy || (force && (!canForce || !reason.trim()))}
              onClick={() => m.closeSession(force ? reason : undefined)}>
              <Busy active={m.busy}>{m.busy ? '正在关闭…' : force ? '确认强制关闭' : '确认关闭'}</Busy>
            </Button>
          </DialogFooter>
        </ManagedDialogContent>
      </Dialog>
    </>
  )
}

export type Platform = 'linux' | 'windows'
export type OperatorPlatform = Platform | 'darwin'
export type PlatformField = 'platform' | 'operator_platform'
export interface SessionPolicy {
  idle_timeout_seconds: number
  minimum_seconds: number
  maximum_seconds: number
}
export interface User {
  login: string
  name: string
  csrf: string
  is_admin: boolean
  auth_provider: string
  expires_at: number
}
export interface Config {
  user: User | null
  allowed_org: string
  allowed_team?: string
  session_ttl_seconds: number
  local_enabled: boolean
  ctl_artifacts?: Record<string, string>
}
export interface Failure {
  message: string
  code?: string
  request_id?: string
}
export interface Session {
  id: string
  customer?: string
  status: string
  remote_port?: string | number
  expires_at?: number
  created_by?: string
  tunnel_reachable?: boolean | null
}
export interface Detail extends Session {
  can_reissue?: boolean
  grant_generation?: number
  grant_status?: string
  fields: { key: string; label: string; value: string }[]
}
export interface Commands {
  id: string
  customer: string
  purpose: string
  platform: Platform
  operator_platform: OperatorPlatform
  customer_command: string
  operator_command?: string
  ai_instructions?: string
  grant?: string
  grant_generation?: number
  customer_locked?: boolean
}
export interface Account {
  username: string
  display_name: string
  is_admin: number
  enabled: number
}
export interface Invite {
  username?: string
  step: 'password' | 'totp' | 'complete'
  secret?: string
  uri?: string
  qr?: string
}
export const statusLabels: Record<string, string> = {
  issued: '等待客户',
  enrolled: '已连接',
  revoking: '正在关闭',
  closed: '已关闭',
  expired: '已过期',
}

export const activeSession = (session: Session) => ['issued', 'enrolled', 'revoking'].includes(session.status)

export const tunnelLabel = (session: Session) =>
  session.tunnel_reachable === true
    ? '隧道在线'
    : session.tunnel_reachable === false
      ? '隧道离线'
      : '隧道状态未知'

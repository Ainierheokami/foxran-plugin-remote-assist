import { host } from './host'

const { api } = host

/** 对方给的权限，只由对方在自己电脑上定。 */
export type Level = 'always' | 'ask' | 'never'
export const allowed: [string, string][] = [['folder', '看文件夹和文件'], ['screenshot', '看屏幕'], ['run', '运行命令'], ['write_file', '改文件'], ['control', '操作键盘鼠标']]
export const levels: Record<Level, string> = { always: '不用再问', ask: '每次问对方', never: '没给' }
export type OpState = 'queued' | 'sent' | 'done' | 'failed' | 'refused' | 'cancelled'
export interface AssistOp { id: string; kind: string; title: string; reason: string; impact: string; args: Record<string, any>; state: OpState; created_at: number; done_at: number | null; text: string; image: string; who: string }
export interface Assist {
  id: string; name: string; operator: string; minutes: number; session_id: string; device_id: string; allow: Record<string, Level> | null
  state: 'waiting' | 'connected' | 'ended'; online: boolean; info: Record<string, string>
  created_at: number; code_expires: number; connected_at: number | null; ends_at: number | null; ended_at: number | null; end_reason: string
  code?: string; link?: string; invite?: string  // 还没连上时才有
  ops?: AssistOp[]; live: AssistLive | null
  owner?: string; shares?: AssistShare[]  // 只有详情里有
  watch_error?: string  // 网页要看画面没要到的原因
}

/** 主人把这次协助分享给谁了。 */
export interface AssistShare { id: number; kind: 'person' | 'group'; platform: string; target: string; name: string; level: 'watch' | 'operate'; by: string; created_at: number }
export const shareLevels: Record<AssistShare['level'], string> = { operate: '能操作', watch: '只能看' }

/** 谁能用哪台设备，一次给全。 */
export type LocalUse = 'admin' | 'listed' | 'anyone'
export interface Overview {
  devices: { id: string; name: string; state: 'waiting' | 'connected'; online: boolean; owner: { name: string; account: string; note: string }; shares: AssistShare[]; using: { who: string; doing: string }[] }[]
  local: { on: boolean; use: LocalUse; people: string[] }
  chat: { start: 'off' | LocalUse; people: string[] }
}

/** 正在进行的实时画面：agent 在操控（control），或只是网页、本机程序在看（watch）。 */
export interface AssistLive { id: string; state: 'calling' | 'asking' | 'ready' | 'lost'; doing: string; paused: string; control: boolean; purpose: 'watch' | 'control' | 'program'; who: string }

/** 对方的电脑。客户端带着随机编号来，所以下次还认得。 */
export interface AssistDevice { id: string; name: string; info: Record<string, string>; created_at: number; last_seen: number; assists: number }

/** 连过别人电脑的对话：她做名单以外的事，每次都先问超管。 */
export interface AssistGuard { session_id: string; until: number; connected: boolean }

export async function releaseGuard(session: string) {
  await api.post('/v1/remote-assist/guards/release', { session_id: session })
}
export async function listAssists(): Promise<{ assists: Assist[]; devices: AssistDevice[]; guards: AssistGuard[] }> {
  return (await api.get('/v1/remote-assist')).data
}
export async function getOverview(): Promise<Overview> {
  return (await api.get('/v1/remote-assist/overview')).data
}
/** 只改谁能用这台服务器上的 GameSight。先读最新的设置，别的照原样存回去。 */
export async function saveLocalUse(use: LocalUse, people: string[]) {
  const url = '/v1/plugins/remote_assist/config'
  const { config } = (await api.get(url)).data
  await api.post(url, { config: { ...config, local_use: use, local_people: people } })
}
export async function renameDevice(id: string, name: string) {
  await api.patch(`/v1/remote-assist/devices/${id}`, { name })
}
export async function deleteDevice(id: string) {
  await api.delete(`/v1/remote-assist/devices/${id}`)
}
export async function createAssist(body: { name: string; minutes: number; device_id: string; origin: string }): Promise<Assist> {
  return (await api.post('/v1/remote-assist', body)).data
}
export async function getAssist(id: string): Promise<Assist> {
  return (await api.get(`/v1/remote-assist/${id}`, { params: { origin: window.location.origin } })).data
}
export async function endAssist(id: string): Promise<Assist> {
  return (await api.post(`/v1/remote-assist/${id}/end`)).data
}
export async function deleteAssist(id: string) {
  await api.delete(`/v1/remote-assist/${id}`)
}
export async function shareAssist(id: string, body: Pick<AssistShare, 'kind' | 'platform' | 'target' | 'name' | 'level'>) {
  await api.post(`/v1/remote-assist/${id}/shares`, body)
}
export async function unshareAssist(id: string, share: number) {
  await api.delete(`/v1/remote-assist/${id}/shares/${share}`)
}
export async function assistImage(id: string, op: string): Promise<Blob> {
  return (await api.get(`/v1/remote-assist/${id}/images/${op}`, { responseType: 'blob' })).data
}

/** 对方屏幕现在的样子。after 是手上那张的编号，没变就等一会儿，等不到返回空。 */
export async function liveFrame(id: string, after: number, signal: AbortSignal): Promise<{ image: Blob; frame: number; cursor?: [number, number] } | null> {
  const got = await api.get(`/v1/remote-assist/${id}/live/frame`, { params: { after }, responseType: 'blob', timeout: 20000, signal })
  if (got.status === 204) return null
  const at = String(got.headers['x-cursor'] || '').split(',').map(Number)
  return { image: got.data, frame: Number(got.headers['x-frame']), cursor: at.length === 2 ? [at[0], at[1]] : undefined }
}
/** 向对方要画面看。马上返回，不等对方同意；没要到的原因之后在 watch_error 里。 */
export async function watchLive(id: string) {
  await api.post(`/v1/remote-assist/${id}/live/watch`)
}
export async function leaveLive(id: string) {
  await api.delete(`/v1/remote-assist/${id}/live/watch`)
}
export async function stopLive(id: string) {
  await api.post(`/v1/remote-assist/${id}/live/stop`)
}

export function timeLeft(until: number | null, now: number) {
  const seconds = Math.max(0, Math.floor((until || 0) - now))
  const pad = (value: number) => String(value).padStart(2, '0')
  const hours = Math.floor(seconds / 3600)
  return `${hours ? `${hours}:` : ''}${hours ? pad(Math.floor(seconds / 60) % 60) : Math.floor(seconds / 60)}:${pad(seconds % 60)}`
}

export function opStatus(op: AssistOp) {
  const simple = op.kind === 'query'
  return { queued: '等对方的电脑来取', sent: simple ? '正在查' : '等对方同意或正在做', done: '做完了', failed: '没做成', refused: '对方没有同意', cancelled: '已取消' }[op.state]
}

/** 请对方放开权限时，要的是哪几项。 */
export function wanted(op: AssistOp) {
  return op.kind === 'request' ? allowed.filter(([kind]) => op.args.want?.includes(kind)).map(([, label]) => label).join('、') : ''
}

const deeds: Record<string, string> = { move: '移到', click: '点', down: '按住', up: '松开', drag: '拖动', scroll: '滚动', type: '打字', key: '按键', wait: '等', until_change: '等画面变' }

/** 一串键鼠动作说成一句话：点「确定」、打字 4 个字。 */
export function did(op: AssistOp) {
  if (op.kind !== 'control' || !Array.isArray(op.args.steps)) return ''
  return op.args.steps.map((step: any) => `${deeds[step.do] || step.do}${step.name ? `「${step.name}」` : step.do === 'type' ? ` ${step.length} 个字` : step.do === 'key' ? ` ${step.keys.join('+')}` : ''}`).join('、')
}

/** 导出给对方看的记录：做了什么、什么时候、命令和结果都在。 */
export function assistReport(assist: Assist) {
  const at = (time: number | null) => (time ? new Date(time * 1000).toLocaleString('zh-CN', { hour12: false }) : '—')
  const lines = [`远程协助记录：${assist.name}`, `协助人：${assist.operator}`, `连接：${at(assist.connected_at)}`, `结束：${at(assist.ended_at)} ${assist.end_reason}`, '']
  for (const op of assist.ops || []) {
    lines.push(`[${at(op.created_at)}] ${op.title} —— ${opStatus(op)}`)
    if (op.who) lines.push(`  谁让做的：${op.who}`)
    if (op.reason) lines.push(`  原因：${op.reason}`)
    if (op.impact) lines.push(`  影响：${op.impact}`)
    const detail = op.args.command || op.args.path || wanted(op)
    if (detail) lines.push(`  内容：${detail}`)
    if (did(op)) lines.push(`  动作：${did(op)}`)
    if (op.text && op.kind !== 'request') lines.push(...op.text.split('\n').map((line) => `    ${line}`))
    lines.push('')
  }
  return lines.join('\n')
}

<template>
  <div class="foxran-ra h-full">
  <div class="h-full overflow-auto bg-background text-foreground">
    <div class="mx-auto max-w-6xl space-y-6">
      <div class="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 class="text-2xl font-semibold tracking-tight">远程协助</h1>
          <p class="mt-1 text-sm text-muted-foreground">帮别人查电脑问题。对方主动连过来，能做什么由对方在自己电脑上定</p>
        </div>
        <div class="flex flex-wrap gap-2">
          <a href="/api/remote-assist/download/windows" title="给对方用的小程序，新建协助后发给对方的地址打开也会下载" class="inline-flex items-center gap-2 rounded-md border px-3 py-2 text-sm font-medium hover:bg-muted"><Download class="h-4 w-4" />下载程序（Windows）</a>
          <button type="button" class="inline-flex items-center gap-2 rounded-md bg-primary px-3 py-2 text-sm font-medium text-primary-foreground hover:bg-primary/90" @click="create()"><Plus class="h-4 w-4" />新建协助</button>
        </div>
      </div>
      <p v-if="error" role="alert" class="rounded-md border border-destructive/30 bg-destructive/10 p-3 text-sm text-destructive">{{ error }}</p>
      <PermissionOverview ref="overview" @changed="refresh" />
      <p v-if="loaded && !assists.length && !devices.length && !guards.length" class="rounded-lg border border-dashed py-16 text-center text-sm text-muted-foreground">还没有协助。新建一个，把地址发给对方就能开始</p>

      <div v-else class="grid items-start gap-4 lg:grid-cols-[minmax(0,1fr)_400px]">
        <div class="space-y-5">
          <section v-for="group in groups" :key="group.title" class="space-y-2">
            <h2 class="text-sm font-medium text-muted-foreground">{{ group.title }}</h2>
            <button v-for="item in group.items" :key="item.id" type="button" class="flex w-full items-center gap-3 rounded-lg border bg-card p-4 text-left hover:bg-muted/50" :class="item.id === current && 'border-primary'" :aria-pressed="item.id === current" @click="open(item.id)">
              <span class="h-2 w-2 shrink-0 rounded-full" :class="item.state === 'ended' ? 'bg-muted-foreground/40' : item.online ? 'bg-green-600' : 'bg-amber-500'" />
              <span class="min-w-0 flex-1"><span class="block truncate font-medium">{{ item.name || '新的协助' }}</span><span class="block truncate text-xs text-muted-foreground">{{ describe(item) }}</span></span>
              <span v-if="item.state === 'connected'" class="shrink-0 text-xs tabular-nums text-muted-foreground">剩余 {{ timeLeft(item.ends_at, now) }}</span>
            </button>
          </section>
          <section v-if="guards.length" class="space-y-2">
            <h2 class="text-sm font-medium text-muted-foreground">正在防护的对话</h2>
            <p class="text-xs text-muted-foreground">对方可能在文件、窗口标题或画面里写话来指使她。连过别人电脑的对话里，她要动这台服务器、登录过的网页、别的聊天、长期记忆或定时任务，每次都先问你；说的话也不进长期记忆。协助结束、她说完话以后，看对方电脑的过程会从她的上下文里拿掉，随即自动解除；拿不掉的最多留 24 小时。</p>
            <div v-for="item in guards" :key="item.session_id" class="space-y-3 rounded-lg border bg-card p-4">
              <div class="flex flex-wrap items-center gap-3">
                <span class="min-w-0 flex-1"><span class="block truncate font-medium">{{ guardName(item) }}</span><span class="block text-xs text-muted-foreground">{{ item.connected ? '对方还连着，结束协助后才能解除' : `已经断开，拿掉过程后自动解除，最晚还有 ${timeLeft(item.until, now)}` }}</span></span>
                <button type="button" :class="action" @click="chat(item.session_id)">打开对话</button>
                <button v-if="!item.connected && releasing !== item.session_id" type="button" :class="action" @click="releasing = item.session_id">解除防护</button>
              </div>
              <div v-if="!item.connected && releasing === item.session_id" class="space-y-2 rounded-md border border-destructive/30 bg-destructive/10 p-3 text-sm">
                <p>解除后，她在这个对话里又能不问你就在这台服务器上跑编程工具、改设置、翻别的聊天。对方留下的话还在对话记录里，她仍然可能照着做。确认对方可信，或者已经不用这个对话了，再解除。</p>
                <div class="flex gap-2"><button type="button" class="rounded-md bg-destructive px-3 py-1.5 text-sm font-medium text-destructive-foreground hover:bg-destructive/90" :disabled="busy" @click="unguard(item.session_id)">我清楚了，解除</button><button type="button" :class="action" @click="releasing = ''">先不解除</button></div>
              </div>
            </div>
          </section>
          <section v-if="devices.length" class="space-y-2">
            <h2 class="text-sm font-medium text-muted-foreground">协助过的电脑</h2>
            <button v-for="item in devices" :key="item.id" type="button" class="flex w-full items-center gap-3 rounded-lg border bg-card p-4 text-left hover:bg-muted/50" :class="item.id === picked && 'border-primary'" :aria-pressed="item.id === picked" @click="pick(item.id)">
              <Monitor class="h-4 w-4 shrink-0 text-muted-foreground" />
              <span class="min-w-0 flex-1"><span class="block truncate font-medium">{{ item.name || '新的协助' }}</span><span class="block truncate text-xs text-muted-foreground">{{ [item.info.os, `协助过 ${item.assists} 次`].filter(Boolean).join(' · ') }}</span></span>
              <span class="shrink-0 text-xs text-muted-foreground">{{ ago(item.last_seen) }}</span>
            </button>
          </section>
          <section v-if="unknown.length" class="space-y-2">
            <h2 class="text-sm font-medium text-muted-foreground">没认出电脑的记录</h2>
            <button v-for="item in unknown" :key="item.id" type="button" class="block w-full rounded-lg border bg-card p-4 text-left hover:bg-muted/50" :class="item.id === current && 'border-primary'" :aria-pressed="item.id === current" @click="open(item.id)">
              <span class="block truncate font-medium">{{ item.name || '新的协助' }}</span><span class="block truncate text-xs text-muted-foreground">{{ describe(item) }}</span>
            </button>
          </section>
        </div>

        <DevicePanel v-if="device" :key="device.id" :device="device" :assists="assists.filter((item) => item.device_id === picked && item.state !== 'waiting')" @close="close" @open="open" @again="create(device)" @changed="refresh" />
        <aside v-else-if="detail" class="space-y-4 rounded-lg border bg-card p-4 lg:sticky lg:top-0">
          <div class="flex items-start justify-between gap-2">
            <div class="min-w-0"><h2 class="truncate font-semibold">{{ detail.name || '新的协助' }}</h2><p class="text-xs text-muted-foreground">{{ describe(detail) }}</p>
              <button v-if="owner" type="button" class="text-xs underline underline-offset-2" @click="pick(owner.id)">这台电脑：{{ owner.name }}</button></div>
            <button type="button" class="rounded p-1 text-muted-foreground hover:bg-muted" aria-label="关闭详情" @click="close"><X class="h-4 w-4" /></button>
          </div>
          <dl v-if="Object.keys(detail.info).length" class="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-sm">
            <template v-for="(value, key) in detail.info" :key="key"><dt class="text-muted-foreground">{{ labels[key] || key }}</dt><dd class="break-all">{{ value }}</dd></template>
          </dl>
          <PairCard v-if="detail.state === 'waiting'" :assist="detail" :now="now" />
          <LiveView v-if="detail.state === 'connected'" :key="detail.id" :assist="detail" @changed="refresh" />
          <div v-if="detail.state === 'connected'">
            <h3 class="mb-2 text-sm font-medium">对方现在给的权限</h3>
            <dl v-if="detail.allow" class="grid grid-cols-[1fr_auto] gap-x-3 gap-y-1 text-sm">
              <template v-for="[kind, label] in allowed" :key="kind"><dt :class="detail.allow[kind] === 'never' && 'text-muted-foreground'">{{ label }}</dt><dd :class="detail.allow[kind] === 'always' ? 'text-green-600' : detail.allow[kind] === 'ask' ? 'text-amber-600' : 'text-muted-foreground'">{{ levels[detail.allow[kind]] }}</dd></template>
            </dl>
            <p v-else class="text-sm text-muted-foreground">没连着，连上后才知道</p>
          </div>
          <SharePanel v-if="detail.state !== 'ended'" :key="`share-${detail.id}`" :assist="detail" @changed="refresh" />
          <div v-if="detail.state !== 'waiting'">
            <h3 class="mb-2 text-sm font-medium">操作记录</h3>
            <p v-if="!detail.ops?.length" class="text-sm text-muted-foreground">还没有操作</p>
            <ul v-else class="max-h-[50vh] space-y-2 overflow-y-auto">
              <li v-for="op in [...detail.ops].reverse()" :key="op.id" class="rounded-md border p-2.5 text-sm">
                <details>
                  <summary class="cursor-pointer list-none">
                    <span class="flex justify-between gap-2"><span class="min-w-0 truncate font-medium">{{ op.title }}</span><span class="shrink-0 text-xs text-muted-foreground">{{ clock(op.created_at) }}</span></span>
                    <span class="text-xs" :class="tone(op)">{{ opStatus(op) }}</span>
                  </summary>
                  <div class="mt-2 space-y-2 text-xs">
                    <p v-if="op.who">{{ op.who }} 让做的</p>
                    <p v-if="op.reason">原因：{{ op.reason }}</p>
                    <p v-if="op.impact">影响：{{ op.impact }}</p>
                    <p v-if="did(op)">{{ did(op) }}</p>
                    <pre v-if="op.args.command || op.args.path || wanted(op)" class="whitespace-pre-wrap break-all rounded bg-muted p-2 font-mono">{{ op.args.command || op.args.path || `要：${wanted(op)}` }}</pre>
                    <pre v-if="op.text && op.kind !== 'request'" class="max-h-60 overflow-auto whitespace-pre-wrap break-all rounded bg-muted p-2 font-mono">{{ op.text }}</pre>
                    <button v-if="op.image" type="button" class="underline" @click="show(op.id)">看截图</button>
                  </div>
                </details>
              </li>
            </ul>
          </div>
          <div class="flex flex-wrap gap-2 border-t pt-4">
            <button v-if="detail.session_id" type="button" :class="action" @click="chat(detail.session_id)">打开对话</button>
            <button v-if="detail.state !== 'waiting'" type="button" :class="action" @click="download">导出记录</button>
            <button v-if="detail.state !== 'ended'" type="button" class="rounded-md bg-destructive px-3 py-1.5 text-sm font-medium text-destructive-foreground hover:bg-destructive/90" :disabled="busy" @click="act('end')">{{ sure === 'end' ? '确定结束？' : '结束协助' }}</button>
            <button v-else type="button" :class="[action, 'text-destructive']" :disabled="busy" @click="act('delete')">{{ sure === 'delete' ? '确定删除？' : '删除记录' }}</button>
          </div>
        </aside>
      </div>
    </div>

    <AssistCreate v-if="creating" :again="again" @close="creating = false" @created="created" />
    <div v-if="picture" class="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-6" role="dialog" aria-label="截图" @click="hide"><img :src="picture" alt="对方的屏幕截图" class="max-h-full max-w-full rounded" /></div>
  </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { Download, Monitor, Plus, X } from 'lucide-vue-next'
import AssistCreate from './AssistCreate.vue'
import DevicePanel from './DevicePanel.vue'
import LiveView from './LiveView.vue'
import PairCard from './PairCard.vue'
import PermissionOverview from './PermissionOverview.vue'
import SharePanel from './SharePanel.vue'
import { failureReason, useRouter } from '../host'
import { allowed, assistImage, assistReport, deleteAssist, did, endAssist, getAssist, levels, listAssists, opStatus, releaseGuard, timeLeft, wanted, type Assist, type AssistDevice, type AssistGuard, type AssistOp } from '../assist'

const router = useRouter()
const action = 'rounded-md border px-3 py-1.5 text-sm font-medium hover:bg-muted'
const labels: Record<string, string> = { os: '系统', user: '当前账号', computer: '电脑名', memory: '内存', admin: '管理员权限', notice: '注意', version: '程序版本' }
const assists = ref<Assist[]>([])
const devices = ref<AssistDevice[]>([])
const guards = ref<AssistGuard[]>([])
const overview = ref<InstanceType<typeof PermissionOverview>>()
const releasing = ref('')
const picked = ref('')
const again = ref<{ device: AssistDevice; last?: Assist }>()
const detail = ref<Assist | null>(null)
const current = ref('')
const loaded = ref(false)
const creating = ref(false)
const busy = ref(false)
const error = ref('')
const sure = ref('')
const picture = ref('')
const now = ref(Date.now() / 1000)
const groups = computed(() => [
  { title: '进行中', items: assists.value.filter((item) => item.state === 'connected') },
  { title: '等待连接', items: assists.value.filter((item) => item.state === 'waiting') },
].filter((group) => group.items.length))

// 结束的按电脑收着；旧版程序不带编号，单独列
const unknown = computed(() => assists.value.filter((item) => item.state === 'ended' && !devices.value.some((one) => one.id === item.device_id)))
const device = computed(() => devices.value.find((item) => item.id === picked.value))
const owner = computed(() => devices.value.find((item) => item.id === detail.value?.device_id && detail.value.state !== 'waiting'))

const ago = (time: number) => {
  const days = Math.floor((now.value - time) / 86400)
  return days < 1 ? '一天内' : `${days} 天前`
}
const clock = (time: number) => new Date(time * 1000).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
const tone = (op: AssistOp) => op.state === 'done' ? 'text-green-600' : ['failed', 'refused'].includes(op.state) ? 'text-destructive' : ['queued', 'sent'].includes(op.state) ? 'text-amber-600' : 'text-muted-foreground'
function describe(item: Assist) {
  const state = item.state === 'ended' ? `已结束 · ${item.end_reason}` : item.state === 'waiting' ? '等待对方连接' : item.live ? `已连接 · ${{ watch: '正在看画面', control: '正在操控', program: '程序在操作' }[item.live.purpose]}${item.live.who ? `（${item.live.who}）` : ''}` : item.online ? '已连接' : '暂时没连着，可能睡眠或断网了'
  return [state, item.info.os].filter(Boolean).join(' · ')
}

let asking = 0  // 只认最后一次读的：晚到的旧结果会盖掉刚做的事
let waiting = false
async function refresh() {
  const mine = ++asking
  waiting = true
  void overview.value?.load()
  try {
    const list = await listAssists()
    if (mine !== asking) return
    assists.value = list.assists
    devices.value = list.devices
    guards.value = list.guards
    const id = current.value
    if (id) {
      const found = await getAssist(id)
      if (mine !== asking) return
      if (current.value === id) detail.value = found
    }
    error.value = ''
  } catch (err) {
    if (mine === asking) error.value = failureReason(err, '读不到协助列表')
  } finally {
    if (mine === asking) waiting = false
    loaded.value = true
  }
}
function create(on?: AssistDevice) {
  again.value = on && { device: on, last: assists.value.find((item) => item.device_id === on.id) }
  creating.value = true
}
function created(id: string) {
  creating.value = false
  open(id)
}
function pick(id: string) {
  close()
  picked.value = id
}
function open(id: string) {
  picked.value = ''
  current.value = id
  detail.value = null
  sure.value = ''
  void refresh()
}
function close() {
  current.value = ''
  picked.value = ''
  detail.value = null
}
async function act(what: 'end' | 'delete') {
  if (sure.value !== what) { sure.value = what; return }
  sure.value = ''
  busy.value = true
  try {
    if (what === 'end') await endAssist(current.value)
    else { await deleteAssist(current.value); close() }
    await refresh()
  } catch (err) {
    error.value = failureReason(err, '没成功，稍后再试')
  } finally {
    busy.value = false
  }
}
function guardName(item: AssistGuard) {
  return assists.value.find((one) => one.session_id === item.session_id)?.name || `对话 ${item.session_id}`
}
async function unguard(session: string) {
  busy.value = true
  try {
    await releaseGuard(session)
    releasing.value = ''
    await refresh()
  } catch (err) {
    error.value = failureReason(err, '没解除成，稍后再试')
  } finally {
    busy.value = false
  }
}
function chat(session: string) {
  void router.push(`/chat/${session}`)
}
function download() {
  if (!detail.value) return
  const url = URL.createObjectURL(new Blob([assistReport(detail.value)], { type: 'text/plain;charset=utf-8' }))
  Object.assign(document.createElement('a'), { href: url, download: `远程协助-${detail.value.name}.txt` }).click()
  URL.revokeObjectURL(url)
}
async function show(op: string) {
  try {
    picture.value = URL.createObjectURL(await assistImage(current.value, op))
  } catch (err) {
    error.value = failureReason(err, '截图读不出来')
  }
}
function hide() {
  URL.revokeObjectURL(picture.value)
  picture.value = ''
}

let timer = 0
let ticks = 0
onMounted(() => {
  void refresh()
  timer = window.setInterval(() => {
    now.value = Date.now() / 1000
    if (++ticks % 3 === 0 && !document.hidden && !waiting) void refresh()
  }, 1000)
})
onBeforeUnmount(() => {
  window.clearInterval(timer)
  if (picture.value) hide()
})
</script>

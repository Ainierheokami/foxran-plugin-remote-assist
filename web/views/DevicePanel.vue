<template>
  <aside class="space-y-4 rounded-lg border bg-card p-4 lg:sticky lg:top-0">
    <div class="flex items-start justify-between gap-2">
      <form v-if="editing" class="flex min-w-0 flex-1 gap-2" @submit.prevent="save" @keydown.esc="editing = false">
        <input v-model="name" aria-label="电脑名字" maxlength="40" autofocus class="min-w-0 flex-1 rounded-md border border-input bg-background px-2 py-1 text-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring" />
        <button type="submit" :class="action" :disabled="busy || !name.trim()">保存</button>
      </form>
      <div v-else class="min-w-0">
        <h2 class="flex items-center gap-1 font-semibold"><span class="truncate">{{ device.name }}</span>
          <button type="button" class="rounded p-1 text-muted-foreground hover:bg-muted" aria-label="改名字" @click="rename"><Pencil class="h-3.5 w-3.5" /></button></h2>
        <p class="text-xs text-muted-foreground">协助过 {{ device.assists }} 次 · 上次连接 {{ day(device.last_seen) }}</p>
      </div>
      <button type="button" class="rounded p-1 text-muted-foreground hover:bg-muted" aria-label="关闭详情" @click="emit('close')"><X class="h-4 w-4" /></button>
    </div>
    <dl class="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-sm">
      <template v-for="[key, label] in shown" :key="key"><dt class="text-muted-foreground">{{ label }}</dt><dd class="break-all">{{ device.info[key] }}</dd></template>
    </dl>
    <div>
      <h3 class="mb-2 text-sm font-medium">以前的协助</h3>
      <p v-if="!assists.length" class="text-sm text-muted-foreground">记录满 30 天，已经清掉了</p>
      <ul v-else class="max-h-[45vh] space-y-2 overflow-y-auto">
        <li v-for="item in assists" :key="item.id"><button type="button" class="w-full rounded-md border p-2.5 text-left text-sm hover:bg-muted/50" @click="emit('open', item.id)">
          <span class="flex justify-between gap-2"><span class="truncate font-medium">{{ day(item.connected_at || item.created_at) }}</span></span>
          <span class="text-xs text-muted-foreground">{{ item.state === 'ended' ? item.end_reason : '进行中' }}</span>
        </button></li>
      </ul>
    </div>
    <p v-if="error" role="alert" class="text-sm text-destructive">{{ error }}</p>
    <div class="flex flex-wrap gap-2 border-t pt-4">
      <button type="button" class="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:bg-primary/90" @click="emit('again')">再次协助</button>
      <button type="button" :class="[action, 'text-destructive']" :disabled="busy" @click="remove">{{ sure ? '连同所有记录删除？' : '删除这台电脑' }}</button>
    </div>
  </aside>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { Pencil, X } from 'lucide-vue-next'
import { failureReason } from '../host'
import { deleteDevice, renameDevice, type Assist, type AssistDevice } from '../assist'

const props = defineProps<{ device: AssistDevice; assists: Assist[] }>()
const emit = defineEmits<{ close: []; open: [id: string]; again: []; changed: [] }>()
const action = 'rounded-md border px-3 py-1.5 text-sm font-medium hover:bg-muted'
const labels: [string, string][] = [['os', '系统'], ['computer', '电脑名'], ['user', '账号']]
const shown = computed(() => labels.filter(([key]) => props.device.info[key]))
const editing = ref(false)
const name = ref('')
const busy = ref(false)
const sure = ref(false)
const error = ref('')
const day = (time: number) => new Date(time * 1000).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false })

function rename() {
  name.value = props.device.name
  editing.value = true
}
async function run(work: () => Promise<unknown>) {
  busy.value = true
  error.value = ''
  try {
    await work()
    emit('changed')
  } catch (err) {
    error.value = failureReason(err, '没成功，稍后再试')
  } finally {
    busy.value = false
  }
}
async function save() {
  await run(() => renameDevice(props.device.id, name.value.trim()))
  if (!error.value) editing.value = false
}
async function remove() {
  if (!sure.value) { sure.value = true; return }
  sure.value = false
  await run(() => deleteDevice(props.device.id))
}
</script>

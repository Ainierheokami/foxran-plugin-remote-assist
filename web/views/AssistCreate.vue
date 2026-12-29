<template>
  <div class="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4" role="dialog" aria-modal="true" aria-label="新建远程协助" @click.self="!made && emit('close')" @keydown.esc="emit('close')">
    <div class="max-h-full w-full max-w-md overflow-y-auto rounded-lg border bg-card p-5">
      <div class="mb-4 flex items-center justify-between">
        <h2 class="text-lg font-semibold">{{ made ? '把这段发给对方' : again ? `再次协助：${again.device.name}` : '新建协助' }}</h2>
        <button type="button" class="rounded p-1 text-muted-foreground hover:bg-muted" aria-label="关闭" @click="emit('close')"><X class="h-4 w-4" /></button>
      </div>

      <form v-if="!made" class="space-y-4" @submit.prevent="submit">
        <label v-if="!again" class="block space-y-1.5"><span class="text-sm font-medium">这是谁的电脑</span>
          <input v-model="name" :class="field" maxlength="40" placeholder="王先生的电脑" autofocus /></label>
        <label class="block space-y-1.5"><span class="text-sm font-medium">你的名字</span>
          <input v-model="operator" :class="field" maxlength="30" placeholder="对方会看到是谁要连" /></label>
        <fieldset class="space-y-1.5"><legend class="text-sm font-medium">最长时间</legend>
          <div class="grid grid-cols-3 gap-2">
            <button v-for="item in times" :key="item.minutes" type="button" :aria-pressed="minutes === item.minutes" :class="[choice, minutes === item.minutes && chosen]" @click="minutes = item.minutes">{{ item.label }}</button>
          </div></fieldset>
        <p class="text-xs text-muted-foreground">能看什么、能不能运行命令和改文件，由对方在自己电脑上选，随时能改</p>
        <p v-if="error" role="alert" class="text-sm text-destructive">{{ error }}</p>
        <button type="submit" :disabled="busy || !name.trim() || !operator.trim()" class="h-10 w-full rounded-md bg-primary text-sm font-medium text-primary-foreground hover:bg-primary/90 disabled:opacity-50">{{ busy ? '正在生成…' : '生成配对码' }}</button>
      </form>

      <div v-else class="space-y-4">
        <div class="rounded-md border bg-muted/50 py-5 text-center font-mono text-2xl font-semibold tracking-wider">{{ made.code }}</div>
        <p class="text-center text-sm text-muted-foreground" aria-live="polite">
          <template v-if="state === 'waiting'">等待对方连接，配对码 {{ timeLeft(made.code_expires, now) }} 后失效</template>
          <span v-else-if="state === 'connected'" class="font-medium text-green-600">对方已连接</span>
          <template v-else>配对码已经失效，重新建一个</template>
        </p>
        <p class="whitespace-pre-line break-words rounded-md border p-3 text-sm">{{ made.invite }}</p>
        <button v-if="state !== 'connected'" type="button" class="h-10 w-full rounded-md bg-primary text-sm font-medium text-primary-foreground hover:bg-primary/90" @click="copy">{{ copied ? '已复制' : '复制整段说明' }}</button>
        <button v-else type="button" class="h-10 w-full rounded-md bg-primary text-sm font-medium text-primary-foreground hover:bg-primary/90" @click="emit('chat', made.session_id)">打开对话</button>
        <p class="text-xs text-muted-foreground">配对码只在这里显示一次，只能用一次，只私下发给电脑主人。程序没有签名，对方的 Windows 可能弹蓝色提示，点「更多信息」再点「仍要运行」。</p>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { X } from 'lucide-vue-next'
import { copyText, failureReason } from '../host'
import { createAssist, timeLeft, type Assist, type AssistDevice } from '../assist'

const props = defineProps<{ now: number; assists: Assist[]; again?: { device: AssistDevice; last?: Assist } }>()
const emit = defineEmits<{ close: []; created: []; chat: [session: string] }>()
const field = 'w-full rounded-md border border-input bg-background px-3 py-2 text-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring'
const choice = 'rounded-md border px-2 py-2 text-sm hover:bg-muted'
const chosen = 'border-primary ring-1 ring-primary'
const times = [{ minutes: 30, label: '30 分钟' }, { minutes: 120, label: '2 小时' }, { minutes: 480, label: '8 小时' }]
// 再次协助：沿用这台电脑上次的时长
const last = props.again?.last
const name = ref(props.again?.device.name || '')
const operator = ref(localStorage.getItem('remote-assist-operator') || '')
const minutes = ref(last?.minutes || 120)
const busy = ref(false)
const error = ref('')
const copied = ref(false)
const made = ref<(Assist & { code: string; invite: string }) | null>(null)
const state = computed(() => props.assists.find((item) => item.id === made.value?.id)?.state || made.value?.state)
async function submit() {
  busy.value = true
  error.value = ''
  try {
    made.value = await createAssist({ name: name.value.trim(), operator: operator.value.trim(), minutes: minutes.value, device_id: props.again?.device.id || '', origin: window.location.origin })
    localStorage.setItem('remote-assist-operator', operator.value.trim())
    emit('created')
  } catch (err) {
    error.value = failureReason(err, '没建成，稍后再试')
  } finally {
    busy.value = false
  }
}

async function copy() {
  copied.value = await copyText(made.value!.invite)
  window.setTimeout(() => { copied.value = false }, 2000)
}
</script>

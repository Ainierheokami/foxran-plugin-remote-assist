<template>
  <div class="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4" role="dialog" aria-modal="true" aria-label="新建远程协助" @click.self="emit('close')" @keydown.esc="emit('close')">
    <div class="max-h-full w-full max-w-md overflow-y-auto rounded-lg border bg-card p-5">
      <div class="mb-4 flex items-center justify-between">
        <h2 class="text-lg font-semibold">{{ again ? `再次协助：${again.device.name}` : '新建协助' }}</h2>
        <button type="button" class="rounded p-1 text-muted-foreground hover:bg-muted" aria-label="关闭" @click="emit('close')"><X class="h-4 w-4" /></button>
      </div>

      <form class="space-y-4" @submit.prevent="submit">
        <fieldset class="space-y-1.5"><legend class="text-sm font-medium">最长时间</legend>
          <div class="grid grid-cols-3 gap-2">
            <button v-for="item in times" :key="item.minutes" type="button" :aria-pressed="minutes === item.minutes" :class="[choice, minutes === item.minutes && chosen]" @click="minutes = item.minutes">{{ item.label }}</button>
          </div></fieldset>
        <p class="text-xs text-muted-foreground">能看什么、能不能运行命令和改文件，由对方在自己电脑上选，随时能改。连上以后自动显示对方的电脑名</p>
        <p v-if="error" role="alert" class="text-sm text-destructive">{{ error }}</p>
        <button type="submit" :disabled="busy" class="h-10 w-full rounded-md bg-primary text-sm font-medium text-primary-foreground hover:bg-primary/90 disabled:opacity-50">{{ busy ? '正在生成…' : '生成地址' }}</button>
      </form>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import { X } from 'lucide-vue-next'
import { failureReason } from '../host'
import { createAssist, type Assist, type AssistDevice } from '../assist'

const props = defineProps<{ again?: { device: AssistDevice; last?: Assist } }>()
const emit = defineEmits<{ close: []; created: [id: string] }>()
const choice = 'rounded-md border px-2 py-2 text-sm hover:bg-muted'
const chosen = 'border-primary ring-1 ring-primary'
const times = [{ minutes: 30, label: '30 分钟' }, { minutes: 120, label: '2 小时' }, { minutes: 480, label: '8 小时' }]
// 再次协助：沿用这台电脑上次的时长
const last = props.again?.last
const minutes = ref(last?.minutes || 120)
const busy = ref(false)
const error = ref('')
async function submit() {
  busy.value = true
  error.value = ''
  try {
    const made = await createAssist({ name: props.again?.device.name || '', minutes: minutes.value, device_id: props.again?.device.id || '', origin: window.location.origin })
    emit('created', made.id)
  } catch (err) {
    error.value = failureReason(err, '没建成，稍后再试')
  } finally {
    busy.value = false
  }
}
</script>

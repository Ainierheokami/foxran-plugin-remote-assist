<template>
  <div class="space-y-2">
    <div class="flex items-center justify-between gap-2">
      <h3 class="flex min-w-0 items-center gap-2 text-sm font-medium"><span class="h-2 w-2 shrink-0 rounded-full" :class="live.paused || live.state !== 'ready' ? 'bg-amber-500' : 'bg-red-500'" /><span class="truncate">{{ live.doing || '实时操控' }}</span></h3>
      <button type="button" class="shrink-0 rounded-md border px-2.5 py-1 text-xs font-medium text-destructive hover:bg-muted" :disabled="stopping" @click="stop">停止操控</button>
    </div>
    <p class="text-xs text-muted-foreground">{{ says }}</p>
    <div v-if="picture" :class="large ? 'fixed inset-0 z-50 flex items-center justify-center bg-black/80 p-4' : ''" :role="large ? 'dialog' : undefined" :aria-label="large ? '对方的屏幕' : undefined">
      <button type="button" class="relative block max-h-full overflow-hidden rounded-md border bg-black" :aria-label="large ? '缩小' : '放大看'" :title="large ? '点一下缩小' : '点一下放大'" @click="large = !large">
        <img :src="picture" alt="对方的屏幕" class="block max-w-full" :class="large ? 'max-h-[calc(100vh-2rem)]' : ''" />
        <span v-if="cursor" class="pointer-events-none absolute h-3 w-3 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-white bg-red-500/70 shadow" :style="{ left: `${cursor[0] * 100}%`, top: `${cursor[1] * 100}%` }" />
      </button>
    </div>
    <p v-if="error" role="alert" class="text-xs text-destructive">{{ error }}</p>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { failureReason } from '../host'
import { liveFrame, stopLive, type AssistLive } from '../assist'

const props = defineProps<{ assist: string; live: AssistLive }>()
const emit = defineEmits<{ changed: [] }>()
const picture = ref('')
const cursor = ref<[number, number]>()
const large = ref(false)
const stopping = ref(false)
const error = ref('')
const says = computed(() => {
  const { state, paused, control } = props.live
  if (state === 'calling' || state === 'asking') return '等对方同意'
  if (state === 'lost') return '对方断线了，等它连回来'
  if (paused) return { user: '对方正在自己用键盘鼠标，停手 3 秒后继续', button: '对方点了暂停', secure: '停在管理员确认或锁屏上' }[paused] || '暂停中'
  return control ? '画面只在这里看，不会存下来' : '只看，没有操作键盘鼠标'
})

let going = true
const rest = (ms: number) => new Promise((done) => window.setTimeout(done, ms))

/** 一张接一张地要。慢的网自然就少几张，不会越攒越旧。 */
async function follow() {
  let after = 0
  while (going) {
    if (document.hidden) { await rest(500); continue }
    try {
      const got = await liveFrame(props.assist, after)
      if (!going) return
      if (got) {
        const old = picture.value
        picture.value = URL.createObjectURL(got.image)
        if (old) window.setTimeout(() => URL.revokeObjectURL(old), 500)
        cursor.value = got.cursor
        after = got.frame
      }
      error.value = ''
    } catch (err: any) {
      if (!going) return
      if (err?.response?.status === 404) { emit('changed'); await rest(1500); continue }
      error.value = '画面断了一下，正在重试'
      await rest(2000)
    }
  }
}
async function stop() {
  stopping.value = true
  try {
    await stopLive(props.assist)
    emit('changed')
  } catch (err) {
    error.value = failureReason(err, '没停成，再试一次')
  } finally {
    stopping.value = false
  }
}
const keys = (event: KeyboardEvent) => { if (event.key === 'Escape') large.value = false }
onMounted(() => {
  window.addEventListener('keydown', keys)
  void follow()
})
onBeforeUnmount(() => {
  going = false
  window.removeEventListener('keydown', keys)
  if (picture.value) URL.revokeObjectURL(picture.value)
})
</script>

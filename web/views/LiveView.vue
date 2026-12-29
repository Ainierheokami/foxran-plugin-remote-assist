<template>
  <!-- 正在操控：一直显示 -->
  <div v-if="control" class="space-y-2">
    <div class="flex items-center justify-between gap-2">
      <h3 class="flex min-w-0 items-center gap-2 text-sm font-medium"><span class="h-2 w-2 shrink-0 rounded-full" :class="live!.paused || live!.state !== 'ready' ? 'bg-amber-500' : 'bg-red-500'" /><span class="truncate">{{ live!.doing || '实时操控' }}</span></h3>
      <button type="button" class="shrink-0 rounded-md border px-2.5 py-1 text-xs font-medium text-destructive hover:bg-muted" :disabled="stopping" @click="stop">停止操控</button>
    </div>
    <p class="text-xs text-muted-foreground">{{ says }}</p>
    <LivePicture v-if="picture" v-model:large="large" :src="picture" :cursor="cursor" />
    <p v-if="error" role="alert" class="text-xs text-destructive">{{ error }}</p>
  </div>

  <!-- 只看：默认不开，点了才向对方要 -->
  <div v-else class="space-y-2">
    <div class="flex w-full items-center justify-between gap-2 sm:w-80">
      <h3 class="text-sm font-medium">对方的画面</h3>
      <button v-if="watching" type="button" class="shrink-0 rounded-md border px-2.5 py-1 text-xs font-medium hover:bg-muted" @click="leave">不看了</button>
    </div>
    <LivePicture v-if="watching && picture" v-model:large="large" thumbnail :src="picture" :cursor="cursor" />
    <div v-else class="flex aspect-video w-full items-center justify-center rounded-md border bg-muted/50 sm:w-80">
      <p v-if="watching" role="status" class="px-4 text-center text-sm text-muted-foreground">{{ says }}</p>
      <button v-else type="button" class="rounded-md border bg-background px-3 py-1.5 text-sm font-medium hover:bg-muted disabled:opacity-50 disabled:hover:bg-background" :disabled="!!blocked" @click="watchIt">{{ error ? '再试一次' : '看画面' }}</button>
    </div>
    <p v-if="error" role="alert" class="text-xs text-destructive">{{ error }}</p>
    <p v-if="!watching || picture" class="text-xs text-muted-foreground">{{ watching ? says : blocked || hint }}</p>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import LivePicture from './LivePicture.vue'
import { failureReason } from '../host'
import { leaveLive, liveFrame, stopLive, watchLive, type Assist } from '../assist'

const props = defineProps<{ assist: Assist }>()
const emit = defineEmits<{ changed: [] }>()
const picture = ref('')
const cursor = ref<[number, number]>()
const large = ref(false)
const stopping = ref(false)
const error = ref('')
const visible = ref(!document.hidden)
const watching = ref(false)  // 点过「看画面」。只记在这里，下次打开还是不看
const asked = ref(false)  // 要画面的请求已经有回音，这之后读到的 watch_error 才是这一次的

const live = computed(() => props.assist.live)
const control = computed(() => !!live.value && live.value.purpose !== 'watch')
const blocked = computed(() => {
  const { allow, online } = props.assist
  if (allow?.screenshot === 'never') return '对方没给看屏幕'
  return !online || !allow ? '对方的电脑没连着，连上后才能看' : ''
})
const hint = computed(() => live.value?.state === 'ready' || props.assist.allow?.screenshot === 'always' ? '对方已允许，直接能看' : '对方会先收到询问')
const says = computed(() => {
  if (!live.value) return '正在接通对方的电脑'
  const { state, paused, purpose, control: hands } = live.value
  if (state === 'calling' && purpose === 'watch') return '正在接通对方的电脑'
  if (state === 'calling' || state === 'asking') return purpose === 'watch' ? '对方那边弹了询问，等对方同意' : '等对方同意'
  if (state === 'lost') return '对方断线了，等它连回来'
  if (purpose === 'watch') return picture.value ? '画面只在这里看，不会存下来' : '正在取画面'
  if (paused) return { user: '对方正在自己用键盘鼠标，停手 3 秒后继续', button: '对方点了暂停', secure: '停在管理员确认或锁屏上' }[paused] || '暂停中'
  return hands ? '画面只在这里看，不会存下来' : '只看，没有操作键盘鼠标'
})

/** 一张接一张地要。慢的网自然就少几张，不会越攒越旧。 */
async function follow(signal: AbortSignal) {
  const rest = (ms: number) => new Promise((done) => window.setTimeout(done, ms))
  let after = 0
  while (!signal.aborted) {
    try {
      const got = await liveFrame(props.assist.id, after, signal)
      if (signal.aborted) return
      error.value = ''
      if (!got) continue
      const old = picture.value
      picture.value = URL.createObjectURL(got.image)
      if (old) window.setTimeout(() => URL.revokeObjectURL(old), 500)
      cursor.value = got.cursor
      after = got.frame
      if (!control.value) await rest(400)  // 缩略图一秒两张就够，别的程序要得快时不跟着快
    } catch (err: any) {
      if (signal.aborted) return
      if (err?.response?.status === 404) emit('changed')
      else error.value = '画面断了一下，正在重试'
      await rest(2000)
    }
  }
}
function drop() {
  if (picture.value) URL.revokeObjectURL(picture.value)
  picture.value = ''
  cursor.value = undefined
}

// 换了一场就从头要，手上的旧图留到新图来
let fetching: AbortController | undefined
watch(() => visible.value && (control.value || watching.value) && live.value?.id, (id) => {
  fetching?.abort()
  fetching = undefined
  if (id) void follow((fetching = new AbortController()).signal)
}, { immediate: true })
watch(() => visible.value && (control.value || watching.value), (on) => { if (!on) drop() })
watch(() => control.value || watching.value, (on) => { if (!on) large.value = false })

// 没有场次了：可能是正在换成操控的那场，等一会儿还没有就算停了
let gone = 0
watch(() => [props.assist, visible.value] as const, () => {
  if (!watching.value || !asked.value || live.value || !visible.value) {
    window.clearTimeout(gone)
    gone = 0
  } else if (props.assist.watch_error) close(props.assist.watch_error)
  else gone ||= window.setTimeout(() => close('画面停了'), 7000)
})
function close(reason = '') {
  window.clearTimeout(gone)
  gone = 0
  watching.value = asked.value = false
  error.value = reason
}

let mounted = true
let turn = 0
const giveUp = () => leaveLive(props.assist.id).catch(() => {})  // 没送到也不要紧，没人看一会儿就自己停
async function watchIt() {
  const mine = ++turn
  error.value = ''
  watching.value = true
  try {
    await watchLive(props.assist.id)
    if (!mounted || (mine === turn && !watching.value)) return void giveUp()  // 还没回话就不看了
    if (mine !== turn) return
    emit('changed')
    asked.value = true
  } catch (err) {
    if (mine === turn && watching.value) close(failureReason(err, '没要到画面，稍后再试'))
  }
}
async function leave() {
  close()
  await giveUp()
  emit('changed')
}
async function stop() {
  stopping.value = true
  try {
    await stopLive(props.assist.id)
    emit('changed')
  } catch (err) {
    error.value = failureReason(err, '没停成，再试一次')
  } finally {
    stopping.value = false
  }
}

const seen = () => {
  visible.value = !document.hidden
  if (visible.value) emit('changed')
}
onMounted(() => document.addEventListener('visibilitychange', seen))
onBeforeUnmount(() => {
  mounted = false
  document.removeEventListener('visibilitychange', seen)
  fetching?.abort()
  window.clearTimeout(gone)
  drop()
  if (watching.value) void giveUp()
})
</script>

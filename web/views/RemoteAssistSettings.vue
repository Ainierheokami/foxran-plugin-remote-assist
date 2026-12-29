<template>
  <div class="foxran-ra">
    <div class="space-y-4 p-4 md:p-6">
      <header class="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 class="text-lg font-semibold">远程协助</h3>
          <p class="mt-1 text-sm text-muted-foreground">保存后，下一次新建协助时生效。</p>
        </div>
        <div class="flex gap-2">
          <slot name="header-actions" />
          <button type="button" :class="button" :disabled="busy" @click="load">刷新</button>
          <button type="button" class="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:bg-primary/90 disabled:opacity-50" :disabled="busy || !dirty" @click="save">保存</button>
        </div>
      </header>
      <p v-if="error" role="alert" class="rounded-md border border-destructive/30 bg-destructive/10 p-3 text-sm text-destructive">{{ error }}</p>

      <form v-if="config" class="max-w-xl space-y-5" @submit.prevent="save">
        <label class="block space-y-1.5"><span class="text-sm font-medium">对方打开的网址</span>
          <input v-model="config.site_url" :class="field" placeholder="https://help.example.com" @input="dirty = true" />
          <span class="block text-xs text-muted-foreground">发给对方的地址用它开头。留空时，网页上新建用网页当时的地址，聊天里发起用「服务端」设置里的外部访问地址</span>
          <span v-if="!dirty" class="block text-xs" :class="problem ? 'text-amber-600' : 'text-muted-foreground'">{{ problem ? `聊天里现在发起不了。${problem}` : `聊天里发起会用 ${site}` }}</span></label>
        <label class="block space-y-1.5"><span class="text-sm font-medium">协助人名字</span>
          <input v-model="config.operator" :class="field" maxlength="30" placeholder="Foxran 助手" @input="dirty = true" />
          <span class="block text-xs text-muted-foreground">对方在同意页看到是谁要连</span></label>
        <label class="block space-y-1.5"><span class="text-sm font-medium">聊天里发起，最长多少分钟</span>
          <input v-model.number="config.minutes" type="number" :min="range[0]" :max="range[1]" :class="field" @input="dirty = true" />
          <span class="block text-xs text-muted-foreground">{{ range[0] }} 到 {{ range[1] }}。她也可以按你说的时间来</span></label>
        <details class="rounded-md border p-3">
          <summary class="cursor-pointer text-sm font-medium">防捣乱的上限</summary>
          <p class="mt-1 text-xs text-muted-foreground">下载链接和配对入口谁都能碰到，这几项防有人乱试、占满。平时不用改</p>
          <div class="mt-3 grid gap-3 sm:grid-cols-2">
            <label v-for="item in limits" :key="item.key" class="block space-y-1.5"><span class="text-xs font-medium">{{ item.label }}</span>
              <input v-model.number="config[item.key]" type="number" :min="item.min" :max="item.max" :class="field" @input="dirty = true" />
              <span class="block text-xs text-muted-foreground">{{ item.min }} 到 {{ item.max }}，默认 {{ defaults[item.key] }}</span></label>
          </div>
        </details>
        <fieldset class="space-y-3 rounded-md border p-3">
          <legend class="px-1 text-sm font-medium">给本机程序用的画面</legend>
          <p class="text-xs text-muted-foreground">给同一台服务器上的 GameSight 之类的程序认图用。只有画面，不能操作；对方没给看屏幕权限就没有。这一组保存后马上生效。</p>
          <label class="flex items-center gap-2 text-sm"><input v-model="config.feed_enabled" type="checkbox" class="h-4 w-4" @change="dirty = true" />允许本机程序取画面</label>
          <template v-if="config.feed_enabled">
            <label class="flex items-start gap-2 text-sm"><input v-model="config.feed_lan" type="checkbox" class="mt-0.5 h-4 w-4 shrink-0" @change="dirty = true" />
              <span>局域网里的电脑也能取<span class="block text-xs text-muted-foreground">只放行内网地址，公网来的和经过反向代理转发的仍然不行</span></span></label>
            <div class="space-y-1 text-sm"><p class="font-medium">服务地址</p>
              <p class="text-xs text-muted-foreground">在同一台服务器上填 <code class="font-mono text-foreground">http://127.0.0.1:端口</code>，端口换成 Foxran 服务监听的那个，后面不带路径。不要填对外的网址，转发来的取不到画面</p></div>
            <div class="space-y-1.5 text-sm"><p class="font-medium">令牌</p>
              <template v-if="config.feed_token">
                <p class="break-all rounded-md border bg-muted/50 px-3 py-2 font-mono text-xs" :class="shown && 'select-all'">{{ shown ? config.feed_token : '••••••••••••••••' }}</p>
                <div class="flex flex-wrap gap-2">
                  <button type="button" :class="small" @click="shown = !shown">{{ shown ? '遮住' : '显示' }}</button>
                  <button type="button" :class="small" @click="copy">{{ copied || '复制令牌' }}</button>
                  <button type="button" :class="small" :disabled="busy" @click="renew">{{ sure ? '确定重新生成？' : '重新生成' }}</button>
                </div>
                <p v-if="sure" class="text-xs text-muted-foreground">旧的令牌马上失效，用着它的程序要换成新的</p>
              </template>
              <p v-else class="text-xs text-muted-foreground">保存后自动生成</p></div>
          </template>
        </fieldset>
        <div class="rounded-md border p-3 text-sm text-muted-foreground">
          网页上新建的协助是隐私会话，聊天内容到时整个删掉。在聊天里发起的，查到的内容会和平常的聊天一样留在那个聊天的记录里，在群里发起时群友也可能看到她说的结果。不管哪种，操作记录和截图都留 30 天。
        </div>
      </form>
    </div>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { copyText, failureReason, host } from '../host'

defineProps<{ currentFile?: string }>()

const API = '/v1/plugins/remote_assist/config'
const button = 'rounded-md border px-3 py-1.5 text-sm font-medium hover:bg-muted disabled:opacity-50'
const small = 'rounded-md border px-2.5 py-1 text-xs font-medium hover:bg-muted disabled:opacity-50'
const field = 'w-full rounded-md border border-input bg-background px-3 py-2 text-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring'
type Config = { site_url: string; operator: string; minutes: number; feed_enabled?: boolean; feed_lan?: boolean; feed_token?: string; [limit: string]: string | number | boolean | undefined }
const config = ref<Config | null>(null)
const defaults = ref<Partial<Config>>({})
const limits = ref<{ key: string; label: string; min: number; max: number }[]>([])
const range = ref([10, 480])
const site = ref('')
const problem = ref('')
const busy = ref(false)
const dirty = ref(false)
const error = ref('')
const shown = ref(false)
const copied = ref('')
const sure = ref(false)

async function run(work: Promise<{ data: any }>, failed: string) {
  busy.value = true
  error.value = ''
  try {
    const { data } = await work
    config.value = data.config
    sure.value = false
    defaults.value = data.defaults
    limits.value = data.limits
    range.value = data.minutes_range
    site.value = data.site
    problem.value = data.site_problem
    dirty.value = false
    return true
  } catch (err) {
    error.value = failureReason(err, failed)
    return false
  } finally {
    busy.value = false
  }
}
const load = () => run(host.api.get(API), '读不到设置，看看插件启用了没有')
async function save() {
  if (config.value && await run(host.api.post(API, { config: config.value }), '没存上，稍后再试')) host.ui.toast?.success('已保存')
}
async function copy() {
  copied.value = await copyText(config.value?.feed_token || '') ? '已复制' : '没复制成，点显示后手动选'
  window.setTimeout(() => { copied.value = '' }, 2000)
}
async function renew() {
  if (!sure.value) { sure.value = true; return }
  sure.value = false
  busy.value = true
  error.value = ''
  try {
    const { data } = await host.api.post('/v1/plugins/remote_assist/feed-token')
    if (config.value) config.value.feed_token = data.config.feed_token  // 别的没保存的改动留着
  } catch (err) {
    error.value = failureReason(err, '没换成，稍后再试')
  } finally {
    busy.value = false
  }
}

onMounted(load)
defineExpose({ load, save })
</script>

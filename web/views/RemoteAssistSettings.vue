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
          <span class="block text-xs text-muted-foreground">写进发给对方的下载说明里。留空时，网页上新建用网页当时的地址，聊天里发起用「服务端」设置里的外部访问地址</span>
          <span v-if="!dirty" class="block text-xs" :class="problem ? 'text-amber-600' : 'text-muted-foreground'">{{ problem ? `聊天里现在发起不了。${problem}` : `聊天里发起会用 ${site}` }}</span></label>
        <label class="block space-y-1.5"><span class="text-sm font-medium">协助人名字</span>
          <input v-model="config.operator" :class="field" maxlength="30" placeholder="留空用发起人的名字" @input="dirty = true" />
          <span class="block text-xs text-muted-foreground">聊天里发起时，对方看到是谁要连。网页上新建时另外填</span></label>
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
        <div class="rounded-md border p-3 text-sm text-muted-foreground">
          网页上新建的协助是隐私会话，聊天内容到时整个删掉。在聊天里发起的，查到的内容会和平常的聊天一样留在那个聊天的记录里，在群里发起时群友也可能看到她说的结果。不管哪种，操作记录和截图都留 30 天。
        </div>
      </form>
    </div>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { failureReason, host } from '../host'

defineProps<{ currentFile?: string }>()

const API = '/v1/plugins/remote_assist/config'
const button = 'rounded-md border px-3 py-1.5 text-sm font-medium hover:bg-muted disabled:opacity-50'
const field = 'w-full rounded-md border border-input bg-background px-3 py-2 text-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring'
type Config = { site_url: string; operator: string; minutes: number; [limit: string]: string | number }
const config = ref<Config | null>(null)
const defaults = ref<Partial<Config>>({})
const limits = ref<{ key: string; label: string; min: number; max: number }[]>([])
const range = ref([10, 480])
const site = ref('')
const problem = ref('')
const busy = ref(false)
const dirty = ref(false)
const error = ref('')

async function run(work: Promise<{ data: any }>, failed: string) {
  busy.value = true
  error.value = ''
  try {
    const { data } = await work
    config.value = data.config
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

onMounted(load)
defineExpose({ load, save })
</script>

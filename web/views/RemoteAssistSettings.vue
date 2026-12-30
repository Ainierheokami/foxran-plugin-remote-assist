<template>
  <div class="foxran-ra">
    <div class="space-y-4 p-4 md:p-6">
      <header class="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 class="text-lg font-semibold">远程协助</h3>
          <p class="mt-1 text-sm text-muted-foreground">保存后马上生效，连着的协助也一样。网址、名字和时长从下一次新建算起。</p>
        </div>
        <div class="flex gap-2">
          <slot name="header-actions" />
          <button type="button" :class="button" :disabled="busy" @click="load">刷新</button>
          <button type="button" class="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:bg-primary/90 disabled:opacity-50" :disabled="busy || !dirty" @click="save">保存</button>
        </div>
      </header>
      <p v-if="error" role="alert" class="rounded-md border border-destructive/30 bg-destructive/10 p-3 text-sm text-destructive">{{ error }}</p>

      <form v-if="config" class="grid max-w-xl items-start gap-4 xl:max-w-5xl xl:grid-cols-2" @submit.prevent="save">
        <div class="min-w-0 space-y-4">
          <section :class="group" aria-labelledby="ra-chat">
            <h4 id="ra-chat" class="font-medium">聊天里发起</h4>
            <div role="radiogroup" aria-labelledby="ra-start" class="space-y-2">
              <p id="ra-start" class="text-sm font-medium">谁能发起</p>
              <label v-for="[value, label, about] in starts" :key="value" class="flex items-start gap-2 text-sm"><input v-model="config.chat_start" type="radio" name="ra-start" :value="value" class="mt-0.5 h-4 w-4 shrink-0" @change="dirty = true" />
                <span>{{ label }}<span class="block text-xs text-muted-foreground">{{ about }}</span></span></label>
            </div>
            <label v-if="config.chat_start === 'listed'" class="block space-y-1.5"><span class="text-sm font-medium">指定的人</span>
              <textarea v-model="people" rows="3" :class="field" class="font-mono" placeholder="onebot:10001" @input="dirty = true" />
              <span class="block text-xs text-muted-foreground">一行一个，写成「平台:账号」</span></label>
            <fieldset class="space-y-4 border-t pt-4 disabled:opacity-50" :disabled="config.chat_start === 'off'">
              <div role="group" aria-labelledby="ra-kinds" class="space-y-2">
                <p id="ra-kinds" class="text-sm font-medium">能用哪些权限</p>
                <div class="grid gap-2 sm:grid-cols-2">
                  <label v-for="[kind, label] in allowed" :key="kind" class="flex items-center gap-2 text-sm"><input type="checkbox" class="h-4 w-4 shrink-0" :checked="config.chat_kinds?.includes(kind)" @change="allow(kind, ($event.target as HTMLInputElement).checked)" />{{ label }}</label>
                </div>
                <p class="text-xs text-muted-foreground">这里没勾的，对方给了她也用不了，正在跑的那一步要等它做完；勾了的，还是要对方在自己电脑上同意。操作键盘鼠标要先能看屏幕，两项会一起勾</p>
              </div>
              <label class="flex items-start gap-2 text-sm"><input v-model="config.owner_only" type="checkbox" class="mt-0.5 h-4 w-4 shrink-0" @change="dirty = true" />
                <span>只听发起的人<span class="block text-xs text-muted-foreground">在群里发起的就在群里做，别人插话她不照做。关掉后，群里的超管也能指挥</span></span></label>
              <label class="flex items-start gap-2 text-sm"><input v-model="config.to_private" type="checkbox" class="mt-0.5 h-4 w-4 shrink-0" @change="dirty = true" />
                <span>群里发起的搬到私聊里做<span class="block text-xs text-muted-foreground">不勾时，配对码和她查到的内容都发在群里，大家看得到。勾上后群里什么都不留，但她要主动私聊发起的人，有的平台（如 QQ）可能因此封号</span></span></label>
              <div role="radiogroup" aria-labelledby="ra-share" class="space-y-2">
                <p id="ra-share" class="text-sm font-medium">谁能把协助分享给别人</p>
                <label v-for="[value, label, about] in sharers" :key="value" class="flex items-start gap-2 text-sm"><input v-model="config.share" type="radio" name="ra-share" :value="value" class="mt-0.5 h-4 w-4 shrink-0" @change="dirty = true" />
                  <span>{{ label }}<span class="block text-xs text-muted-foreground">{{ about }}</span></span></label>
              </div>
              <label class="block space-y-1.5"><span class="text-sm font-medium">最长多少分钟</span>
                <input v-model.number="config.minutes" type="number" :min="range[0]" :max="range[1]" :class="field" @input="dirty = true" />
                <span class="block text-xs text-muted-foreground">{{ range[0] }} 到 {{ range[1] }}。她也可以按你说的时间来</span></label>
            </fieldset>
          </section>
          <section :class="group" aria-labelledby="ra-hands">
            <h4 id="ra-hands" class="font-medium">操作键盘鼠标的方式</h4>
            <label class="flex items-start gap-2 text-sm"><input v-model="config.hands" type="checkbox" class="mt-0.5 h-4 w-4 shrink-0" @change="dirty = true" />
              <span>交给专门的模型连着操作<span class="block text-xs text-muted-foreground">她说清要做什么，另一个只看屏幕、只动键鼠的模型连着做完，比她一步步来快好几倍，也省额度。它看不到你们的聊天；付款、发消息、删除这类事，或者拿不准时，会停下来交回给她。关掉就还是她自己一步步做</span></span></label>
            <template v-if="config.hands">
              <label class="block space-y-1.5"><span class="text-sm font-medium">用哪个模型</span>
                <select v-model="config.hands_model" :class="field" @change="dirty = true">
                  <option value="">自动（排在最前面的能看图的）</option>
                  <option v-if="config.hands_model && !models.includes(config.hands_model)" :value="config.hands_model">{{ config.hands_model }}（模型设置里没有）</option>
                  <option v-for="name in models" :key="name" :value="name">{{ name }}</option>
                </select>
                <span class="block text-xs text-muted-foreground">对方的画面会发给它。它用不了时，会换别的能看图的模型</span></label>
              <label class="block space-y-1.5"><span class="text-sm font-medium">想多深</span>
                <select v-model="config.hands_effort" :class="field" @change="dirty = true">
                  <option v-for="[value, label] in efforts" :key="value" :value="value">{{ label }}</option>
                </select></label>
            </template>
          </section>
          <section v-if="most" :class="group">
            <label class="block space-y-1.5"><span class="text-sm font-medium">最多同时连几台电脑</span>
              <input v-model.number="config.max_connected" type="number" :min="most.min" :max="most.max" :class="field" @input="dirty = true" />
              <span class="block text-xs text-muted-foreground">{{ most.min }} 到 {{ most.max }}，聊天里和网页上发起的一起算</span></label>
          </section>
        </div>
        <div class="min-w-0 space-y-4">
          <section :class="group" aria-labelledby="ra-site">
            <h4 id="ra-site" class="font-medium">对方看到的</h4>
            <label class="block space-y-1.5"><span class="text-sm font-medium">对方打开的网址</span>
              <input v-model="config.site_url" :class="field" placeholder="https://help.example.com" @input="dirty = true" />
              <span class="block text-xs text-muted-foreground">发给对方的地址用它开头。留空时，网页上新建用网页当时的地址，聊天里发起用「服务端」设置里的外部访问地址</span>
              <span v-if="!dirty" class="block text-xs" :class="problem ? 'text-amber-600' : 'text-muted-foreground'">{{ problem ? `聊天里现在发起不了。${problem}` : `聊天里发起会用 ${site}` }}</span></label>
            <label class="block space-y-1.5"><span class="text-sm font-medium">协助人名字</span>
              <input v-model="config.operator" :class="field" maxlength="30" placeholder="Foxran 助手" @input="dirty = true" />
              <span class="block text-xs text-muted-foreground">对方在同意页看到是谁要连</span></label>
          </section>
          <section :class="group" aria-labelledby="ra-feed">
            <h4 id="ra-feed" class="font-medium">给本机程序用的画面</h4>
            <p class="text-xs text-muted-foreground">给同一台服务器上的 GameSight 之类的程序认图用。对方没给看屏幕权限就没有。</p>
            <label class="flex items-center gap-2 text-sm"><input v-model="config.feed_enabled" type="checkbox" class="h-4 w-4" @change="dirty = true" />允许本机程序取画面</label>
            <template v-if="config.feed_enabled">
              <label class="flex items-start gap-2 text-sm"><input v-model="config.feed_lan" type="checkbox" class="mt-0.5 h-4 w-4 shrink-0" @change="dirty = true" />
                <span>局域网里的电脑也能取<span class="block text-xs text-muted-foreground">内网地址都放行，包括这台机器上的容器；经过反向代理转发的仍然不行</span></span></label>
              <label class="flex items-start gap-2 text-sm"><input v-model="config.feed_control" type="checkbox" class="mt-0.5 h-4 w-4 shrink-0" @change="dirty = true" />
                <span>也能操作对方选中的一个窗口<span class="block text-xs text-muted-foreground">比如让 GameSight 帮对方玩游戏。照对方给的键盘鼠标权限来，对方一动鼠标就停手；多数游戏不许自动操作，对方的账号可能被处罚</span></span></label>
              <div role="radiogroup" aria-labelledby="ra-local" class="space-y-2 border-t pt-4">
                <p id="ra-local" class="text-sm font-medium">聊天里谁能让她用这台服务器上的 GameSight</p>
                <label v-for="[value, label] in locals" :key="value" class="flex items-center gap-2 text-sm"><input v-model="config.local_use" type="radio" name="ra-local" :value="value" class="h-4 w-4 shrink-0" @change="dirty = true" />{{ label }}</label>
                <p class="text-xs text-muted-foreground">说的是服务器自己的画面和游戏。别人的电脑不看这里，看是谁发起的、分享给了谁</p>
                <label v-if="config.local_use === 'listed'" class="block space-y-1.5"><span class="text-sm font-medium">指定的人</span>
                  <textarea v-model="localPeople" rows="3" :class="field" class="font-mono" placeholder="onebot:10001" @input="dirty = true" />
                  <span class="block text-xs text-muted-foreground">一行一个，写成「平台:账号」</span></label>
              </div>
              <div class="space-y-2 border-t pt-4">
                <label class="flex items-start gap-2 text-sm"><input v-model="config.guard_game" type="checkbox" class="mt-0.5 h-4 w-4 shrink-0" @change="dirty = true" />
                  <span>帮对方玩游戏时不用每步问我<span class="block text-xs text-muted-foreground">连过别人电脑的对话开着防护，她每用一次 GameSight 都要超管点允许。打开后，对方在自己电脑上给的权限就算数，操作对方的电脑不再问；碰这台服务器上的游戏、改脚本和配置还是每次都问</span>
                    <span class="mt-1 block text-xs text-amber-600">代价：对方屏幕上的字要是骗到了她，她在那个游戏窗口里乱点，不会有人拦</span></span></label>
                <label v-if="config.guard_game" class="block space-y-1.5"><span class="text-sm font-medium">GameSight 的 MCP 服务名</span>
                  <input v-model="config.guard_game_server" :class="field" class="font-mono" placeholder="空着就自己认" @input="dirty = true" />
                  <span class="block text-xs text-muted-foreground">可以不写。要写就和 MCP 设置里的一字不差；写错了，或者 GameSight 里没填下面的令牌，就还是每步都问</span></label>
              </div>
              <div class="space-y-1 border-t pt-4 text-sm"><p class="font-medium">服务地址</p>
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
          </section>
          <details class="rounded-lg border p-4">
            <summary class="cursor-pointer font-medium">防捣乱的上限</summary>
            <p class="mt-1 text-xs text-muted-foreground">下载链接和配对入口谁都能碰到，这几项防有人乱试、占满。平时不用改</p>
            <div class="mt-3 grid gap-3 sm:grid-cols-2">
              <label v-for="item in others" :key="item.key" class="block space-y-1.5"><span class="text-xs font-medium">{{ item.label }}</span>
                <input v-model.number="config[item.key]" type="number" :min="item.min" :max="item.max" :class="field" @input="dirty = true" />
                <span class="block text-xs text-muted-foreground">{{ item.min }} 到 {{ item.max }}，默认 {{ defaults[item.key] }}</span></label>
            </div>
          </details>
          <div class="px-1 text-xs text-muted-foreground">
            网页上新建的协助是隐私会话，聊天内容到时整个删掉。在聊天里发起的，查到的内容会和平常的聊天一样留在那个聊天的记录里。不管哪种，操作记录和截图都留 30 天。
          </div>
        </div>
      </form>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { copyText, failureReason, host } from '../host'
import { allowed } from '../assist'

defineProps<{ currentFile?: string }>()

const API = '/v1/plugins/remote_assist/config'
const button = 'rounded-md border px-3 py-1.5 text-sm font-medium hover:bg-muted disabled:opacity-50'
const group = 'space-y-4 rounded-lg border p-4'
const small = 'rounded-md border px-2.5 py-1 text-xs font-medium hover:bg-muted disabled:opacity-50'
const field = 'w-full rounded-md border border-input bg-background px-3 py-2 text-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring'
type Config = { site_url: string; operator: string; minutes: number; chat_start?: 'off' | 'admin' | 'listed' | 'anyone'; chat_people?: string[]; share?: 'owner' | 'admin'; local_use?: 'admin' | 'listed' | 'anyone'; local_people?: string[]; feed_control?: boolean; guard_game?: boolean; guard_game_server?: string; chat_kinds?: string[]; owner_only?: boolean; to_private?: boolean; max_connected?: number; feed_enabled?: boolean; feed_lan?: boolean; feed_token?: string; hands?: boolean; hands_model?: string; hands_effort?: 'none' | 'low' | 'medium' | 'high'; [limit: string]: string | number | boolean | string[] | undefined }
const starts = [
  ['off', '不许', '她不能在聊天里发起，要到网页上新建。已经连着的不会断'],
  ['admin', '只有超管', '别人叫她发起，她会拒绝'],
  ['listed', '超管和指定的人', '在下面写上他们的账号'],
  ['anyone', '所有人', '程序分不清连的是谁的电脑：有人可能拿你的网址去连别人的，对方会看到是谁发起的'],
]
const sharers = [
  ['owner', '发起的人自己', '他跟她说一声就能分享给别人或一个群，随时能收回，协助结束就没了'],
  ['admin', '只有超管', '超管也可以在网页的协助详情里分享'],
]
const locals = [['admin', '只有超管'], ['listed', '超管和指定的人'], ['anyone', '所有人']]
const efforts = [['none', '不想，直接做（默认，最快）'], ['low', '想一下'], ['medium', '多想想，慢一些'], ['high', '想得最深，最慢']]
const models = ref<string[]>([])
const config = ref<Config | null>(null)
const defaults = ref<Partial<Config>>({})
const limits = ref<{ key: string; label: string; min: number; max: number }[]>([])
// 同时连几台单独放在「聊天里发起」那一组
const most = computed(() => limits.value.find((item) => item.key === 'max_connected'))
const others = computed(() => limits.value.filter((item) => item.key !== 'max_connected'))
const range = ref([10, 480])
const site = ref('')
const problem = ref('')
const busy = ref(false)
const dirty = ref(false)
const error = ref('')
const shown = ref(false)
const lines = (key: 'chat_people' | 'local_people') => computed({
  get: () => (config.value?.[key] || []).join('\n'),
  set: (text) => { if (config.value) config.value[key] = text.split('\n') },
})
const people = lines('chat_people')
const localPeople = lines('local_people')
const tidy = (names?: string[]) => (names || []).map((one) => one.trim()).filter(Boolean)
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
    models.value = data.hands_models || []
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
  if (config.value && await run(host.api.post(API, { config: { ...config.value, chat_people: tidy(config.value.chat_people), local_people: tidy(config.value.local_people) } }), '没存上，稍后再试')) host.ui.toast?.success('已保存')
}
/** 键鼠离不开看屏幕：勾键鼠带上看屏幕，去掉看屏幕也去掉键鼠。 */
function allow(kind: string, on: boolean) {
  if (!config.value) return
  const now = new Set(config.value.chat_kinds)
  if (on) now.add(kind).add(kind === 'control' ? 'screenshot' : kind)
  else {
    now.delete(kind)
    if (kind === 'screenshot') now.delete('control')
  }
  config.value.chat_kinds = allowed.map(([one]) => one).filter((one) => now.has(one))
  dirty.value = true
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

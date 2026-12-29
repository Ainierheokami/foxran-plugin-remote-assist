<template>
  <section class="space-y-2" aria-labelledby="ra-overview">
    <h2 id="ra-overview" class="text-sm font-medium text-muted-foreground">谁能用哪台设备</h2>
    <p v-if="error" role="alert" class="text-sm text-destructive">{{ error }}</p>
    <div v-if="all" class="grid items-start gap-3 md:grid-cols-2">
      <div v-for="item in all.devices" :key="item.id" :class="card">
        <div>
          <h3 class="flex items-center gap-2 font-medium"><span class="h-2 w-2 shrink-0 rounded-full" :class="item.online ? 'bg-green-600' : 'bg-amber-500'" /><span class="truncate">{{ item.name || '新的协助' }}</span></h3>
          <p v-if="!item.using.length" class="text-xs text-muted-foreground">{{ item.state === 'waiting' ? '等待对方连接' : item.online ? '现在没人在用' : '暂时没连着' }}</p>
          <p v-for="(one, index) in item.using" :key="index" class="break-words text-xs text-amber-600">{{ one.who }} {{ one.doing }}</p>
        </div>
        <SharePanel :assist="{ id: item.id, owner: item.owner.name, shares: item.shares }" :note="[item.owner.account, item.owner.note].filter(Boolean).join(' · ')" @changed="emit('changed')" />
      </div>

      <div :class="card">
        <div>
          <h3 class="font-medium">这台服务器的 GameSight</h3>
          <p v-if="!all.local.on" class="text-xs text-amber-600">还没接通，这里的限制不生效。到设置里打开「允许本机程序取画面」</p>
        </div>
        <form v-if="editing" class="space-y-3 text-sm" @submit.prevent="save">
          <div role="radiogroup" aria-label="聊天里谁能让她用" class="space-y-2">
            <label v-for="(label, value) in uses" :key="value" class="flex items-center gap-2"><input v-model="use" type="radio" name="ra-overview-local" :value="value" class="h-4 w-4 shrink-0" />{{ label }}</label>
          </div>
          <label v-if="use === 'listed'" class="block space-y-1"><span class="text-xs font-medium">指定的人</span>
            <textarea v-model="people" rows="3" class="w-full rounded-md border border-input bg-background px-2 py-1.5 font-mono text-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring" placeholder="onebot:10001" />
            <span class="block text-xs text-muted-foreground">一行一个，写成「平台:账号」</span></label>
          <p v-if="failed" role="alert" class="text-destructive">{{ failed }}</p>
          <div class="flex gap-2"><button type="submit" class="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:bg-primary/90 disabled:opacity-50" :disabled="busy">保存</button><button type="button" :class="small" @click="editing = false">取消</button></div>
        </form>
        <template v-else>
          <div class="text-sm"><p>{{ uses[all.local.use] }}</p><p v-if="all.local.use === 'listed'" class="break-all text-xs text-muted-foreground">{{ all.local.people.join('、') || '还没有指定人' }}</p></div>
          <div class="flex flex-wrap gap-2"><button type="button" :class="small" @click="edit">改谁能用</button><button v-if="!all.local.on" type="button" :class="small" @click="settings">去设置</button></div>
        </template>
      </div>

      <div :class="card">
        <h3 class="font-medium">在聊天里发起协助</h3>
        <div class="text-sm"><p>{{ all.chat.start === 'off' ? '不许' : uses[all.chat.start] }}</p><p v-if="all.chat.start === 'listed'" class="break-all text-xs text-muted-foreground">{{ all.chat.people.join('、') || '还没有指定人' }}</p></div>
        <button type="button" :class="small" @click="settings">去设置</button>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import SharePanel from './SharePanel.vue'
import { failureReason, useRouter } from '../host'
import { getOverview, saveLocalUse, type LocalUse, type Overview } from '../assist'

const emit = defineEmits<{ changed: [] }>()
const router = useRouter()
const card = 'min-w-0 space-y-3 rounded-lg border bg-card p-4'
const small = 'rounded-md border px-2.5 py-1 text-xs font-medium hover:bg-muted disabled:opacity-50'
const uses: Record<LocalUse, string> = { admin: '只有超管', listed: '超管和指定的人', anyone: '所有人' }
const all = ref<Overview | null>(null)
const error = ref('')
const editing = ref(false)
const use = ref<LocalUse>('admin')
const people = ref('')
const busy = ref(false)
const failed = ref('')

let asking = 0
let newest = 0  // 晚到的旧结果不能盖掉新的
async function load() {
  const mine = ++asking
  try {
    const got = await getOverview()
    if (mine < newest) return
    newest = mine
    all.value = got
    error.value = ''
  } catch (err) {
    if (mine === asking) error.value = failureReason(err, '读不到谁能用哪台设备')
  }
}
function edit() {
  if (!all.value) return
  use.value = all.value.local.use
  people.value = all.value.local.people.join('\n')
  failed.value = ''
  editing.value = true
}
async function save() {
  busy.value = true
  failed.value = ''
  try {
    await saveLocalUse(use.value, people.value.split('\n').map((one) => one.trim()).filter(Boolean))
    await load()
    editing.value = false
  } catch (err) {
    failed.value = failureReason(err, '没存上，稍后再试')
  } finally {
    busy.value = false
  }
}
const settings = () => router.push('/settings?panel=remote-assist')

defineExpose({ load })
</script>

<template>
  <div>
    <h3 v-if="!note" class="mb-2 text-sm font-medium">谁能让她操作这台电脑</h3>
    <ul class="space-y-1.5 text-sm">
      <li class="flex items-center justify-between gap-2"><span class="min-w-0"><span class="block truncate">{{ assist.owner }}</span><span v-if="note" class="block break-words text-xs text-muted-foreground">{{ note }}</span></span><span class="shrink-0 text-xs text-muted-foreground">主人</span></li>
      <li v-for="item in assist.shares" :key="item.id" class="flex items-center justify-between gap-2">
        <span class="min-w-0"><span class="block truncate">{{ item.kind === 'group' ? '群 ' : '' }}{{ item.name || item.target }}</span><span class="block truncate text-xs text-muted-foreground">{{ item.platform }}:{{ item.target }}</span></span>
        <span class="flex shrink-0 items-center gap-2">
          <select :value="item.level" class="rounded-md border border-input bg-background px-1.5 py-1 text-xs disabled:opacity-50" :disabled="busy" :aria-label="`${item.name || item.target} 能做什么`" @change="change(item, $event.target as HTMLSelectElement)"><option v-for="(label, value) in shareLevels" :key="value" :value="value">{{ label }}</option></select>
          <button type="button" :class="small" :disabled="busy" :aria-label="`收回给 ${item.name || item.target} 的分享`" @click="run(() => unshareAssist(assist.id, item.id))">收回</button>
        </span>
      </li>
    </ul>
    <button v-if="!adding" type="button" class="mt-3" :class="small" @click="adding = true">分享给别人</button>
    <form v-else class="mt-3 space-y-3 rounded-md border p-3" @submit.prevent="add">
      <div class="flex gap-4 text-sm" role="radiogroup" aria-label="分享给谁">
        <label v-for="[value, label] in kinds" :key="value" class="flex items-center gap-2"><input v-model="form.kind" type="radio" name="ra-share-kind" :value="value" class="h-4 w-4" />{{ label }}</label>
      </div>
      <div class="grid grid-cols-2 gap-2">
        <label class="block space-y-1"><span class="text-xs font-medium">平台</span><input v-model="form.platform" required maxlength="40" :class="field" placeholder="onebot" /></label>
        <label class="block space-y-1"><span class="text-xs font-medium">{{ form.kind === 'group' ? '群号' : '账号' }}</span><input v-model="form.target" required maxlength="120" :class="field" placeholder="10001" /></label>
        <label class="block space-y-1"><span class="text-xs font-medium">叫什么（可不填）</span><input v-model="form.name" maxlength="40" :class="field" /></label>
        <label class="block space-y-1"><span class="text-xs font-medium">能做什么</span><select v-model="form.level" :class="field"><option v-for="(label, value) in shareLevels" :key="value" :value="value">{{ label }}</option></select></label>
      </div>
      <p class="text-xs text-muted-foreground">{{ form.kind === 'group' ? '群里谁开口都能用，她在群里说的查到的内容，群里的人都会看到。' : '他在和她的私聊里用。' }}协助结束就没了，对方给的权限照样管着</p>
      <div class="flex gap-2"><button type="submit" class="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:bg-primary/90 disabled:opacity-50" :disabled="busy">分享</button><button type="button" :class="small" @click="adding = false">取消</button></div>
    </form>
    <p v-if="error" role="alert" class="mt-2 text-sm text-destructive">{{ error }}</p>
  </div>
</template>

<script setup lang="ts">
import { reactive, ref } from 'vue'
import { failureReason } from '../host'
import { shareAssist, shareLevels, unshareAssist, type Assist, type AssistShare } from '../assist'

const props = defineProps<{ assist: Pick<Assist, 'id' | 'owner' | 'shares'>; note?: string }>()  // note 是主人在哪用，总览里才写
const emit = defineEmits<{ changed: [] }>()
const small = 'rounded-md border px-2.5 py-1 text-xs font-medium hover:bg-muted disabled:opacity-50'
const field = 'w-full rounded-md border border-input bg-background px-2 py-1.5 text-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring'
const kinds = [['person', '一个人'], ['group', '一个群']]
const form = reactive({ kind: 'person' as 'person' | 'group', platform: 'onebot', target: '', name: '', level: 'operate' as 'watch' | 'operate' })
const adding = ref(false)
const busy = ref(false)
const error = ref('')

async function run(work: () => Promise<unknown>) {
  busy.value = true
  error.value = ''
  try {
    await work()
    emit('changed')
    return true
  } catch (err) {
    error.value = failureReason(err, '没成功，稍后再试')
    return false
  } finally {
    busy.value = false
  }
}
async function change(item: AssistShare, select: HTMLSelectElement) {
  const { kind, platform, target, name } = item
  if (!await run(() => shareAssist(props.assist.id, { kind, platform, target, name, level: select.value as AssistShare['level'] }))) select.value = item.level
}
async function add() {
  if (await run(() => shareAssist(props.assist.id, { ...form }))) {
    adding.value = false
    form.target = form.name = ''
  }
}
</script>

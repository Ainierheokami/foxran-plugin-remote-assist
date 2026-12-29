<template>
  <div class="space-y-3">
    <template v-if="assist.code">
      <div class="rounded-md border bg-muted/50 px-2 py-4 text-center">
        <p class="text-xs text-muted-foreground">配对码</p>
        <p class="mt-1 select-all whitespace-nowrap font-mono text-2xl font-semibold tracking-wider">{{ assist.code }}</p>
        <p class="mt-1 text-xs tabular-nums text-muted-foreground">{{ timeLeft(assist.code_expires, now) }} 后失效，只能用一次</p>
      </div>
      <button type="button" class="h-10 w-full rounded-md bg-primary text-sm font-medium text-primary-foreground hover:bg-primary/90" @click="copy(assist.link!)">{{ copied === assist.link ? '已复制' : '复制地址' }}</button>
      <p class="select-all break-all rounded-md border p-2.5 text-xs">{{ assist.link }}</p>
      <p class="text-xs text-muted-foreground">私下发给电脑主人。用 Windows 电脑打开，会自动下载程序，页面上也有配对码。
        <button type="button" class="underline underline-offset-2 hover:text-foreground" @click="copy(assist.invite!)">{{ copied === assist.invite ? '已复制' : '复制带说明的一段' }}</button></p>
    </template>
    <p v-else class="text-sm text-muted-foreground">Foxran 重启过，配对码显示不出来了。对方手上的还能用；没发出去的话，结束这次再建一个。</p>
  </div>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import { copyText } from '../host'
import { timeLeft, type Assist } from '../assist'

defineProps<{ assist: Assist; now: number }>()
const copied = ref('')
async function copy(text: string) {
  copied.value = await copyText(text) ? text : ''
  window.setTimeout(() => { copied.value = '' }, 2000)
}
</script>

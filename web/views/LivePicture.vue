<template>
  <div :class="large ? 'fixed inset-0 z-50 flex items-center justify-center bg-black/80 p-4' : ''" :role="large ? 'dialog' : undefined" :aria-label="large ? '对方的屏幕' : undefined" @click.self="large = false">
    <button type="button" class="relative block max-h-full overflow-hidden rounded-md border bg-black" :class="thumbnail && !large && 'w-full sm:w-80'" :aria-label="large ? '缩小' : '放大看'" :title="large ? '点一下缩小' : '点一下放大'" @click="large = !large">
      <img :src="src" alt="对方的屏幕" class="block max-w-full" :class="large ? 'max-h-[calc(100vh-2rem)]' : thumbnail ? 'w-full' : ''" :style="thumbnail && large ? { width: `min(100vw - 2rem, (100vh - 2rem) * ${ratio})` } : undefined" @load="measure" />
      <span v-if="cursor" class="pointer-events-none absolute h-3 w-3 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-white bg-red-500/70 shadow" :style="{ left: `${cursor[0] * 100}%`, top: `${cursor[1] * 100}%` }" />
    </button>
  </div>
</template>

<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'

defineProps<{ src: string; cursor?: [number, number]; thumbnail?: boolean }>()
const large = defineModel<boolean>('large', { required: true })
const ratio = ref(16 / 9)  // 缩略图的画面小，放大时按比例撑满窗口
function measure(event: Event) {
  const { naturalWidth, naturalHeight } = event.target as HTMLImageElement
  if (naturalHeight) ratio.value = naturalWidth / naturalHeight
}
const keys = (event: KeyboardEvent) => { if (event.key === 'Escape') large.value = false }
onMounted(() => window.addEventListener('keydown', keys))
onBeforeUnmount(() => window.removeEventListener('keydown', keys))
</script>

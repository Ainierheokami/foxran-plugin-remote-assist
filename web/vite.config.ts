import { defineConfig } from 'vite'
import tailwindcss from '@tailwindcss/vite'
import vue from '@vitejs/plugin-vue'
import cssInjectedByJsPlugin from 'vite-plugin-css-injected-by-js'

// 产出 ../index.umd.js，网页启动时加载（foxran.yaml 的 tool.frontend_bundle）
export default defineConfig({
  plugins: [vue(), tailwindcss(), cssInjectedByJsPlugin()],
  build: {
    outDir: '../',
    emptyOutDir: false,
    lib: { entry: 'index.ts', name: 'FoxranRemoteAssist', formats: ['umd'], fileName: () => 'index.umd.js' },
    rollupOptions: {
      external: ['vue', 'lucide-vue-next'],
      output: { globals: { vue: 'Vue', 'lucide-vue-next': 'LucideVueNext' } },
    },
  },
})

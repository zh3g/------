import { mkdirSync } from 'node:fs'
import { join } from 'node:path'
import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'

// 某些 Windows 环境下系统临时目录的 ACL 会让 esbuild 的临时文件无法删除
// （构建报 "Access is denied"）。这里把构建进程的临时目录固定到项目内，
// 既避免污染系统目录，也让 npm run build 在任何账户下都能重复执行。
const localTmp = join(process.cwd(), 'node_modules', '.tmp')
try {
  mkdirSync(localTmp, { recursive: true })
  process.env.TEMP = localTmp
  process.env.TMP = localTmp
} catch {
  /* 创建失败时沿用系统临时目录 */
}

// 本地联调：把 /api 转发到 Flask 后端（默认 127.0.0.1:8872）
// 可用 VITE_API_PROXY 覆盖；生产构建为纯静态产物，接口仍走同源 /api。
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  const apiTarget = env.VITE_API_PROXY || `http://127.0.0.1:${process.env.CHARTAUDIT_PORT || env.CHARTAUDIT_PORT || 8872}`

  return {
    plugins: [vue()],
    base: './',
    server: {
      port: 5173,
      proxy: {
        '/api': { target: apiTarget, changeOrigin: true }
      }
    },
    preview: { port: 4173 },
    build: {
      outDir: 'dist',
      target: 'es2020',
      sourcemap: false,
      chunkSizeWarningLimit: 1600
    }
  }
})

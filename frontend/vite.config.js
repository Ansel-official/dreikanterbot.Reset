import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

function precacheManifest() {
  return {
    name: 'dreikanterbot-precache-manifest',
    apply: 'build',
    generateBundle(_, bundle) {
      const assets = Object.keys(bundle)
        .filter((file) => /\.(js|css)$/.test(file))
        .map((file) => `/${file}`)
      this.emitFile({
        type: 'asset',
        fileName: 'precache-manifest.json',
        source: JSON.stringify(assets),
      })
    },
  }
}

// 本地开发：Vite 直接代理到本机后端，WebSocket 同样走 /ws。
// 生产：前端静态文件由 Nginx 托管，同源 /api 与 /ws 由 Nginx 反代。
export default defineConfig({
  plugins: [react(), precacheManifest()],
  server: {
    port: 5173,
    watch: {
      // 某些编辑器/代理会在源码旁创建临时目录，Windows 上被锁住会让 chokidar 崩溃
      ignored: ['**/*.tmpdir/**', '**/.*.tmpdir/**', '**/.package.json.*'],
    },
    proxy: {
      '/api': { target: 'http://127.0.0.1:8000', changeOrigin: true },
      '/ws': { target: 'ws://127.0.0.1:8000', ws: true },
    },
  },
  build: {
    outDir: 'dist',
    sourcemap: false,
    chunkSizeWarningLimit: 300,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (!id.includes('node_modules')) return undefined
          if (/react-markdown|remark-|rehype-|unified|micromark|mdast|hast-|unist-|vfile/.test(id)) {
            return 'markdown'
          }
          if (/react-dom|\/react\/|scheduler/.test(id)) return 'react-vendor'
          return undefined
        },
      },
    },
  },
})

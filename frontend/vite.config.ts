import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// 开发模式自动将 /api 与 /v1 代理到 FastAPI 后端 (:8000)；生产 build 后由 FastAPI 直接静态托管 dist/
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      '/api': 'http://127.0.0.1:8000',
      '/v1': 'http://127.0.0.1:8000',
    },
  },
})

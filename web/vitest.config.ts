import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  test: {
    environment: 'jsdom',
    globals: true,
    fakeTimers: {
      // Component tests advance the DOM clock. Vitest measures hook deadlines with Node's monotonic clock.
      toFake: [
        'Date', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval',
        'setImmediate', 'clearImmediate', 'requestAnimationFrame', 'cancelAnimationFrame',
      ],
    },
  },
})

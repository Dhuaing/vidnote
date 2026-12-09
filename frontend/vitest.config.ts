import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./tests/setup.ts'],
    include: ['tests/**/*.test.{ts,tsx}'],
    environmentOptions: { jsdom: { url: 'http://localhost/?demo=1' } },
    css: false,
    restoreMocks: true,
    testTimeout: 20000,
  },
});

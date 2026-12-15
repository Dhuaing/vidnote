import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import path from 'node:path';

export default defineConfig(({ mode }) => {
  const isDemoBuild = mode === 'demo';
  const rawRepoUrl = (process.env.VITE_REPO_URL || '').trim();
  const repoUrl = /^https:\/\/[^\s]+$/i.test(rawRepoUrl) ? rawRepoUrl : '';

  return {
    plugins: [react()],
    base: isDemoBuild ? './' : '/',
    define: {
      __VIDNOTE_STANDALONE_DEMO__: JSON.stringify(isDemoBuild),
      __VIDNOTE_REPO_URL__: JSON.stringify(repoUrl),
    },
    build: {
      outDir: path.resolve(__dirname, isDemoBuild ? 'dist-demo' : '../src/vidnote/static/upload'),
      emptyOutDir: true,
      cssCodeSplit: false,
      sourcemap: false,
      rollupOptions: {
        output: {
          inlineDynamicImports: true,
          entryFileNames: 'app.js',
          assetFileNames: (assetInfo) => {
            if (assetInfo.names?.some((n) => n.endsWith('.css')) || assetInfo.name?.endsWith('.css')) {
              return 'app.css';
            }
            return 'assets/[name]-[hash][extname]';
          },
        },
      },
    },
    server: {
      host: '127.0.0.1',
      port: 5173,
      proxy: {
        '/api': 'http://127.0.0.1:8001',
        '/healthz': 'http://127.0.0.1:8001',
      },
    },
  };
});

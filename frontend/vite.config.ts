import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';

export default defineConfig({
  base: './',
  plugins: [react(), tailwindcss()],
  build: {
    outDir: '../ocmonitor/web/static', emptyOutDir: true,
    rollupOptions: { output: { manualChunks: { xyflow: ['@xyflow/react'], dagre: ['@dagrejs/dagre'], framework: ['react', 'react-dom', 'zustand'] } } },
  },
  server: { proxy: { '/api': 'http://127.0.0.1:8765' } },
  test: { environment: 'node' },
});

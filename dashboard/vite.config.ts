import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';

export default defineConfig({
  plugins: [react()],
  // relative asset URLs: the same build works at / and behind a prefix (/console/)
  base: './',
  server: {
    port: 5173,
    proxy: { '/api': 'http://127.0.0.1:3001' }, // npm run dev:server
  },
});

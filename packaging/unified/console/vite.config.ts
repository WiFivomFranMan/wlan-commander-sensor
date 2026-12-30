import {defineConfig} from 'vite';
export default defineConfig({base: '/console/', build: {outDir: '../portal/console', emptyOutDir: true, assetsDir: 'assets'}, server: {proxy: {'/api': 'http://127.0.0.1:8444'}}});

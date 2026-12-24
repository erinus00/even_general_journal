import { defineConfig } from 'vite';
export default defineConfig({
    base: './',
    build: {
        // main.ts uses top-level await (Even Hub bridge), per official quickstart.
        target: 'es2022',
    },
});

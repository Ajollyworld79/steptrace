/// <reference types="vitest/config" />
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react()],
  build: {
    // Bundled into the Python wheel so `uv tool install` ships the UI without Node.
    outDir: "../src/steptrace/web/static",
    emptyOutDir: true,
  },
  server: {
    // Dev: run `steptrace ui --port 8765 --no-browser --allow-origin http://localhost:5173`
    // and open http://localhost:5173/?token=<token printed by steptrace ui>.
    proxy: { "/api": { target: "http://127.0.0.1:8765", changeOrigin: true } },
    // The Guide page imports docs/user-guide.md from the repository root.
    fs: { allow: [".."] },
  },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
  },
});

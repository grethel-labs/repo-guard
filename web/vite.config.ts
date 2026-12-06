import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// The build lands where the Python package serves it from.
export default defineConfig({
  plugins: [react()],
  build: {
    outDir: "../src/repo_guard/server/static",
    emptyOutDir: true,
    sourcemap: false,
  },
  server: {
    proxy: { "/api": { target: "https://localhost:8443", secure: false } },
  },
});

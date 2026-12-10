import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    proxy: {
      "/api": "http://127.0.0.1:8000",
    },
  },
  build: {
    outDir: "dist",
    rollupOptions: {
      output: {
        // keep chunks below the 500 kB warning limit by splitting heavy vendors
        manualChunks: {
          "react-vendor": ["react", "react-dom", "@tanstack/react-query"],
          "charts-vendor": ["recharts"],
        },
      },
    },
  },
});

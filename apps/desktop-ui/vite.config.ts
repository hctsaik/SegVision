/// <reference types="vitest/config" />
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

function buildVersion(): string {
  const requested = process.env.SEGVISION_BUILD_VERSION;
  if (requested !== undefined) {
    if (!/^\d{6}_(?:[01]\d|2[0-3])[0-5]\d$/.test(requested)) {
      throw new Error("SEGVISION_BUILD_VERSION must use YYMMDD_HHMM (24-hour time)");
    }
    return requested;
  }

  const parts = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Taipei",
    year: "2-digit",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).formatToParts();
  const { year, month, day, hour, minute } = Object.fromEntries(
    parts.map(({ type, value }) => [type, value]),
  );
  return `${year}${month}${day}_${hour}${minute}`;
}

export default defineConfig(({ command }) => {
  const version = command === "build" ? buildVersion() : "";

  return {
    plugins: [
      react(),
      {
        name: "segvision-build-version",
        transformIndexHtml: () => version ? [{
          tag: "meta",
          attrs: { name: "segvision-build-version", content: version },
        }] : [],
      },
    ],
    define: { "import.meta.env.SEGVISION_BUILD_VERSION": JSON.stringify(version) },
    server: { port: 5173, strictPort: true },
    build: { outDir: "dist", sourcemap: false },
    test: {
      environment: "jsdom",
      globals: true,
      setupFiles: ["./src/test-setup.ts"],
      exclude: ["**/node_modules/**", "**/e2e/**"],
    },
  };
});

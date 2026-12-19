import React from "react";
import ReactDOM from "react-dom/client";
import { App } from "./App";
import { bootstrapNativeAppHost, createCimShellHost, createE2EHost, createNativeAppHost } from "./host";
import { useViewStore } from "./store";
import "./styles.css";

const params = new URLSearchParams(window.location.search);
const sidecar = params.get("sidecar") || "";
const hostWindow = window as unknown as {
  __SEGVISION_E2E_HOST__?: unknown;
  __SEGVISION_CIM_HOST__?: unknown;
  __SEGVISION_NATIVEAPP__?: { sidecarUrl?: string; secret?: string };
  NATIVEAPP_LOCAL_API?: string;
  cimHost?: { chooseFile?: (options: { properties?: string[] }) => Promise<unknown> };
  __SEGVISION_E2E__?: {
    setViewport: (viewport: { zoom: number; panX: number; panY: number; dpr: number }) => void;
    getViewport: () => { zoom: number; panX: number; panY: number; dpr: number };
    getViewSize: () => { width: number; height: number };
  };
};

async function initializeHost() {
  if (import.meta.env.DEV && params.get("e2e") === "1") {
    const dataset = params.get("dataset") || "";
    const output = params.get("output") || "";
    const secret = params.get("secret") || "";
    hostWindow.__SEGVISION_E2E_HOST__ = createE2EHost(sidecar, secret, dataset, output);
    hostWindow.__SEGVISION_E2E__ = {
      setViewport: (viewport) => useViewStore.getState().setViewport(viewport),
      getViewport: () => useViewStore.getState().viewport,
      getViewSize: () => useViewStore.getState().viewSize,
    };
    return;
  }

  const hasNativeAppBridge = hostWindow.NATIVEAPP_LOCAL_API === "" &&
    typeof hostWindow.cimHost?.chooseFile === "function";
  const launch = hostWindow.__SEGVISION_NATIVEAPP__;
  if (hasNativeAppBridge && launch?.secret) {
    hostWindow.__SEGVISION_CIM_HOST__ = createNativeAppHost(launch.secret);
  } else if (params.get("host") === "cim" && launch?.sidecarUrl && launch.secret) {
    hostWindow.__SEGVISION_CIM_HOST__ = createCimShellHost(launch.sidecarUrl, launch.secret);
  } else if (import.meta.env.DEV && params.get("host") === "cim" && sidecar && params.get("secret")) {
    hostWindow.__SEGVISION_CIM_HOST__ = createCimShellHost(sidecar, params.get("secret") || "");
  } else if (
    hasNativeAppBridge &&
    !hostWindow.__SEGVISION_CIM_HOST__ &&
    window.location.protocol === "http:" &&
    window.location.hostname === "127.0.0.1"
  ) {
    // The installed Runtime serves the static UI with only its public folder bridge.
    hostWindow.__SEGVISION_CIM_HOST__ = await bootstrapNativeAppHost();
  }
}

void initializeHost().then(() => {
  ReactDOM.createRoot(document.getElementById("root")!).render(
    <React.StrictMode>
      <App />
    </React.StrictMode>,
  );
});

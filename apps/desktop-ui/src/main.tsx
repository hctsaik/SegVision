import React from "react";
import ReactDOM from "react-dom/client";
import { App } from "./App";
import {
  bootstrapNativeAppHost,
  createCimShellHost,
  createE2EHost,
  createNativeAppHost,
  type HostClient,
} from "./host";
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
} else if (
  hostWindow.NATIVEAPP_LOCAL_API === "" &&
  typeof hostWindow.cimHost?.chooseFile === "function" &&
  hostWindow.__SEGVISION_NATIVEAPP__?.secret
) {
  hostWindow.__SEGVISION_CIM_HOST__ = createNativeAppHost(hostWindow.__SEGVISION_NATIVEAPP__.secret);
} else if (
  params.get("host") === "cim" &&
  hostWindow.__SEGVISION_NATIVEAPP__?.sidecarUrl &&
  hostWindow.__SEGVISION_NATIVEAPP__.secret
) {
  hostWindow.__SEGVISION_CIM_HOST__ = createCimShellHost(
    hostWindow.__SEGVISION_NATIVEAPP__.sidecarUrl,
    hostWindow.__SEGVISION_NATIVEAPP__.secret,
  );
} else if (import.meta.env.DEV && params.get("host") === "cim" && sidecar && params.get("secret")) {
  // Keep the standalone development shell working; packaged NativeApp launches use the injected config above.
  hostWindow.__SEGVISION_CIM_HOST__ = createCimShellHost(sidecar, params.get("secret") || "");
}

function render(host?: HostClient) {
  ReactDOM.createRoot(document.getElementById("root")!).render(
    <React.StrictMode>
      <App host={host} />
    </React.StrictMode>,
  );
}

// The installed Runtime can inject its folder bridge without the adapter's
// config. Use the same managed client after obtaining config from localhost.
if (
  !hostWindow.__SEGVISION_CIM_HOST__ &&
  hostWindow.NATIVEAPP_LOCAL_API === "" &&
  typeof hostWindow.cimHost?.chooseFile === "function" &&
  window.location.protocol === "http:" &&
  window.location.hostname === "127.0.0.1"
) {
  void bootstrapNativeAppHost().then(render);
} else {
  render();
}

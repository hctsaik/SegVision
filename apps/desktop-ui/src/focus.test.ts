import { describe, expect, it } from "vitest";
import {
  foregroundViewport,
  imageToCss,
  preserveViewCenter,
} from "./coordinates";
import { useViewStore } from "./store";

describe("annotation focus", () => {
  it("centres original image pixels including offset crops, extreme aspects and empty masks", () => {
    const size = { width: 500, height: 300 };
    expect(foregroundViewport(null, size)).toBeNull();
    const view = foregroundViewport([20, 10, 21, 11], size)!;
    expect(imageToCss(20.5, 10.5, view)).toEqual({ x: 250, y: 150 });
    expect(view.zoom).toBe(32);
    const stripe = foregroundViewport([20, 10, 1020, 11], size)!;
    expect(stripe.zoom).toBeCloseTo(500 / 1160);
    expect(imageToCss(520, 10.5, stripe).x).toBeCloseTo(250);
  });
  it("does not resurrect a previously dismissed focus when exiting concentration", () => {
    const state = useViewStore.getState();
    const viewport = { zoom: 2, panX: -14, panY: -5, dpr: 2 };
    useViewStore.setState({
      viewport,
      concentration: null,
      objectBookmark: null,
    });
    state.toggleObjectFocus([2, 3, 13, 14]);
    state.toggleConcentration();
    state.toggleObjectFocus(null);
    state.toggleConcentration();
    expect(useViewStore.getState()).toMatchObject({
      viewport,
      objectBookmark: null,
      concentration: null,
    });
  });
  it("restores nested viewpoints after resizing, without changing asymmetric panels or tool", () => {
    const state = useViewStore.getState();
    const viewport = { zoom: 2.5, panX: -38, panY: -10, dpr: 2 };
    const size = { width: 400, height: 300 },
      larger = { width: 600, height: 500 };
    useViewStore.setState({
      viewport,
      viewSize: size,
      tool: "brush",
      railCollapsed: true,
      inspectorCollapsed: false,
    });
    state.toggleConcentration();
    state.setViewMetrics(larger, 2);
    state.setViewport(preserveViewCenter(viewport, size, larger));
    state.toggleObjectFocus([20, 10, 80, 70]);
    state.toggleObjectFocus(null);
    expect(useViewStore.getState().viewport).toEqual(
      preserveViewCenter(viewport, size, larger),
    );
    state.setViewport({ ...viewport, panX: 999 });
    state.toggleConcentration();
    expect(useViewStore.getState()).toMatchObject({
      viewport: preserveViewCenter(viewport, size, larger),
      railCollapsed: true,
      inspectorCollapsed: false,
      tool: "brush",
    });
    state.toggleObjectFocus([0, 0, 1, 1]);
    state.beginItem("new");
    expect(useViewStore.getState().objectBookmark).toBeNull();
  });
});

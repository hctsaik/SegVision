import { quickCheck } from "./quickCheck";

self.onmessage = ({ data }) => {
  self.postMessage(quickCheck(data.pixels, data.width, data.crop));
};

import { Config } from "@remotion/cli/config";

// Frame format: jpeg is faster to encode than png and we have no alpha in the final output.
Config.setVideoImageFormat("jpeg");
Config.setJpegQuality(90);
Config.setCodec("h264");
Config.setPixelFormat("yuv420p");
// Leave --gl to the CLI: `angle` locally (Windows GPU), `swangle` on Linux CI (CPU-only).
// Concurrency: GitHub runners have 2 vCPU; locally Remotion picks a sensible default.
Config.setOverwriteOutput(true);
// One shared asset library at repo root: assets/{faces,glb,bgm,sfx} -> staticFile("faces/x.svg") etc.
// Path is resolved relative to the renderer/ working directory.
Config.setPublicDir("../assets");
// Locally, reuse an installed Chromium (e.g. Chrome/Edge) instead of downloading the 131 MB headless shell:
//   $env:REMOTION_BROWSER_EXECUTABLE = "C:\Program Files\Google\Chrome\Application\chrome.exe"
// On CI leave it unset so Remotion uses its pinned (cached) chrome-headless-shell.
if (process.env.REMOTION_BROWSER_EXECUTABLE) {
  Config.setBrowserExecutable(process.env.REMOTION_BROWSER_EXECUTABLE);
}

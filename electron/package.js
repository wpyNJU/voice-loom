'use strict';

const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const ELECTRON_DIR = __dirname;
const PROJECT_ROOT = path.resolve(__dirname, '..');
const OUT_DIR = path.join(PROJECT_ROOT, 'dist');
const FALLBACK_ELECTRON_DIST = process.env.ELECTRON_FALLBACK_DIST || '';

function detectArch() {
  const arg = process.argv.find(a => a.startsWith('--arch='));
  if (arg) return arg.split('=')[1];
  try {
    const machine = execFileSync('uname', ['-m'], { encoding: 'utf8' }).trim();
    if (machine === 'arm64' || machine === 'aarch64') return 'arm64';
    if (machine === 'x86_64' || machine === 'amd64') return 'x64';
  } catch {}
  return process.arch;
}

async function fallbackAssembleFromLocalDist(arch, backendLocationFile) {
  if (!FALLBACK_ELECTRON_DIST) {
    throw new Error('ELECTRON_FALLBACK_DIST is not set');
  }
  const srcApp = path.join(FALLBACK_ELECTRON_DIST, 'Electron.app');
  if (!fs.existsSync(srcApp)) {
    throw new Error(`Fallback Electron.app not found at ${srcApp}`);
  }
  const { createPackage } = require('@electron/asar');
  const appName = 'Loom Desktop';
  const targetDir = path.join(OUT_DIR, `${appName}-darwin-${arch}`);
  const targetApp = path.join(targetDir, `${appName}.app`);

  fs.rmSync(targetDir, { recursive: true, force: true });
  fs.mkdirSync(targetDir, { recursive: true });
  fs.cpSync(srcApp, targetApp, { recursive: true, verbatimSymlinks: true });

  const resourcesDir = path.join(targetApp, 'Contents', 'Resources');
  fs.rmSync(path.join(resourcesDir, 'default_app.asar'), { force: true });

  const stageDir = fs.mkdtempSync(path.join(os.tmpdir(), 'loom-asar-stage-'));
  try {
    const files = [
      'package.json',
      'main.js',
      'preload.js',
      'state.js',
      'capsule.html',
      'capsule.css',
      'capsule.js',
      'hover.html',
      'hover.css',
      'hover.js',
    ];
    for (const f of files) {
      fs.copyFileSync(path.join(ELECTRON_DIR, f), path.join(stageDir, f));
    }
    await createPackage(stageDir, path.join(resourcesDir, 'app.asar'));
  } finally {
    fs.rmSync(stageDir, { recursive: true, force: true });
  }

  fs.copyFileSync(backendLocationFile, path.join(resourcesDir, 'backend-location.json'));
  return [targetDir];
}

async function main() {
  const arch = detectArch();
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'loom-packager-'));
  const backendLocationFile = path.join(tmpDir, 'backend-location.json');
  fs.writeFileSync(backendLocationFile, JSON.stringify({ root: PROJECT_ROOT }, null, 2));

  console.log(`[package] Packaging Loom Desktop for darwin-${arch} -> ${OUT_DIR}`);
  try {
    const { packager } = await import('@electron/packager');
    const appPaths = await packager({
      dir: ELECTRON_DIR,
      name: 'Loom Desktop',
      platform: 'darwin',
      arch,
      out: OUT_DIR,
      overwrite: true,
      asar: true,
      prune: true,
      ignore: [
        /^\/test(\/|$)/,
        /^\/self-test\.js$/,
        /^\/package\.js$/,
        /^\/\.DS_Store$/,
      ],
      extraResource: [backendLocationFile],
      extendInfo: {
        NSMicrophoneUsageDescription: 'Loom Desktop 需要访问麦克风以进行实时语音通话。',
        NSCameraUsageDescription: 'Loom Desktop 需要访问摄像头以进行视频通话。',
      },
      download: {
        mirrorOptions: {
          mirror: process.env.ELECTRON_MIRROR || 'https://cdn.npmmirror.com/binaries/electron/',
        },
      },
    });
    console.log('[package] Packaged successfully:', appPaths);
  } catch (err) {
    console.warn(`[package] @electron/packager failed (${err.message}); trying local fallback dist...`);
    const appPaths = await fallbackAssembleFromLocalDist(arch, backendLocationFile);
    console.log('[package] Fallback package created:', appPaths);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

main().catch(err => {
  console.error('[package] Failed:', err);
  process.exit(1);
});

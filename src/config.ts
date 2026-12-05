import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

export interface VDesktopConfig {
  sidecarPath?: string;
  sidecarArgs?: string[];
  sidecarCwd?: string;
  callTimeoutMs?: number;
  // 宿主 HTTP 帧数据面（Web GUI 面板低频 PNG 轮询的帧源）
  framePort?: number;      // 起始端口，冲突时 +1 探测
  framePortMax?: number;   // 探测上限（含）
  webOrigin?: string;      // CORS 白名单（'*' = 任意 origin，配合 token 使用）
  frameDir?: string;       // 帧文件目录（空 = %TEMP%/dshv/frames）
  bindHost?: string;       // 帧服务绑定地址，默认 127.0.0.1
  textOnlyPresets?: string[]; // 显式声明为纯文本的 preset 名（modelGuard 用）
}

/**
 * 默认 sidecar 目录 = 包目录下的 sidecar/。
 * 0.2.0 用单反斜杠字面量 'D:\Project\...'，\P \d \s 被 TS 当转义 →
 * 构建产物变成 "D:Projectdsh-virtaul-computersidecar"（实测 bug）。
 * 0.2.1 改为从 import.meta.url 解析，link 安装与 npm 安装都能自动定位。
 */
function defaultSidecarCwd(): string {
  try {
    const here = dirname(fileURLToPath(import.meta.url));
    return resolve(here, '..', 'sidecar');
  } catch {
    return resolve(process.cwd(), 'sidecar');
  }
}

export const defaultConfig: Required<VDesktopConfig> = {
  sidecarPath: 'python',
  sidecarArgs: ['-m', 'dshv', '--rpc', 'stdio'],
  sidecarCwd: defaultSidecarCwd(),
  callTimeoutMs: 60000,
  framePort: 8790,
  framePortMax: 8809,
  webOrigin: '*',
  frameDir: '',
  bindHost: '127.0.0.1',
  textOnlyPresets: [],
};

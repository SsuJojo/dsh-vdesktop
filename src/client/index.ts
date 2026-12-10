/**
 * dsh-vdesktop 客户端入口（Cordis client-plugin 协议，同 fixture-live-client）。
 *
 * 窗口模式最小版（大脑 209dcfd7f617 / f63445bf56e9）：
 * shell.overlay 浮动层：右下"虚拟桌面"按钮 → 可拖拽 resize 面板
 * （resize:both 浏览器原生）→ VDesktopPanel 低频 PNG 轮询宿主帧数据面。
 * 数据面端口探测：18790..18809 GET /vdesk/desktops（宿主启动时已 fail-fast 探测）。
 */
import { VDesktopPanel } from './VDesktopPanel.js';

/** Five-digit frame data plane ports; must match cordis.patch.yml framePort/framePortMax. */
const FRAME_PORT_BASE = 18790;
const FRAME_PORTS: number[] = Array.from({ length: 20 }, (_, i) => FRAME_PORT_BASE + i);

/**
 * FrameServer often binds to the Tailscale/LAN address even when the browser
 * opens the WebUI via 127.0.0.1.  Probe every plausible host before giving up,
 * otherwise the panel shows "无虚拟桌面" while the data plane is healthy.
 */
const FRAME_HOSTS: string[] = Array.from(new Set([
  location.hostname,
  '127.0.0.1',
  'localhost',
  '100.72.54.81',
  'ssujo-pc.tail9d4df.ts.net',
]));

interface FrameInfo {
  host: string;
  port: number;
  desktops: string[];
}

let cachedFrame: FrameInfo | null = null;

async function probeOne(host: string, port: number, timeoutMs: number): Promise<string[] | null> {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const r = await fetch(`${location.protocol}//${host}:${port}/vdesk/desktops`, {
      cache: 'no-store',
      signal: ctrl.signal,
    });
    if (!r.ok) return null;
    const j = (await r.json()) as { desktops?: string[] };
    return Array.isArray(j.desktops) ? j.desktops : [];
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

async function probeFrameServer(): Promise<FrameInfo | null> {
  // Reuse the known-good endpoint first; only fall back to a full scan when it
  // disappears (e.g. DSH restart moved the frame server to another port).
  if (cachedFrame) {
    const desktops = await probeOne(cachedFrame.host, cachedFrame.port, 1200);
    if (desktops) {
      cachedFrame = { ...cachedFrame, desktops };
      // v0.2.5: keep using the cached endpoint only while it still owns
      // desktops; otherwise rescan so a second DSH session whose sidecar has
      // the desktops can win (each session spawns its own sidecar + port).
      if (desktops.length > 0) return cachedFrame;
    }
  }
  // v0.2.5: scan every candidate instead of stopping at the first responder.
  // Several DSH sessions each run a sidecar on their own port; the first to
  // answer may own zero desktops while a later one owns the desktop the user
  // is looking at. Prefer an endpoint that has desktops; fall back to the
  // first responder only when none do (so "no desktops" stays honest).
  let firstResponder: FrameInfo | null = null;
  // Probe every candidate concurrently: a serial scan could take 20 ports x
  // hosts x 900 ms when most ports are closed.
  const candidates = FRAME_PORTS.flatMap((port) => FRAME_HOSTS.map((host) => ({ host, port })));
  const results = await Promise.all(candidates.map((c) => probeOne(c.host, c.port, 700)));
  for (let i = 0; i < candidates.length; i++) {
    const desktops = results[i];
    if (!desktops) continue;
    const { host, port } = candidates[i];
    const info: FrameInfo = { host, port, desktops };
    if (desktops.length > 0) {
      cachedFrame = info;
      return cachedFrame;
    }
    if (!firstResponder) firstResponder = info;
  }
  cachedFrame = firstResponder;
  return cachedFrame;
}

interface PluginCtx {
  slots: {
    inject: (name: string, fn: () => unknown) => void;
    register: (
      meta: { name: string; id: string; locale?: string },
      render: (props: { t: (k: string) => string; subject?: unknown }) => unknown,
    ) => void;
  };
  locale: { register: (ns: string, entries: Record<string, Record<string, string>>) => void };
  effect: (fn: () => void | Promise<void>) => void;
}

export function install(loader: {
  load: (spec: { id: string; factory: (require: (m: string) => unknown) => { inject: string[]; apply: (ctx: PluginCtx) => void } }) => void;
}): void {
  loader.load({
    id: 'dsh-vdesktop',
    factory: (require: (m: string) => unknown) => {
      const React = require('react') as {
        createElement: (type: unknown, props: Record<string, unknown> | null, ...children: unknown[]) => unknown;
        useState: <T>(init: T) => [T, (v: T | ((prev: T) => T)) => void];
        useEffect: (fn: () => void | (() => void), deps?: unknown[]) => void;
        useRef: <T>(init: T) => { current: T };
      };
      const h = React.createElement;

      return {
        inject: ['slots', 'locale'],
        apply(ctx: PluginCtx) {
          ctx.effect(() =>
            ctx.locale.register('vdesktop', {
              zh: {
                toggle: '虚拟桌面',
                open: '打开虚拟桌面窗口',
                close: '关闭',
                refresh: '刷新桌面列表',
                noDesktop: '（无虚拟桌面，可先用 vdesk_desktop_create 创建）',
              },
              en: {
                toggle: 'Virtual Desktop',
                open: 'Open virtual desktop window',
                close: 'Close',
                refresh: 'Refresh desktop list',
                noDesktop: '(no virtual desktop; create one via vdesk_desktop_create)',
              },
            }),
          );

          ctx.slots.inject('shell.overlay', () =>
            ctx.slots.register(
              { name: 'shell.overlay', id: 'dsh-vdesktop', locale: 'vdesktop' },
              ({ t }) => {
                const [open, setOpen] = React.useState(false);
                const [info, setInfo] = React.useState<FrameInfo | null>(null);
                const [desktop, setDesktop] = React.useState('');
                const [reprobe, setReprobe] = React.useState(0);
                // v0.2.5: true once the first probe finishes. Until then show no
                // corner UI, so an async probe race cannot flash a black square.
                const [probed, setProbed] = React.useState(false);
                const rootRef = React.useRef<HTMLElement | null>(null);
                const panelRef = React.useRef<HTMLElement | null>(null);
                const resizeHandleRef = React.useRef<HTMLElement | null>(null);
                // v0.2.4: detect touch/narrow devices reliably. On mobile WebUI
                // without a viewport meta, window.innerWidth can report 980 even
                // on a 393px phone, so combine coarse-pointer with screen width.
                const _initNarrow = typeof window !== 'undefined' && (
                  window.matchMedia('(pointer: coarse)').matches ||
                  Math.min(window.innerWidth, window.screen?.width || 9999) < 700
                );
                const [narrow, setNarrow] = React.useState<boolean>(_initNarrow);
                // mini preview refresh tick (only drives the small <img>, not the panel)
                const [previewTick, setPreviewTick] = React.useState(0);
                React.useEffect(() => {
                  if (!narrow || open) return;
                  const timer = window.setInterval(() => setPreviewTick((n: number) => n + 1), 1200);
                  return () => window.clearInterval(timer);
                }, [narrow, open]);
                React.useEffect(() => {
                  if (typeof window === 'undefined') return;
                  const onResize = () => {
                    const coarse = window.matchMedia('(pointer: coarse)').matches;
                    const small = Math.min(window.innerWidth, window.screen?.width || 9999) < 700;
                    setNarrow(coarse || small);
                  };
                  window.addEventListener('resize', onResize);
                  onResize();
                  return () => window.removeEventListener('resize', onResize);
                }, []);

                React.useEffect(() => {
                  // v0.2.4: probe even while closed, so the corner mini preview
                  // has a live frame URL from the first render onward.
                  let cancel = false;
                  const tick = () => {
                    void probeFrameServer().then((r) => {
                      if (cancel) return;
                      setProbed(true);
                      // v0.2.3: only replace info when the list actually changed,
                      // so the panel (mounted on `info`) is not torn down every poll.
                      setInfo((prev) => {
                        if (prev && r && prev.host === r.host && prev.port === r.port &&
                            prev.desktops.length === r.desktops.length &&
                            prev.desktops.every((d, i) => d === r.desktops[i])) {
                          return prev;
                        }
                        return r;
                      });
                    });
                  };
                  tick();
                  const timer = window.setInterval(tick, 3000);
                  return () => {
                    cancel = true;
                    window.clearInterval(timer);
                  };
                }, [reprobe]); // eslint-disable-line react-hooks/exhaustive-deps

                // v0.2.3: keep the selection valid as desktops come and go.
                React.useEffect(() => {
                  if (!info || info.desktops.length === 0) return;
                  if (!desktop || !info.desktops.includes(desktop)) {
                    setDesktop(info.desktops[0]);
                  }
                }, [info, desktop]);

                // v0.2.5: if the last desktop disappears, close the panel so no
                // empty black surface lingers in the corner.
                React.useEffect(() => {
                  if (probed && (!info || info.desktops.length === 0) && open) setOpen(false);
                }, [probed, info, open]);

                // 面板挂载/销毁（StrictMode 双重 effect 安全：start/destroy 幂等）
                React.useEffect(() => {
                  if (!open || !info || !desktop) return;
                  const el = rootRef.current;
                  if (!el) return;
                  const base = `${location.protocol}//${info.host}:${info.port}`;
                  const panel = new VDesktopPanel(el, {
                    desktop,
                    frameUrl: `${base}/vdesk/frame`,
                    inputUrl: `${base}/vdesk/input`,
                    scaleMode: 'contain',
                  });
                  panel.start();
                  return () => panel.destroy();
                }, [open, info, desktop]);

                // 自定义 pointer-drag 缩放（大脑 def7b21d60b0 裁决 H1(a)）：
                // CSS resize:both 的原生 grip 被 canvas(absolute 100%) 覆盖，
                // Chromium 不启动原生 resize → 右下角 18px 手柄 + setPointerCapture
                React.useEffect(() => {
                  if (!open || narrow) return; // narrow: sidebar fills viewport, no resize grip
                  const handle = resizeHandleRef.current;
                  const panel = panelRef.current;
                  if (!handle || !panel) return;
                  let dragging = false;
                  let sx = 0, sy = 0, sw = 0, sh = 0;
                  const onDown = (e: PointerEvent) => {
                    dragging = true;
                    sx = e.clientX; sy = e.clientY;
                    sw = panel.offsetWidth; sh = panel.offsetHeight;
                    try { handle.setPointerCapture(e.pointerId); } catch {}
                    e.preventDefault();
                    e.stopPropagation();
                  };
                  const onMove = (e: PointerEvent) => {
                    if (!dragging) return;
                    // b2 #8（大脑 b1 收口裁决）：硬约束——拖拽中实时把
                    // 面板宽高 clamp 进视口（右侧留 24 + 底部留 64，
                    // 左/上至少留 8），防止拖出屏幕外找不回。
                    const vw = window.innerWidth;
                    const vh = window.innerHeight;
                    const marginRight = 24;
                    const marginBottom = 64;
                    const marginLeftMin = 8;
                    const marginTopMin = 8;
                    const maxW = Math.max(240, vw - marginRight - marginLeftMin);
                    const maxH = Math.max(160, vh - marginBottom - marginTopMin);
                    // 大脑 20b070b78ff7：grip 迁移左上角后 delta 反向——
                    // 拖左/上（clientX 减小）= 面板变大。
                    const w = Math.max(240, Math.min(sw - (e.clientX - sx), maxW));
                    const h = Math.max(160, Math.min(sh - (e.clientY - sy), maxH));
                    panel.style.width = `${w}px`;
                    panel.style.height = `${h}px`;
                    // VDesktopPanel 的 ResizeObserver 100ms 防抖后重绘并同步 backing store
                  };
                  const onUp = (e: PointerEvent) => {
                    dragging = false;
                    try { handle.releasePointerCapture(e.pointerId); } catch {}
                  };
                  handle.addEventListener('pointerdown', onDown);
                  handle.addEventListener('pointermove', onMove);
                  handle.addEventListener('pointerup', onUp);
                  handle.addEventListener('pointercancel', onUp);
                  return () => {
                    handle.removeEventListener('pointerdown', onDown);
                    handle.removeEventListener('pointermove', onMove);
                    handle.removeEventListener('pointerup', onUp);
                    handle.removeEventListener('pointercancel', onUp);
                  };
                }, [open, narrow]);

                // v0.2.3: base URL for mini preview (frame only, no input worker)
                const previewBase = info
                  ? `${location.protocol}//${info.host}:${info.port}`
                  : '';

                // v0.2.5 (user rule): no virtual desktops => nothing at all in the
                // bottom-right corner (no black square, no empty panel). The probe
                // still runs in the effect above, so a desktop created later appears
                // on the next 3s poll; probed avoids the old async-revert race.
                if (!probed || !info || info.desktops.length === 0) return null;

                return h(
                  'div',
                  {
                    style: {
                      position: 'fixed',
                      inset: 0,
                      pointerEvents: 'none',
                      zIndex: 2147483000,
                    },
                  },
                  // v0.2.3: narrow viewport -> mini preview button (live frame thumbnail)
                  narrow
                    ? h(
                        'button',
                        {
                          type: 'button',
                          title: t('open'),
                          onClick: () => setOpen((o: boolean) => !o),
                          style: {
                            position: 'fixed',
                            right: 8,
                            bottom: 76, // above the composer / keyboard-lift area
                            width: 96,
                            height: 64,
                            padding: 0,
                            pointerEvents: 'auto',
                            background: '#000',
                            border: '2px solid #0a84ff',
                            borderRadius: 6,
                            overflow: 'hidden',
                            cursor: 'pointer',
                            boxShadow: '0 2px 10px rgba(0,0,0,.6)',
                          },
                        },
                        previewBase && desktop
                          ? h('img', {
                              src: `${previewBase}/vdesk/frame?desktop=${encodeURIComponent(desktop)}&t=${previewTick}`,
                              alt: t('toggle'),
                              style: { width: '100%', height: '100%', objectFit: 'cover', display: 'block' },
                              onError: (e: { currentTarget: HTMLImageElement }) => {
                                try { e.currentTarget.style.display = 'none'; } catch {}
                              },
                            })
                          : h('span', { style: { color: '#ddd', fontSize: 11 } }, `🖥 ${t('toggle')}`),
                      )
                    : h(
                        'button',
                        {
                          type: 'button',
                          title: t('open'),
                          onClick: () => setOpen((o: boolean) => !o),
                          style: {
                            position: 'fixed',
                            right: 24,
                            bottom: 24,
                            pointerEvents: 'auto',
                            padding: '8px 14px',
                            background: '#1b1b1b',
                            color: '#ddd',
                            border: '1px solid #444',
                            borderRadius: 6,
                            cursor: 'pointer',
                            font: '13px/1.4 system-ui',
                          },
                        },
                        `🖥 ${t('toggle')}`,
                      ),
                  open &&
                    h(
                      'div',
                      {
                        ref: panelRef as unknown as (el: HTMLElement | null) => void,
                        style: narrow
                          ? {
                              // v0.2.4: enlarged floating panel, NOT fullscreen —
                              // keeps the chat visible around the edges.
                              position: 'fixed',
                              left: '50%',
                              top: '50%',
                              transform: 'translate(-50%, -50%)',
                              width: 'min(94vw, 900px)',
                              height: 'min(72dvh, 680px)',
                              maxWidth: 'calc(100vw - 24px)',
                              maxHeight: 'calc(100dvh - 120px)',
                              overflow: 'hidden',
                              border: '1px solid #0a84ff',
                              borderRadius: 8,
                              background: '#111',
                              pointerEvents: 'auto',
                              display: 'flex',
                              flexDirection: 'column',
                              zIndex: 2147483001,
                              boxShadow: '0 8px 32px rgba(0,0,0,.75)',
                            }
                          : {
                              position: 'fixed',
                              right: 24,
                              bottom: 64,
                              width: 'min(720px, calc(100vw - 48px))',
                              height: 'min(480px, calc(100vh - 96px))',
                              maxWidth: 'calc(100vw - 48px)',
                              maxHeight: 'calc(100vh - 96px)',
                              overflow: 'hidden',
                              border: '1px solid #444',
                              background: '#111',
                              pointerEvents: 'auto',
                              display: 'flex',
                              flexDirection: 'column',
                            },
                      },
                      h(
                        'div',
                        {
                          style: {
                            display: 'flex',
                            gap: 8,
                            alignItems: 'center',
                            padding: '4px 6px',
                            background: '#1b1b1b',
                            borderBottom: '1px solid #333',
                            color: '#ddd',
                            font: '12px/1.4 system-ui',
                          },
                        },
                        info && info.desktops.length > 0
                          ? h('select', {
                              value: desktop,
                              onChange: (e: { target: { value: string } }) =>
                                setDesktop(e.target.value),
                              style: {
                                background: '#222',
                                color: '#ddd',
                                border: '1px solid #444',
                                borderRadius: 3,
                                padding: '2px 4px',
                              },
                            },
                              info.desktops.map((d: string) =>
                                h('option', { key: d, value: d }, d),
                              ))
                          : h('span', { style: { color: '#888' } }, t('noDesktop')),
                        h(
                          'button',
                          {
                            type: 'button',
                            title: t('refresh'),
                            onClick: () => setReprobe((n: number) => n + 1),
                            style: {
                              background: '#333',
                              color: '#eee',
                              border: '1px solid #444',
                              borderRadius: 3,
                              padding: '2px 8px',
                              cursor: 'pointer',
                            },
                          },
                          '⟳',
                        ),
                        h('span', { style: { flex: 1 } }),
                        h(
                          'button',
                          {
                            type: 'button',
                            onClick: () => setOpen(false),
                            style: {
                              background: '#333',
                              color: '#eee',
                              border: '1px solid #444',
                              borderRadius: 3,
                              padding: '2px 8px',
                              cursor: 'pointer',
                            },
                          },
                          `✕ ${t('close')}`,
                        ),
                      ),
                      // VDesktopPanel 挂载点（flex 1）
                      h('div', {
                        ref: rootRef as unknown as (el: HTMLElement | null) => void,
                        style: {
                          flex: 1,
                          minHeight: 0,
                          minWidth: 0,
                          position: 'relative',
                        },
                      }),
                      // 自定义缩放手柄（大脑 20b070b78ff7：迁移左上角方便拖拽；
                      // 用户裁决：光标 nwse-resize；斜纹保持 315deg 原样式）
                      // resize grip only in desktop/wide mode
                      !narrow && h('div', {
                        ref: resizeHandleRef as unknown as (el: HTMLElement | null) => void,
                        style: {
                          position: 'absolute',
                          top: 0,
                          left: 0,
                          width: 18,
                          height: 18,
                          cursor: 'nwse-resize',
                          pointerEvents: 'auto',
                          zIndex: 2147483647,
                          background:
                            'linear-gradient(315deg, transparent 50%, #666 50%)',
                        },
                      }),
                    ),
                );
              },
            ),
          );
        },
      };
    },
  });
}

declare global {
  interface Window {
    __ModuleLoader__?: {
      load: (spec: {
        id: string;
        factory: (require: (m: string) => unknown) => {
          inject: string[];
          apply: (ctx: PluginCtx) => void;
        };
      }) => void;
    };
  }
}

if (typeof window !== 'undefined' && window.__ModuleLoader__) {
  install(window.__ModuleLoader__);
}
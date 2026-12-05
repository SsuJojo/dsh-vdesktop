/**
 * dsh-vdesktop Agent 工具面（12 个 vdesk_* 工具）。
 *
 * 0.2.1 修复：补回 0.2.0 漏入库的源码；vdesk_screenshot 增加 channel 参数，
 * 与面板数据面统一走 desktop 通道；save.file / desktop.close 超时上调。
 */
import type { Context } from '@deepseek-ai/cordis';
import type { SidecarSupervisor } from '../supervisor.js';

const renderJson = (_args: unknown, value: unknown) => [
  { type: 'text', text: JSON.stringify(value ?? null) },
];
const OUTPUT_SPEC = { schema: { type: 'object' }, render: renderJson };

interface ToolDef {
  name: string;
  description: string;
  parameters: Record<string, unknown>;
  output: typeof OUTPUT_SPEC;
  execute: (p: any) => Promise<unknown>;
}

function buildTools(supervisor: SidecarSupervisor): ToolDef[] {
  return [
    {
      name: 'vdesk_desktop_create',
      description: '在虚拟桌面会话里创建一个隔离桌面并启动一个 GUI 应用，返回桌面句柄、PID 与顶层窗口 HWND。',
      parameters: {
        type: 'object',
        properties: {
          name: { type: 'string', description: '桌面名，建议以 dshv- 前缀，如 dshv-e2e' },
          exe: { type: 'string', description: '可执行文件完整路径，例如 C:\\Windows\\System32\\notepad.exe' },
          args: { type: 'string', description: '可选命令行参数（单个字符串）' },
        },
        required: ['name', 'exe'],
      },
      output: OUTPUT_SPEC,
      execute: async (p) => supervisor.call('desktop.create', p, 120_000),
    },
    {
      name: 'vdesk_desktop_close',
      description: '关闭指定的虚拟桌面并终止其上的进程。',
      parameters: {
        type: 'object',
        properties: { name: { type: 'string', description: '要关闭的桌面名' } },
        required: ['name'],
      },
      output: OUTPUT_SPEC,
      execute: async (p) => supervisor.call('desktop.close', p, 120_000),
    },
    {
      name: 'vdesk_desktop_list',
      description: '列出当前所有 dshv-* 虚拟桌面。',
      parameters: { type: 'object', properties: {} },
      output: OUTPUT_SPEC,
      execute: async () => supervisor.call('desktop.list', {}),
    },
    {
      name: 'vdesk_orphan_sweep',
      description: '清理所有孤儿 dshv-* 虚拟桌面。',
      parameters: { type: 'object', properties: {} },
      output: OUTPUT_SPEC,
      execute: async () => supervisor.call('desktop.sweep', {}, 120_000),
    },
    {
      name: 'vdesk_screenshot',
      description: '对指定虚拟桌面截图并保存到 out 路径，返回图像文件信息；模型可据返回值读取画面。截图返回图像；纯文本 preset 下返回 -32070。',
      parameters: {
        type: 'object',
        properties: {
          desktop: { type: 'string' },
          out: { type: 'string', description: '截图输出文件路径（建议 jpg）' },
          fmt: { type: 'string', description: '可选 jpeg 或 png，默认 jpeg' },
          quality: { type: 'number', description: '可选 JPEG 质量 1-100，默认 80' },
          channel: { type: 'string', description: 'desktop（壁纸+任务栏+窗口，默认）或 printwindow（仅窗口）' },
        },
        required: ['desktop', 'out'],
      },
      output: OUTPUT_SPEC,
      execute: async (p) => supervisor.call('capture.shot', { channel: 'desktop', ...p }, 180_000),
    },
    {
      name: 'vdesk_zoom',
      description: '对指定桌面区域做 1x-4x 放大截图并落盘，返回图像文件信息。region=[x,y,w,h] 为桌面物理像素矩形。',
      parameters: {
        type: 'object',
        properties: {
          desktop: { type: 'string' },
          out: { type: 'string', description: '输出文件路径（建议 png）' },
          region: { type: 'array', items: { type: 'number' }, description: '[x,y,w,h]' },
          scale: { type: 'number', description: '1.0-4.0，默认 2.0' },
          fmt: { type: 'string', description: 'png 或 jpeg，默认 png' },
        },
        required: ['desktop', 'out', 'region'],
      },
      output: OUTPUT_SPEC,
      execute: async (p) => supervisor.call('capture.zoom', p, 60_000),
    },
    {
      name: 'vdesk_type',
      description: '向虚拟桌面的目标窗口写入文本，语义为整段替换（绝不追加）；未指定 hwnd 时默认写入 desktop.create 启动的窗口。Win11 记事本等 RichEdit 控件自动走 EM_REPLACESEL。',
      parameters: {
        type: 'object',
        properties: {
          desktop: { type: 'string' },
          text: { type: 'string' },
          hwnd: { type: 'number', description: '可选：指定目标窗口 HWND（含子窗），优先于自动选窗' },
        },
        required: ['desktop', 'text'],
      },
      output: OUTPUT_SPEC,
      execute: async (p) => supervisor.call('input.type', p, 45_000),
    },
    {
      name: 'vdesk_click',
      description: '向虚拟桌面的目标窗口发送鼠标点击（当前环境为 postmessage 客户区坐标）。',
      parameters: {
        type: 'object',
        properties: {
          desktop: { type: 'string' },
          x: { type: 'number' },
          y: { type: 'number' },
          button: { type: 'string', description: 'left 或 right，默认 left' },
        },
        required: ['desktop', 'x', 'y'],
      },
      output: OUTPUT_SPEC,
      execute: async (p) => supervisor.call('input.click', p),
    },
    {
      name: 'vdesk_read_text',
      description: '读取虚拟桌面目标窗口的文本（优先读 Edit/RichEdit 子窗，读不到再读顶层窗口）。',
      parameters: {
        type: 'object',
        properties: {
          desktop: { type: 'string' },
          hwnd: { type: 'number', description: '可选：指定目标窗口 HWND' },
        },
        required: ['desktop'],
      },
      output: OUTPUT_SPEC,
      execute: async (p) => supervisor.call('input.read_text', p),
    },
    {
      name: 'vdesk_save_file',
      description: '读取当前桌面目标窗口文本并写入到指定文件路径。',
      parameters: {
        type: 'object',
        properties: {
          desktop: { type: 'string' },
          path: { type: 'string', description: '目标文件路径，例如 D:\\test.txt' },
          hwnd: { type: 'number', description: '可选：指定目标窗口 HWND' },
        },
        required: ['desktop', 'path'],
      },
      output: OUTPUT_SPEC,
      execute: async (p) => supervisor.call('save.file', p, 45_000),
    },
    {
      name: 'vdesk_keyboard',
      description: '键盘动作：type 写入文本；press 按下单键（如 Enter/F5/F12）；hotkey 组合键（如 ctrl+s / ctrl+shift+i）。',
      parameters: {
        type: 'object',
        properties: {
          desktop: { type: 'string' },
          action: { type: 'string', description: 'type 或 press 或 hotkey' },
          text: { type: 'string', description: '仅 type 用' },
          key: { type: 'string', description: '仅 press 用，如 enter/escape/f5/f12' },
          keys: { type: 'array', items: { type: 'string' }, description: '仅 hotkey 用，如 ["ctrl","s"]' },
          hwnd: { type: 'number', description: '可选：指定目标窗口 HWND' },
          repeat: { type: 'number' },
          perCharDelayMs: { type: 'number' },
        },
        required: ['desktop', 'action'],
      },
      output: OUTPUT_SPEC,
      execute: async (p) => supervisor.call('input.keyboard', p, 45_000),
    },
    {
      name: 'vdesk_mouse',
      description: '鼠标动作：move/click/double_click/right_click/middle_click/drag/scroll。坐标为桌面物理像素。',
      parameters: {
        type: 'object',
        properties: {
          desktop: { type: 'string' },
          action: { type: 'string' },
          x: { type: 'number' },
          y: { type: 'number' },
          x2: { type: 'number', description: 'drag 终点 x' },
          y2: { type: 'number', description: 'drag 终点 y' },
          steps: { type: 'number' },
          delta: { type: 'number', description: 'scroll 滚动量，正为向上' },
        },
        required: ['desktop', 'action'],
      },
      output: OUTPUT_SPEC,
      execute: async (p) => supervisor.call('input.mouse', p, 45_000),
    },
    {
      name: 'vdesk_window_tree',
      description: '获取虚拟桌面的窗口控件树（顶层窗 + 子控件），返回 hwnd/class/title/rect/visible/isText/children。用结构化 UI 替代反复截图，先看树再决定点哪。',
      parameters: {
        type: 'object',
        properties: {
          desktop: { type: 'string' },
          maxDepth: { type: 'number', description: '最大深度 1-10，默认 5' },
          maxNodes: { type: 'number', description: '最大节点数 1-500，默认 120' },
          includeHidden: { type: 'boolean', description: '是否包含隐藏/工具窗口，默认 false' },
        },
        required: ['desktop'],
      },
      output: OUTPUT_SPEC,
      execute: async (p) => supervisor.call('window.tree', p, 45_000),
    },
    {
      name: 'vdesk_window_find',
      description: '按窗口类名或标题子串查找控件并返回 hwnd；textOnly=true 只找可输入控件。把 hwnd 传给 vdesk_click/vdesk_type 可直接操作，免去坐标换算。',
      parameters: {
        type: 'object',
        properties: {
          desktop: { type: 'string' },
          class: { type: 'string', description: '类名子串，如 Notepad/Edit/RichEdit' },
          title: { type: 'string', description: '标题子串' },
          textOnly: { type: 'boolean', description: '只返回可文本输入控件' },
          limit: { type: 'number', description: '最多返回条数，默认 30' },
        },
        required: ['desktop'],
      },
      output: OUTPUT_SPEC,
      execute: async (p) => supervisor.call('window.find', p, 45_000),
    },
    {
      name: 'vdesk_dismiss_dialog',
      description: '关闭虚拟桌面上的模态确认框（如记事本“保存更改？”），可指定按钮标题列表；默认点“不保存/Don’t Save/取消”。当窗口树里看不到模态框但截图里有时用。',
      parameters: {
        type: 'object',
        properties: {
          desktop: { type: 'string' },
          titles: {
            type: 'array',
            items: { type: 'string' },
            description: '要点击的按钮标题，按顺序匹配；默认 ["不保存","Don\'t Save","取消","Cancel"]',
          },
        },
        required: ['desktop'],
      },
      output: OUTPUT_SPEC,
      execute: async (p) => supervisor.call('desktop.dismiss_dialog', p, 30_000),
    },
  ];
}

export function registerTools({ ctx, supervisor }: { ctx: Context; supervisor: SidecarSupervisor }): void {
  try {
    const computerUse = (ctx as any).computerUse;
    if (computerUse && typeof computerUse.register === 'function') {
      computerUse.register('vdesktop');
    }
  } catch (e) {
    (ctx as any).logger?.warn?.('[dsh-vdesktop] computerUse slot skipped: ' + String(e));
  }
  const tools = (ctx as any).tools;
  if (!tools || typeof tools.register !== 'function') {
    throw new Error('ctx.tools.register unavailable');
  }
  for (const t of buildTools(supervisor)) {
    tools.register(t);
  }
}

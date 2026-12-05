import type { Context } from '@deepseek-ai/cordis';

export const TEXT_ONLY_CODE = -32070;
export const TEXT_ONLY_MSG =
  '当前模型不支持图像输入；vdesk_screenshot / vdesk_zoom 需要多模态模型。请切换到支持图片输入的模型后重试。';

/**
 * 0.2.2：不再硬编码 local-qwen / deepseek-official / deepseek-flash 这些
 * 特定 preset 名（与本机 magpie provider 体系不匹配，属无效逻辑）。
 * 改为由配置显式声明哪些 preset 是纯文本；未配置则不拦截。
 */
export function attachModelGuard(ctx: Context, textOnlyPresets: string[] = []): void {
  if (!Array.isArray(textOnlyPresets) || textOnlyPresets.length === 0) return;
  const blocked = new Set(textOnlyPresets.map((s) => String(s).toLowerCase()));
  const ev: any = (ctx as any).events ?? ctx;
  ev.on?.('model.before-call', (e: any) => {
    if (e?.provider === 'vdesktop' && e?.capability === 'image') {
      const preset = String(e?.modelPreset ?? '').toLowerCase();
      if (blocked.has(preset)) {
        const err: any = new Error(TEXT_ONLY_MSG);
        err.code = TEXT_ONLY_CODE;
        throw err;
      }
    }
  });
}

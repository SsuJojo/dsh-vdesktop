# dsh-vdesktop

在隔离的 Win32 虚拟桌面（`CreateDesktopW`）里运行 GUI 应用：用户当前屏幕看不到这些窗口，Agent 通过 `vdesk_*` 工具截图/点击/输入，DSH Web GUI 面板可实时观看并直接操作。

## 使用

1. 让 Agent 创建桌面：`vdesk_desktop_create(name="dshv-xxx", exe="C:\\Windows\\System32\\notepad.exe")`。
2. DSH Web GUI 右下角点「🖥 虚拟桌面」打开面板，选桌面即可看画面、鼠标点击、底部输入框发文本。
3. 用 `vdesk_desktop_list` / `vdesk_desktop_close` 管理生命周期。

## 工具

`vdesk_desktop_create` / `vdesk_desktop_close` / `vdesk_desktop_list` / `vdesk_orphan_sweep` /
`vdesk_screenshot` / `vdesk_zoom` / `vdesk_type` / `vdesk_click` / `vdesk_keyboard` /
`vdesk_mouse` / `vdesk_read_text` / `vdesk_save_file`。

`vdesk_type` / `vdesk_read_text` / `vdesk_save_file` 支持可选 `hwnd` 参数指定目标窗口（含 RichEdit 子窗）。

## 限制

- 帧数据面默认绑 `127.0.0.1`，端口 8790–8809 自动探测；面板与服务端同机即可，无需额外配置。
- 中文/emoji 输入经 UTF-8 JSON-RPC 传输，需 Python 3.9+。
- 0.2.1 修复了 0.2.0 的输入写不进、截图黑帧、中文乱码、save/close 超时等问题。

# 变更记录

本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/)；版本号与 `backend/app/__init__.py`、`frontend/package.json`、
`mobile/android/app/build.gradle`、`desktop/build.ps1` 保持一致。

更早的 3.0 / 3.1 版本没有单独记录变更条目，能力说明见 [README](README.md) 的「V3.0 变化」「V3.1 变化」表格。

## [未发布]

### 工程与文档

- README 全面校对：环境要求、快速开始（Docker 与本地）、按 `.env.example` 逐项对齐的配置表、目录结构、常见问题、许可。
- 新增本变更记录（CHANGELOG）。
- CI 增加免依赖的 `syntax` job（`python -m compileall` + `node --check` + 前端 `node --test`），并为同一分支的排队任务加上 `concurrency` 取消。
- `.gitignore` 补充签名文件（`*.keystore`、`*.jks`、`keystore.properties`）、证书扩展名与桌面/移动构建产物。
- 桌面与移动端构建文档去掉只适用于作者本机的绝对路径；`desktop/build.ps1` 的 WebView2 SDK 默认目录改为 `%LOCALAPPDATA%`。

### 修复

- WebDAV 客户端 `User-Agent` 不再写死旧版本号，改为读取 `app.__version__`。
- `MOONSHOT_REASONER_MODEL` 的代码默认值与 `.env.example` 对齐为 `kimi-k3.1-pro`。
- 服务端启动日志不再把“未配置 `DEEPSEEK_API_KEY`”报成错误倾向的警告；改为说明 BYOK 模式，只有开启服务端兜底却没配 Key 时才告警。
- 删除后端未使用的 `_empty_config` 与 `basic_header`；文档中的示例模型名与演示启动参数更新为 3.2 的实际行为。

## [3.2.0] - 2026-11-28

### 新增

- **本地模型 Provider**：「设置 → AI 接入 → 本地模型」可填 Ollama / LM Studio / vLLM 等 OpenAI 兼容地址（默认 `http://127.0.0.1:11434/v1`），无需 API Key，并支持一键检测本机模型（`GET /api/settings/ai/local/models`）。
- 多 Provider 凭证：`user_ai_settings.provider_keys` 分别保存 DeepSeek / Moonshot 的加密 Key、hint 与 base_url，以及本地模型的 base_url；模型决定 Provider，Key 只用于对应 Provider。
- 上下文按 token 预算吃满模型窗口：默认 1M（`DEFAULT_CONTEXT_WINDOW=1048576`），自定义网关最高 2M（`MAX_CONTEXT_WINDOW=2000000`）。
- 客户端：Windows 便携版（WebView2）与 Android APK 更新到 3.2.0，放在 `docs/downloads/` 并由 Release 工作流附加。

### 变更

- 界面统一为无衬线字体；侧边栏只保留新建、搜索、会话、记忆库、插件、设置；顶栏合并为一个模型标签 + 更多菜单。
- 空场只保留标题、说明和输入框，移除大卡片与重复入口；会话列表改为单行标题 + 时间。
- 本地模型只走用户自己配置的地址；云端 DeepSeek / Kimi 的 Key 仍分别加密保存。
- 仓库与文档版本号统一为 `3.2.0`。

### 已知限制

- 生成任务保存在进程内，必须单 worker 运行，不能直接水平扩容（见 README「已知限制」）。

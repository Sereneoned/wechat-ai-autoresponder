<div align="center">

<img src="docs/images/hero-cover.jpg" alt="WeChat 4.x AI Auto-Responder Hero Cover" width="100%" />

# WeChat 4.x AI Auto-Responder

**面向 Windows 与 macOS（Apple Silicon / Intel）微信 4.x（`Weixin.exe` / `WeChat.app`）与旧版的零 Hook、零协议破解 AI 智能辅助回复与草稿审批系统**

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS-0EA5E9)](#四5-分钟快速上手)
[![FastAPI](https://img.shields.io/badge/FastAPI-Web%20Console-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Zero-Hook](https://img.shields.io/badge/WeChat%204.x-Zero--Hook%20%2F%20No%20Protocol%20Crack-16A34A)](#一为什么做这个项目)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

[GitHub 仓库](https://github.com/Sereneoned/wechat-ai-autoresponder) · [Gitee 镜像](https://gitee.com/Sereneoned/wechat-ai-autoresponder) · [💻 本地免费小模型教程（Ollama）](docs/LOCAL_MODEL_GUIDE.md) · [配套只读插件 wechat-readonly](https://github.com/Sereneoned/wechat-readonly-mcp) · [作者主页](https://sereneoned.github.io/Serene/)

</div>

---

## 一、为什么做这个项目？

很多人在做“**微信接入 AI 自动回复 / 智能客服**”时，通常会撞上三堵墙：

1. **云端 iPad 协议 / 逆向协议方案封号风险极高**：通过模拟 iPad 协议扫码挂在云端容器里虽然方便，但属于非官方客户端接入，极易因为异常设备指纹、异地 IP 或固定心跳节奏触发微信风控甚至封号；一旦微信升级协议，整个服务还可能瞬间不可用。
2. **DLL 注入 / 内存 Hook 方案在微信 4.x（`Weixin.exe`）时代全面失效**：微信 4.x 全面重构了架构，传统内存 Hook 不仅一升级就崩，还存在极高的账号安全与合规风险。
3. **简单的“收到就秒回”脚本极易翻车**：对方连发三句短消息被拆成三条傻回、跟对方机器人陷入死循环互轰、AI 乱承诺报价或转账信息、主人已经亲自介入聊天 AI 还在旁边疯狂插嘴、甚至窗口切错导致把消息串台发给老板……

**这个项目的核心意义**，就是提供一条**“零内存注入、零协议破解、默认人在回路（Human-in-the-Loop）、把防误发与防风控做成一等公民”**的工程化落地路径：

| 对比维度 | 云端 iPad 协议方案 | 传统内存 Hook / DLL 注入 | **本项目（零 Hook 桌面闭环）** |
| :--- | :--- | :--- | :--- |
| **微信 4.x 支持** | 依赖第三方逆向维护，易失效 | 极易随小版本升级崩溃 | **原生适配 Windows（`Weixin.exe` / `WeChat.exe`）与 macOS（`WeChat.app`）** |
| **侵入性与风控特征** | 非官方协议接入，封号风险高 | 注入进程内存，风控极高 | **零 Hook、零协议破解**，Windows 走 UIA / macOS 走系统辅助功能（Accessibility） |
| **防串台 / 防误发能力** | 依赖代码自行处理 | 容易并发抢焦点 | **标题栏强校验 + 剪贴板自动还原**，校验不匹配立即 `Esc` 中止 |
| **防机器人互轰与人工接管** | 多数无内置保护 | 需自行二次开发 | **内置人工接管自动静音 + Ping-Pong 互轰熔断 + 敏感词强制转草稿** |
| **适用运行环境** | Linux 云服务器 | Windows 桌面 | **专用常驻 Windows / Mac 电脑或图形会话云桌面（需保持微信主窗口展开）** |
| **最佳实践定位** | 仅建议测试小号折腾 | 不建议主力号使用 | **草稿审批提效（默认）+ 白名单精准辅助** |

---

## 二、能实现什么功能？

### 1. 三态安全运行模式（控制台一键热切换）
- **`draft_approval`（半自动草稿审批 · 默认推荐）**：收到来信后，AI 自动结合上下文生成回复草稿并规划好拟人延迟，推送到 Web 控制台待审箱；你可以在网页里**直接修改文案**，点击“按拟人延迟发送”或“立即发送”，实现 **100% 零误发**。
- **`whitelist_auto`（白名单全自动）**：仅对明确加入白名单的好友、以及白名单群聊中命中触发词（如 `@我`、`AI助手`）的消息执行全自动回复；其余所有联系人一律静默忽略。
- **`dry_run`（全链路安全演练）**：完整走完监听、防抖、频控、AI 推理、延迟与分段逻辑并写入审计日志，但**最后一步绝不触碰真实微信窗口和剪贴板**。

### 2. 双消息监听适配器（Windows & macOS 自动路由，配置一键切换）
- **`local_db`（本机推荐）**：无缝复用本地微信 4.x 只读插件 [wechat-readonly-mcp](https://github.com/Sereneoned/wechat-readonly-mcp)（v1.2.0 起已同时支持 **Windows 与 macOS**；零修改原插件、绝不打印或暴露数据库密钥），增量轮询最新消息，并能**精准识别“主人自己手动发出的消息”**，瞬间触发该会话自动静音。
- **`uia`（零数据库依赖 · 适合独立交付）**：
  - **Windows**：通过 UI Automation 扫描微信会话列表未读红点与 `[有人@我]` 标记；
  - **macOS**：自动切换为系统辅助功能（JXA / System Events Accessibility）扫描左侧会话列表与未读角标，**无需任何本地数据库或密钥**，开箱即用。

### 3. 四阶段拟人化随机延迟引擎（拒绝机械“秒回”）
- **会话防抖聚合（Debounce）**：对方一口气连发“在吗 / 想问个事 / 怎么部署”时，系统动态等待 `4–9s`（总等待封顶 `18s`），合并成一条完整语境再请求 AI。
- **阅读 + 对数正态思考 + 动态打字**：按对方来信长度估算阅读耗时，叠加右偏对数正态分布的思考时间与随机打字速率（`4.5–8.5 字/秒`），并**自动扣除 LLM 接口实际推理耗时**。
- **长文自然拆段**：超过阈值（默认 `140` 字）时按自然段或句末标点拆成最多 2 条微信气泡发送，段间自动插入 `1.8–4.2s` 随机停顿；且自动登记**逐段回显指纹**，绝不会误把自己的第 1 段气泡当成人工插话。
- **作息时段与 UI 微抖动**：非活跃时段（如 `23:00–08:00`）自动降级为人工草稿；桌面聚焦、搜索、粘贴与回车动作之间自动加入随机微抖动。

### 4. 四级滑动窗口频控 + 四大保命熔断器（SQLite 持久化，重启不丢）
- **L1 单聊冷却**：同一会话两次自动回复间隔不低于 `20s`。
- **L2 单聊 10 分钟 / 单日上限**：默认 `4 条 / 10 分钟`、`20 条 / 天`，超限自动静音该会话并转人工。
- **L3 全局 1 分钟 / 1 小时上限 + 活跃强休**：默认 `2 条 / 分钟`、`25 条 / 小时`；每连续发出 `8` 条消息强制全局休息 `120–240s`。
- **L4 全账号每日硬封顶**：默认 `80 条 / 天`，触顶自动触发全局急停并告警。
- **四大保命熔断器**：
  1. **人工接管静音**：一旦监测到主人在该会话手动发消息（包含 LLM 推理过程中插话），立即取消缓冲与待发任务并静音该会话 `30 分钟`。
  2. **Ping-Pong 机器人互轰熔断**：`180s` 内高频互回达到 `4` 轮自动锁定静音 `1 小时`，杜绝双 AI 互刷。
  3. **桌面发送连败防串台熔断**：发送校验连续失败 `2` 次立刻全局急停；同时发送失败的草稿会自动退回“待审”状态并附带失败原因，绝不丢失。
  4. **敏感业务词降级保护**：无论是对方来信还是 AI 生成的回复，只要命中 `转账 / 收款 / 打款 / 银行卡 / 合同 / 报价 / 退款 / 投诉 / 密码 / 验证码` 等关键词，**即使在全自动模式下也会强制降级为人工草稿审批**。

### 5. 云端 API + 本地免费小模型双模式 & Apple 液态玻璃“零黑话”控制台
- **自由切换云端与本地**：在控制台 **「AI 性格与连接」** 里提供四张可视化模式卡片，一键切换：
  - **☁️ 云端大模型 API**：内置 DeepSeek / 硅基流动 / OpenAI 快捷填入，API Key 自动脱敏；
  - **💻 本地免费小模型（Ollama）**：**零费用、聊天记录不出电脑**，控制台内置 **[Ollama 官网下载直链](https://ollama.com/download)**、自动检测本机运行状态、一键拉起后台服务、推荐中文小模型（`qwen3.5:4b` / `qwen3:8b` / `gemma4:e4b` / `qwen2.5:3b`）一键后台下载与进度条、强制绕过本地代理（防 Clash 502）、默认关闭慢思考并双层清洗 `<think>` 标签（绝不把内心戏发进微信）；
  - **📚 Dify 知识库工作流**（按会话持久化 `conversation_id`）与 **🧪 免费模拟体验（`mock_echo`）**；
  - 内置 **「💬 试聊一句」** 功能：选好模型立刻发一句话测试真实回复质量与耗时，全程不碰微信。
- 专为**非技术普通用户**打造的 Apple Liquid Glass 亮色毛玻璃大圆角控制台（`http://127.0.0.1:8765`），彻底去掉晦涩英文参数，划分为 5 个直白清晰的面板：**「消息审核」**（直接改字再发）、**「允许回复谁」**（白名单与“你一说话 AI 就自动闭嘴”避让状态）、**「AI 性格与连接」**（云端 API / 本地小模型一键切换 + 3 套语气模板 + 实时试聊）、**「回复节奏与安全」**（提供**超稳保守 / 日常均衡 / 高效辅助**三档一键省心预设，进阶参数默认折叠）、**「放心试玩与记录」**（零风险沙盒演练与全中文运行日志）。

> 💡 **零费用本地跑教程**：想不买 API Key 直接在自己电脑上跑自然流畅的中文小模型？请直接看保姆级指南 👉 **[本地免费小模型使用教程（docs/LOCAL_MODEL_GUIDE.md）](docs/LOCAL_MODEL_GUIDE.md)**（内含 [Ollama 官网直链](https://ollama.com/download)、按内存选模型表、C 盘改 D 盘、代理冲突、首条冷加载等全套避坑解答）。

---

## 三、系统架构与控制台实拍

### 端到端安全流水线架构

<img src="docs/images/architecture.jpg" alt="WeChat 4.x AI Auto-Responder Architecture" width="100%" />

### 本地 Web 控制台实拍（Apple 液态玻璃风格 · 沙盒演练态）

<img src="docs/images/console-preview.png" alt="Web Console Preview" width="100%" />

---

## 四、5 分钟快速上手（Windows & macOS）

### 环境要求
- **Windows**：Windows 10 / 11 + 微信桌面端 `Weixin.exe` 4.x（或 `WeChat.exe` 3.9）+ Python `3.11+`
- **macOS**：macOS 13+（Apple Silicon M 系列 / Intel 均支持）+ `WeChat.app` 4.x + Python `3.10+`

### 方式 1：Windows 一键启动（推荐）

```powershell
git clone https://github.com/Sereneoned/wechat-ai-autoresponder.git
# 国内用户可用 Gitee 镜像：
# git clone https://gitee.com/Sereneoned/wechat-ai-autoresponder.git

cd wechat-ai-autoresponder
.\start.ps1
```

### 方式 2：macOS 一键启动（推荐）

```bash
git clone https://github.com/Sereneoned/wechat-ai-autoresponder.git
# 国内用户可用 Gitee 镜像：
# git clone https://gitee.com/Sereneoned/wechat-ai-autoresponder.git

cd wechat-ai-autoresponder
chmod +x start_mac.sh
./start_mac.sh
```

**macOS 首次使用一次性授权（零 Hook 安全前提）**：
1. 打开 **「系统设置 → 隐私与安全性 → 辅助功能」**，勾选你用来启动脚本的终端（如 `Terminal` / `iTerm` / VS Code / Cursor）；
2. 首次运行 `start_mac.sh` 时，若本机尚未安装 `wechat-readonly` 插件，会自动把 `listener.mode` 设为纯桌面扫描 `uia`（开箱即用，无需配置数据库）；
3. 若希望在 macOS 上也开启**本地只读数据库监听 + 主人插话精准自动避让**，先安装 [wechat-readonly-mcp (v1.2.0+ macOS 版)](https://github.com/Sereneoned/wechat-readonly-mcp) 并运行一次 `sudo python3 scripts/macos_setup_keys.py`，再在控制台切回 `local_db` 即可；
4. Apple Silicon（M1/M2/M3/M4）的统一内存跑本地 **Ollama 小模型**（如 `qwen3.5:4b` / `qwen3:8b`）体验极佳，控制台可直接一键检测、拉起并下载。

脚本会自动创建虚拟环境 `.venv`、按平台安装 `requirements.txt`（macOS 自动跳过 Windows 专属依赖）、生成本地 `config.yaml`，并在服务就绪后自动打开 `http://127.0.0.1:8765`。

### 方式 3：手动安装与启动

```powershell
# Windows
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item config.example.yaml config.yaml
.\.venv\Scripts\python.exe -m app.main
```

```bash
# macOS
python3 -m venv .venv
.venv/bin/python3 -m pip install -r requirements.txt
cp config.example.yaml config.yaml
.venv/bin/python3 -m app.main
```

### 零风险体验三步走（推荐先演练再接真人）
1. 打开控制台后，直接切到 **「放心试玩与记录」**，依次点击“① 模拟好友连发 3 句话”、“② 模拟对方问「报价 + 转账」”、“③ 模拟你自己插话接管”，体验防抖合并、敏感词自动降级审批与人工接管避让（**全程不碰真实微信**）。
2. 在 **「AI 性格与连接」** 中二选一：
   - **想零费用本地运行**：点选 **「💻 本地免费小模型」** → 点面板内直链前往 [Ollama 官网](https://ollama.com/download) 安装 → 点 **「⚡ 一键启动」** 并 **「一键下载 `qwen3.5:4b`」** → 点下方 **「发一句试试」** 亲眼验收回复质量（详见 [本地免费小模型教程](docs/LOCAL_MODEL_GUIDE.md)）；
   - **想用云端大模型**：点选 **「☁️ 云端大模型 API」**，快捷填入 DeepSeek / OpenAI / Dify 密钥（也支持环境变量 `WX_OPENAI_API_KEY` / `WX_DIFY_API_KEY` 不落盘），点“测一下能不能连上”。
   - 顺便在 **「回复节奏与安全」** 里一键选好“超稳保守 / 日常均衡 / 高效辅助”预设。
3. 展开微信主窗口（不要缩进系统托盘），先用默认的 **人工先看再发** 模式仅把自己的小号或测试群加入白名单试跑两天，确认顺手后再决定是否切换到 **白名单自动回**。

---

## 五、独立部署给他人使用（纯 UIA 零数据库模式）

如果你要把这套系统交付给其他 Windows 机器（对方未安装 `wechat-readonly` 插件）：
1. 在目标机拉取仓库后，将 `config.example.yaml` 复制为 `config.yaml`。
2. 把 `listener.mode` 修改为 `"uia"`（纯桌面 UIA 监听，零数据库与密钥依赖），填入对方自己的 LLM API Key 与白名单即可。
3. **部署建议**：强烈建议运行在**专用闲置 Windows 主机或保持图形会话激活的 Windows 云桌面**上，避免与日常办公共用鼠标焦点和剪贴板；同时建议在微信设置中关闭自动更新。

---

## 六、项目结构与核心 API

```text
wechat-ai-autoresponder/
├── app/
│   ├── main.py                    # FastAPI 入口与生命周期管理
│   ├── api.py                     # 控制台 REST API（状态/草稿/白名单/熔断/演练/日志）
│   ├── config.py                  # Pydantic 强校验配置、YAML 原子保存与密钥脱敏
│   ├── engine.py                  # 核心编排引擎（防抖 -> 频控 -> LLM -> 串行发送队列）
│   ├── delay_engine.py            # 4 阶段拟人化延迟、拆段与作息窗口
│   ├── rate_limiter.py            # L1-L4 滑动窗口频控与 4 大安全熔断器
│   ├── storage.py                 # 线程安全 SQLite 持久化（WAL 模式 + 自动修剪）
│   ├── listeners/
│   │   ├── local_db_listener.py   # 适配器 A：复用本机 wechat-readonly 只读库（Windows & macOS）
│   │   ├── uia_listener.py        # 适配器 B (Windows)：纯 UIA 红点与 @我 监听
│   │   └── macos_ax_listener.py   # 适配器 B (macOS)：纯 Accessibility (JXA) 红点与 @我 监听
│   ├── llm/
│   │   ├── base.py                # 统一接口 + <think>/<|think|> 思考标签双层清洗器
│   │   ├── openai_compat.py       # 云端 API（DeepSeek / OpenAI / 硅基流动，本机自动绕过代理）
│   │   ├── ollama_local.py        # 本地 Ollama 引擎（Windows & macOS 自动探测/启动/拉模/关慢思考）
│   │   ├── dify.py                # Dify Chat-Messages API（持久化 conversation_id）
│   │   └── factory.py             # 提供商工厂 + 零费用本地 MockEchoProvider
│   ├── sender/
│   │   ├── wechat_uia_sender.py   # Windows：PID 绑定 + UIA 标题强校验 + 输入框定位 + 剪贴板还原
│   │   ├── wechat_macos_sender.py # macOS：Accessibility 标题强校验 + Cmd+F/Cmd+V + pbcopy 剪贴板还原
│   │   └── dry_run.py             # Dry-Run 无侵入演练发送器
│   └── web/
│       └── index.html             # 单文件 Apple 液态玻璃零黑话控制台
├── docs/
│   ├── LOCAL_MODEL_GUIDE.md       # 本地免费小模型（Ollama）保姆级安装与避坑教程
│   └── images/                    # 封面图、架构图与控制台实拍
├── tests/                         # 26 项端到端、macOS 适配、本地模型清洗与边界单元测试
├── config.example.yaml            # 完整注释的配置模板（无个人敏感路径/密钥）
├── requirements.txt               # 跨平台依赖（PEP 508 自动隔离 Windows 专属包）
├── start.ps1                      # Windows 一键启动脚本（端口就绪后再开浏览器）
└── start_mac.sh                   # macOS 一键启动脚本（自动配置 Mac 进程名与开箱默认）
```

### 运行测试

```bash
# Windows: .\.venv\Scripts\python.exe -m pytest -v
# macOS:   .venv/bin/python3 -m pytest -v
```

当前覆盖完整自动化回归测试（详见 `tests/`），包含防抖合并、同名会话身份歧义 Fail-Closed 拦截、多段拆发回显预注册与单次消费防误吞人工接管、分段失败仅重试剩余段落与段间取消/标题复检、发送三态（`sent`/`failed`/`unknown`）及本地库落地确认、双次点击防重复发送、4 级 SQLite 双桶隔离频控与 4 大熔断器、非回环地址 API 强制认证与 CSRF 拦截、多格式与防覆盖剪贴板保护、OpenAI/Ollama/Dify 适配、环境变量密钥不落盘与脱敏保留，以及 Windows UIA 与 macOS Accessibility 跨平台安全发送与监听测试。

---

## 七、本机控制台 vs 远程部署与合规声明

- **本机控制台（默认推荐）**：默认仅绑定回环地址 `127.0.0.1`；白名单在 `local_db` 模式下优先绑定稳定 `chat_id`（`wxid_...` / `*@chatroom`），存在同名联系人/群聊时发送器自动 Fail-Closed 拦截，建议始终为目标好友设置唯一备注名。
- **远程/云桌面部署**：若将 `server.host` 改为 `0.0.0.0` 或局域网地址，服务会强制校验至少 16 位的高强度访问令牌（推荐通过环境变量 `WX_RESPONDER_AUTH_TOKEN` 注入，避免落盘），未配置时直接拒绝启动；所有 `/api/*` 读写与控制接口均统一校验令牌并开启跨站 `Origin` 拦截。更推荐保持 `127.0.0.1` 并通过 SSH 隧道或带认证的反向代理访问。
- **安全与合规**：本项目仅面向**个人效率辅助、草稿起草与技术研究**，默认以 **半自动草稿审批（`draft_approval`）** 启动，白名单默认为空。项目采用零内存 Hook、零协议逆向的纯桌面交互与本地只读方式，但任何自动化脚本均可能受目标软件界面更新或平台使用规范限制；**严禁用于垃圾营销、批量群发骚扰或任何违反微信用户协议与法律法规的用途**。
- 请务必妥善保管本地 `config.yaml` 与 `data/state.db`（已被 `.gitignore` 严格忽略），切勿将含真实 API Key、访问令牌或聊天记录的文件提交至公开仓库。

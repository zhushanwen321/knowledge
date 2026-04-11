# Aider 源代码深度分析系列

> **分析版本**: Aider v0.86.3.dev
> **分析日期**: 2026年4月11日
> **源代码规模**: ~81 个核心源文件，~20,267 行代码
> **文档总数**: 30 个

---

## 文档导航

### 入门与架构
- [01-入门指南.md](./01-入门指南.md) - 快速入门、安装、配置、使用模式
- [02-整体架构设计.md](./02-整体架构设计.md) - 四层架构、数据流、目录结构、构建系统

### 核心系统 (10个)
- [03-核心系统-主循环与编排.md](./03-核心系统-主循环与编排.md) - main.py 入口、run() 主循环、交互/非交互模式
- [04-核心系统-Coder基类.md](./04-核心系统-Coder基类.md) - base_coder.py (2485行)、ChatChunks 系统
- [05-核心系统-编辑策略系统.md](./05-核心系统-编辑策略系统.md) - editblock/wholefile/udiff/patch 4种Coder + search_replace
- [06-核心系统-模型管理.md](./06-核心系统-模型管理.md) - models.py (1323行)、model-settings.yml、别名、元数据
- [07-核心系统-LLM通信层.md](./07-核心系统-LLM通信层.md) - llm.py、sendchat.py、openrouter.py、消息校验
- [08-核心系统-命令系统.md](./08-核心系统-命令系统.md) - commands.py (1712行)、40+斜杠命令
- [09-核心系统-仓库代码图谱.md](./09-核心系统-仓库代码图谱.md) - repomap.py (867行)、tree-sitter AST分析、缓存
- [10-核心系统-Git仓库集成.md](./10-核心系统-Git仓库集成.md) - repo.py (622行)、自动commit、.aiderignore
- [11-核心系统-历史压缩.md](./11-核心系统-历史压缩.md) - history.py、ChatSummary、递归压缩策略
- [12-核心系统-特殊Coder模式.md](./12-核心系统-特殊Coder模式.md) - architect/ask/context/help Coder

### 前端交互系统 (4个)
- [13-前端交互-终端REPL系统.md](./13-前端交互-终端REPL系统.md) - io.py (1191行)、prompt_toolkit、Vim/Emacs模式
- [14-前端交互-Markdown流式渲染.md](./14-前端交互-Markdown流式渲染.md) - mdstream.py、waiting.py、diffs.py
- [15-前端交互-语音输入.md](./15-前端交互-语音输入.md) - voice.py、sounddevice、pydub、STT
- [16-前端交互-WebGUI.md](./16-前端交互-WebGUI.md) - gui.py (Streamlit)、CLI复用

### 基础设施层 (10个)
- [17-基础设施层-参数与配置系统.md](./17-基础设施层-参数与配置系统.md) - args.py (945行)、configargparse、YAML配置
- [18-基础设施层-工具函数与辅助模块.md](./18-基础设施层-工具函数与辅助模块.md) - utils.py、deprecated.py、special.py
- [19-基础设施层-代码检查与lint.md](./19-基础设施层-代码检查与lint.md) - linter.py、run_cmd.py
- [20-基础设施层-网页抓取.md](./20-基础设施层-网页抓取.md) - scrape.py、pypandoc、Playwright
- [21-基础设施层-文件监听与watch模式.md](./21-基础设施层-文件监听与watch模式.md) - watch.py、watch_prompts.py
- [22-基础设施层-遥测与分析.md](./22-基础设施层-遥测与分析.md) - analytics.py、PostHog/Mixpanel
- [23-基础设施层-模型资源与查询配置.md](./23-基础设施层-模型资源与查询配置.md) - resources/、queries/ (.scm文件)
- [24-基础设施层-异常处理与报告.md](./24-基础设施层-异常处理与报告.md) - exceptions.py、report.py、versioncheck.py
- [25-基础设施层-编辑器与剪贴板.md](./25-基础设施层-编辑器与剪贴板.md) - editor.py、copypaste.py
- [26-辅助系统-帮助文档与引导.md](./26-辅助系统-帮助文档与引导.md) - help.py、onboarding.py

### 深度分析与总结 (4个)
- [27-深度分析-Aider为何高效.md](./27-深度分析-Aider为何高效.md) - 设计哲学、与Claude Code对比、核心竞争力
- [28-深度分析-精妙设计的工程逻辑.md](./28-深度分析-精妙设计的工程逻辑.md) - repo map、edit策略、缓存、压缩等
- [29-总结-设计模式与最佳实践.md](./29-总结-设计模式与最佳实践.md) - 策略模式、工厂模式、缓存策略等
- [30-总结-工程洞察与启示.md](./30-总结-工程洞察与启示.md) - 总体评价、可借鉴之处

---

## 分析覆盖度

| 大类 | 文档数 | 覆盖度 |
|------|--------|--------|
| 核心系统 | 10个 | 100% |
| 前端交互 | 4个 | 100% |
| 基础设施 | 10个 | 100% |
| 深度分析 | 2个 | 100% |
| 总结 | 2个 | 100% |
| 辅助文档 | 2个 | 100% |

**总体覆盖度**: 100% (30/30 文档)

---

**最后更新**: 2026年4月11日

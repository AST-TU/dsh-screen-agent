# 屏幕操控助手（Screen Agent）

给 DeepSeek Harness（DSH）用的 MCP 插件：让智能体实时看见屏幕、读取界面控件，并直接操作鼠标键盘，自己把任务跑完。

通过 Windows Graphics Capture 的持续帧流、UIA 控件树和 UIA 事件订阅三条通道工作。详细原理、工具列表与限制见 [bundle/docs/DETAIL.md](bundle/docs/DETAIL.md)。

## 环境要求

- Windows 10/11
- Python 3.12+（64 位）
- DeepSeek Harness（DSH），支持本地 bundle 安装

## 安装

1. 克隆仓库：

   ```powershell
   git clone <你的仓库地址>
   cd screen-agent
   ```

2. 安装依赖：

   ```powershell
   python -m pip install -r requirements.txt
   ```

3. 编辑 `bundle/cordis.patch.yml`，把下面的占位符换成你的真实路径：
   - `C:\path\to\python.exe` → 安装依赖用的 Python 解释器
   - `C:\path\to\screen-agent` → 本仓库根目录（`args` 和 `cwd` 两处都要改）

4. 在 DSH 里打开 **Plugins → Add plugin**，选择本仓库的 `bundle` 目录；或者让 DSH 调用 `plugin_manager` 的 `install_bundle`，目标填 `bundle` 目录的绝对路径。

5. 新建会话，让智能体试着调用 `mcp__screen__screen_look`（或中文界面里的屏幕工具）确认插件已加载。

## 使用方式

给智能体一个目标，它会循环：看 → 判断 → 操作 → 再看。

示例：

> 打开浏览器，搜索今天的天气，把结果读给我。

## 安全提醒

- 插件会**真的移动你的鼠标、发送键盘输入**。运行期间不要和它抢输入；要紧急停手就禁用插件或结束任务。
- 屏幕画面会被送入对话历史（调用 `screen_frame` 时）。涉及密码、验证码、私密内容时先停手。
- 只采集一块屏幕。窗口被最小化、管理员权限 / UWP 应用等情况有额外限制，详见 [bundle/docs/DETAIL.md](bundle/docs/DETAIL.md)。

## 目录结构

```
screen-agent/
├── bundle/              # DSH 插件包（package.json、补丁、语言文件、文档、图标）
│   └── cordis.patch.yml # MCP 启动配置，安装前需改路径
├── engine/              # Python 引擎（采集、UIA、输入投递、宏录制）
├── macros/              # 录制回放数据（不入库）
├── requirements.txt     # Python 依赖
└── .gitignore
```

## 许可证

未指定。

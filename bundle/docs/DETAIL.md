# 屏幕操控助手

让智能体"看着"你的屏幕并自己动手，而不是每一步都靠人描述。

## 它怎么"看"

三条通道叠在一起，各有各的用处：

**1. 持续帧流（像素）** —— Windows Graphics Capture 的实时画面，不是定时截图：

- 以 40 到 90 帧每秒持续接收画面，主显示器 2880x1800 下实测 43 fps。
- 每帧只和上一帧比对采样区域，判断"画面变没变、变了多少"，等待界面响应按真实变化触发。
- 只有需要看图像内容（图表、图片、画布、游戏画面）时才把一帧编码成 JPEG，平时不产生图片开销。

**2. 可访问性树（UIA）** —— 直接给出控件名称、类型、位置、可用状态、**AutomationId**，是可寻址的结构化信息，比像素可靠，也比看图便宜。

**3. UIA 事件订阅** —— 焦点变化和界面结构变化由系统主动推送，不是轮询：

- 能区分"跳出新元素"和"画面闪了一下"。像素差做不到这一点，视频播放、光标闪烁、时钟都会骗过它。
- `screen_wait` 因此可以只等语义事件，返回的也是"child_added / child_removed"这类具体变化。
- 事件回调里不碰 UIA（避免死锁），只记时间戳，细节交给下一次快照。

## 工具

| 工具 | 作用 |
|---|---|
| `screen_look` | 读当前前台窗口的控件树（含 AutomationId）和通道状态 |
| `screen_wait` | 等变化，`source` 可选 `any`/`uia`/`visual`，默认任一通道先到；也可按条件等：`until_name`、`until_id`、`until_type`、`until_value`、`until_value_contains`、`until_gone` |
| `screen_frame` | 取当前这一帧 JPEG，只在控件树说不清时用；给 `hwnd` 截窗口，给 `rect=[x,y,w,h]` 截一块（区域默认原尺寸、质量 88） |
| `screen_move` | 移动鼠标：`dx`/`dy` 相对位移（转视角），`x`/`y` 绝对定位 |
| `screen_click` | 点击元素，优先 AutomationId，其次编号，最后坐标；`button` 选左/右/中键，`hold_ms` 按住不放；结果含 `verified.changed`，后台点击没见变化会自动用真实鼠标重试（`retried_with`），"发送/提交/删除/支付"这类目标不自动重试只给 `hint` |
| `screen_act` | UIA 模式操作：`invoke`/`read`/`set_value`/`toggle`/`expand`/`collapse`/`select`，不抢焦点 |
| `screen_type` | 向焦点或指定元素输入文本，会先清空原有内容 |
| `screen_keys` | 发送按键组合，如 `{Ctrl}s`、`{Enter}`；给 `hold_ms` 则按住一段时间 |
| `screen_scroll` | 在指定位置滚动，`axis=horizontal` 走水平滚动 |
| `screen_drag` | 从 `(x0,y0)` 拖到 `(x1,y1)`；默认投递消息（不动指针），程序不认时提示用 `mode=foreground` 真实拖 |
| `screen_macro` | 录制与回放：`action=start/stop/status/list/delete/replay`，录制的是通过本插件发出的操作 |
| `screen_focus` | 把标题匹配的窗口切到前台 |
| `screen_stats` | 采集与事件通道的状态、帧率、事件计数、错误 |

### 定位优先级

`automationId` > `idx` > 坐标。AutomationId 跨快照稳定，idx 每次 `screen_look` 重新编号。按 AutomationId 匹配到多个元素时直接报错拒绝，不猜——真实桌面上点错控件的代价比拒绝大。

## 怎么用

给它一个目标，让它自己循环：看 → 判断 → 操作 → 再看。

例如："打开浏览器，搜索今天的天气，把结果读给我"。它会 `screen_look` 找地址栏，输入，`screen_wait` 等页面变化，再 `screen_look` 找结果区域。

要它跑长任务，用一个持续目标把它按住，它会一轮一轮往下推，直到达成或卡住。

## 限制

- **只支持 Windows**。
- **只采集主显示器**（`SCREEN_AGENT_MONITOR` 环境变量可改索引）。副屏内容不会出现在帧流里。
- **窗口必须在屏幕上**。被最小化的窗口没有画面，虽然控件树通常仍可读。
- **管理员权限的窗口操作不了**。系统会拦掉普通权限程序发给提权窗口的输入；结果里会提示以管理员身份重启 DSH，不会假装成功。
- **后台投递不是所有程序都认**。自绘界面、Tk 9、部分游戏会忽略投递的消息；`screen_click` 会自动改用真实鼠标重试，但那样就会移动真实指针、并需要窗口在前台。
- **UWP 应用和游戏要真实输入**。这类窗口不走后台投递，`screen_move` / `screen_keys(hold_ms)` / `mode=foreground` 都是真实键鼠。
- **录制回放只录插件自己发出的操作**。手动键鼠不会进录制；回放按录制时的定位方式执行，画面变了就可能找不到元素。
- **Chromium 系应用只暴露骨架**。Electron、Chrome 通常能看到 Document / RootWebArea 这类顶层节点，页面内部控件拿不到。这类窗口要靠 `screen_frame` 看图定位，或者用键盘操作。
- **事件订阅不是所有程序都发**。自绘界面、部分 Electron 应用不产生结构化事件，那时只有像素通道有反应。
- **像素坐标会漂**。多显示器 DPI 缩放、主题切换、窗口尺寸变化后旧坐标失效，操作前应重新 `screen_look`。
- **它真的会动你的鼠标键盘**。运行期间不要和人抢输入；需要紧急停手就停掉这个插件或结束任务。
- **没有差分隐私处理**。帧流在本地内存里，但任务调用 `screen_frame` 时那一帧会进入对话历史。涉及密码、验证码、私密信息时自己先收手。

## 文件位置

- 引擎：`engine/`
- 事件订阅：`engine/uia_events.py`
- 插件包：`bundle/`
- 录制文件：`macros/`
- 依赖清单：`requirements.txt`

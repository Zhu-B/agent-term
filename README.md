# agent-term

类 Claude Code 的终端 agent 平台 —— **纯 Python 标准库, 零第三方依赖**, 一个目录读完全部源码.

三个定位:

- **学习复刻** —— 每个模块对应 Claude Code 的一个真实子系统(agent loop / 工具系统 / MCP client / 权限门 / 会话持久化 / 系统提示词组装)
- **日常主力** —— 交互 REPL, 真 tool call, 会话可续
- **研究仪器** —— agent loop 全程插桩: 每次 LLM 请求的完整 payload / 响应 / usage / 工具轨迹都落结构化 JSONL, 实验采集器只是"再挂一个 sink"

## 快速开始

```bash
# 0. clone(wechat-eye 是内置 submodule, 一条命令全下来; 忘了 --recurse 就补一句
#    git submodule update --init)
git clone --recurse-submodules https://github.com/Zhu-B/agent-term && cd agent-term

# 1. 配 provider(复制示例为本地配置; 或用 AT_PROVIDERS env 指向你已有的配置文件)
copy providers.example.json providers.json     # Linux/WSL: cp

# 2. 给任一家设置 key(只读环境变量, 绝不落盘)
setx ZHIPU_API_KEY <你的key>                    # Windows; Linux: export 后同终端运行

# 3. 跑
python at.py                # 交互 REPL(主用法)
python at.py "任务指令"      # 一次性执行
python at.py --probe glm    # 连通探针
python at.py --list         # 看各 provider 死活
```

可用 provider(见 `providers.example.json`): DeepSeek / Qwen(百炼兼容) / GLM(智谱) / SiliconFlow / OpenRouter, 全走 OpenAI 兼容协议. 选家顺序: `--provider` 参数 > `AT_PROVIDER` env > 配置文件顺序里第一个有 key 的.

## 换模型 / 换 key

```bash
# 临时换(只影响这一次运行): --model 换档位, --provider 换家
python at.py --model glm-4.6 "任务"
python at.py --provider deepseek --model deepseek-chat

# 换默认档位: 编辑你本地的 providers.json, 改对应家的 "model" 字段
#   (本地没有就 copy providers.example.json providers.json 后改, 本地文件被 gitignore)

# 换 key: setx ZHIPU_API_KEY <新key>   (新开终端生效; 每家的环境变量名见 example 配置的 key_env 字段)
#   key 只存环境变量 —— 代码 / trace / 会话文件 / 仓库 全都不落盘
```

## 架构

```
at.py(装配/入口)
  └─ agent.py(AgentLoop) ──→ provider.py(urllib 调 OpenAI 兼容端点)
        │      ↑              tools.py(内置工具) ──→ mcpclient.py(MCP, M4)
        │      ↑                ↑ perms.py(权限门, M2)
        │      └── messages ── session.py(transcript)
        ↓ emit(event)
     instr.py(事件总线) ──→ tui.py(渲染 sink)、run/trace/*.jsonl(插桩 sink)、usage.py(记账)
```

**事件总线是脊柱**: agent loop 不直接 print, 每个关键点 emit 结构化事件, TUI / trace 落盘 / token 记账都是可拆装的 sink —— 这是对齐 Claude Code "core 与 UI 解耦"的关键一步.

| 文件 | 职责 |
|---|---|
| `agent.py` | 主循环: LLM → tool_calls → 执行回填 → 再循环; 25 轮熔断, Ctrl+C 中断后补齐 tool_call_id 配对 |
| `provider.py` | urllib 非流式调用; `_normalize` 抹平各家 function calling 差异(arguments 宽容解析 / reasoning_content 剥离 / 无 id 自造) |
| `tools.py` | 工具注册表 + bash(走 Git Bash, GBK 解码回退) / read; 工具错误一律回喂模型自纠 |
| `tui.py` | 纯 ANSI 输入行编辑器(中文/emoji 安全, 历史上下翻) + 彩色渲染; InputBackend 隔离缝可无痛换 prompt_toolkit |
| `session.py` | append-only JSONL transcript, 断电半行跳过, `/resume` 续会话 |
| `instr.py` | 事件总线 + trace 落盘; `_` 前缀私有字段不落盘; raw 响应按 sha1 去重另存 |
| `usage.py` | token 记账: trace 即账本, 缓存命中单列 |

## 测试

```bash
python _verify.py                  # 全场景回归, 零联网零花费
python _verify.py --update-golden  # 刻意改了行为之后重铸 golden
python panel_layout_test.py        # 面板布局回归(缩窗输入行 + 页面切换 + 模型页滚动, 需显示环境)
python panel_smoke.py              # 面板行为冒烟(渲染/权限询问流/全放行执行/key 库)
```

`req/*.jsonl` 是剧本(FakeProvider 照着吐预设模型响应), 驱动**真** agent loop + **真**工具
(临时沙箱) + **真**权限门跑完整轮; 断言终态(文件落没落盘/权限序列/配对), 事件轨迹归一化后与
`req/golden/*.golden.jsonl` 逐字节 diff —— 全绿 = 平台没有退化. 加新场景 = 往 req/ 丢一个新
jsonl, 首跑自动铸 golden.

`AT_CACHE=1` 开回放缓存: 同 payload 命中历史响应不发网络(崩溃重放/实验省钱基线用), 默认关.

## 挂 MCP server(外挂工具)

**零配置**: wechat-eye(微信截图+OCR)已作为 submodule 内置, 且没有本地 `mcp.json` 时
自动按 `mcp.example.json` 默认挂载 —— `--recurse-submodules` clone 完直接 `python at.py`,
启动时 `[mcp] wechat_eye 已挂载 …` 即已关联上. 要定制(改参数/挂别的 server)才需要
复制 `mcp.example.json` 为 `mcp.json`(本地清单被 gitignore, 各机自备); 以后 `git pull`
要顺带更新 submodule 的话 `git config --global submodule.recurse true` 设一次.

例行清单指向的 `__BASE__` 路径不存在时, 启动会直接提示差哪一步(如 submodule 没初始化),
不空转等待. wechat-eye 的环境要求: Windows 自带 PowerShell(零安装); OCR 走系统内置引擎,
**需中文语言包**(英文裸装系统先装中文语言包, 否则建不出 OCR 引擎); 微信 4.x
(默认 process 参数已对准主窗, 不要让模型改传 WeChat —— 会误匹配到内置浏览器).

启动时自动 spawn + 握手 + 拉工具清单, 工具以 `mcp__<名>__<工具>` 并进注册表,
权限门照常把关(`risk: read` 免确认 / `write` 弹框), 退出自动树杀无孤儿进程.
清单字段: `cmd`/`cwd` 支持 `__BASE__` 占位符 = agent-term 目录; `platform` 声明
windows/macos/linux, 本机不符则该 server 启动时整组跳过(wechat-eye 依赖 Win32/WinRT,
Mac 上挂了也只能报错, 不如不挂); `defaults` 是模型可覆盖的
(wechat-eye 示例里的 hint 就是完整任务确认流: crop=chat 只读右侧聊天区 → 提炼候选 →
问"是这条吗" → 确认后动手).

## 设计红线

1. **key 只读环境变量**, 代码与 trace 里永远只有 env 名 —— 没设置就降级提示, 不崩
2. **trace 是 append-only JSONL**, 每行独立完整 JSON 且即时 flush —— 断电没有半行损坏
3. **sink 异常不上抛** —— 插桩/渲染坏掉不能伤 agent 主流程
4. **每个 tool_call_id 必配对 tool 消息**(OpenAI 协议硬约束), 中断/失败路径也补齐
5. **工具错误回喂模型自纠**, 绝不向上抛异常炸掉整轮

## 路线图

| 里程碑 | 内容 | 状态 |
|---|---|---|
| M0 | agent 骨干: 事件总线 + provider 层 + 主循环 + bash/read | ✅ |
| M1 | 交互 REPL + 会话持久化 + token 记账 + Ctrl+C 三态 | ✅ |
| M2 | 权限门 + write/edit/grep/glob | ✅ |
| M3 | `_verify.py` 回放测试(FakeProvider + golden trace diff) + AT_CACHE 回放缓存 | ✅ |
| M4 | MCP client(可挂任意 stdio MCP server) | ✅ |
| M5 | 系统提示词组装 / AGENT.md 记忆注入 / 上下文压缩 | ✅ |
| M6 | 实验旋钮注入缝 ✅ · SSE 流式(待前端再做) · Anthropic 适配器(待做) | |
| M7 | 实验批跑器 + auto-compact + todo 续传 + AgentApp 无头驱动接口(前端就绪) | ✅ |
| M8 | tkinter 会话面板(前端雏形, 会话流+发送+中断+权限开关+手动压缩) | ✅ |
| M8.4 | `/models` 真实清单 + 同模型多 API(备注/专用 key) + 设为默认 + 全热生效 | ✅ |
| M8.5 | 聊天=独立窗口(＋开 / 标题栏×关) · 「可调用 agent」条改「名字 + ＋」 | ✅ |

## M8: tkinter 前端(容器页 + 会话/模型模块)

```bash
python frontend.py                       # 有可用家→直接进会话; 无 key→先到模型页
python frontend.py --provider glm --model glm-5.2
python frontend.py --resume              # 续最近会话
python frontend.py --page models         # 直开模型页(管理模型/key)
```

- **容器页(AppShell)**: 左侧模块导航(会话/模型) + 右侧内容区; 新用户没配任何
  key 时默认落在"模型"页; 会话模块懒装配(没 key 不建会话不落空档)
- **模型模块(ModelPanel)**: 三节 —— 我的模型(官方默认档+自增档+中转站,
  自增/中转可删) / 新增模型(官方家 pills + **中转站**: base_url+名称+key) /
  API Key(每家导入·删除·测试). 中转站条目存 models.json(provider="custom",
  OpenAI 兼容协议), 经 `custom_providers()` 物化并入 load_providers,
  CLI/runlab 同步可选. key 红线修订: 本地库 `~/.agent-term/keys.json`(仓库外,
  不进 trace), 环境变量优先; 已在跑的会话不换家, 重启生效
- **多聊天窗口(M8.5)**: 会话页「可调用 agent」条 = 每项「模型名 + ＋按钮」, 点 ＋
  = **新开一个独立聊天窗口**(Toplevel, 该模型独占会话/trace/权限门); 关窗 = 结束
  该对话(可再开); 同模型已有窗口则提起; **「已打开的窗口」列表**追踪全部窗口
  (点一项 = 置顶该窗口); 启动不自动弹窗(点 ＋ 自开, `--resume` 例外).
  (M8.2 并行 pills → M8.4 内嵌 tab → M8.5 独立窗口, 两轮实机反馈收敛: 2026-10-09)
- **会话模块(SessionPanel)**: 白蓝黑浅色, 头栏融入整体, 用户=蓝底白字气泡
  靠右 / 助手=浅灰卡片靠左; "本会话全放行"=点击变色胶囊; 写/执行弹三键确认框;
  Enter=发送, Shift/Ctrl+Enter=换行(IME 下 Ctrl 位比 Shift 位稳, 微信默认模式)
- 线程铁律: worker 只入队(白名单投影), UI 线程出队渲染; 权限弹框与测试结果
  全走 queue(worker 绝不直接碰 tkinter)
- 纯标准库 tkinter 跨平台(Win/Mac); 全原生 tk 控件(vista 主题忽略 ttk 配色)
- 加功能挂点: 新模块 = AppShell.MODULES 加一行 + 一个 Panel 类;
  桌面双击打包=后续独立一步
- 行为冒烟: `python panel_smoke.py`(渲染+询问流+全放行执行+key 库+模型发现闭环)

## M8.4/M8.5: 模型发现 + 多聊天窗口 + 全热生效

- **真实模型清单**: 模型页每个有 key 的家自动 `GET /models` 拉「真实可调型号」
  (deepseek 实测 = deepseek-flash / deepseek-v4-pro; glm = 11 款), 失败可重试;
  点 chip 加入/移出「我的模型」→ 立即出现在会话页「可调用 agent」, 即点即用
- **同模型多 API**: "新增模型"可填**备注**(如"公司号")与**专用 key**; 条目显示
  `型号（备注）`, 同步到会话页/tab; 开聊走该条专用 key(留空则用家的 key)
- **设为默认**: 模型卡片「设为默认」= 家成为优先选家 + 该型号为该家默认档;
  存 `~/.agent-term/settings.json`(**不动共享的 providers.json** —— 课题实验
  也在消费它), 当场热生效
- **免重启**: 模型页任何变更(导入 key / 加入模型 / 设默认)立即刷新导航与
  「可调用 agent」条; 已开的聊天页各自独立, 不受后续变更影响

## M7: 批跑器 + 水位管理 + 无头驱动(前端就绪)

- **`runlab.py` 实验批跑器**: 任务 × 模型 × 旋钮 × 重复数矩阵扫描, 每格独立
  沙箱/会话/trace, `summary.jsonl` 一行一格(自变量+因变量+旋钮 record),
  单格崩不烧批, Ctrl+C 保存已完成. 任务文件见 `run/lab.example.jsonl`:
  `python runlab.py run/lab.example.jsonl [--limit 4]`
- **auto-compact 水位管理**: 每轮开工前检查最近请求 prompt_tokens, 超过
  `AT_AUTOCOMPACT_TOK`(默认 80000, 0=关)自动压缩; `/usage` 显示当前水位.
  压缩核心在 `AgentLoop.compact()`(手动/自动/`/compact` 一条路, 原地替换).
- **todo 断电续传**: 任务清单全量落 transcript(kind=todo), `/resume` 与
  compact 后自动恢复; `/todos` 随时查看.
- **`driver.py AgentApp` 无头驱动接口 —— 写前端的入口**:
  ```python
  from driver import AgentApp
  app = AgentApp(provider, cwd=..., perms=...)
  app.subscribe(gui_sink)          # 事件总线挂前端渲染器/采集器
  summary = app.send("任务...")    # 同步一轮, 过程事件全走总线
  # 另有: compact() / knob_set/clear / resume(sid) / clear() /
  #       sessions() 会话栏数据 / todos() / interrupt() / shutdown()
  ```
  终端 REPL(at.py)现在只是 AgentApp 的第一个壳; 未来 GUI/服务化 = 第二个壳
  (在 AgentApp 外包 HTTP/WS, 不动内核). `/sessions` 列历史会话,
  `/resume <sid前缀>` 选择性续.

## M6a: 实验旋钮层(knobs.py, 研究仪器首秀)

旋钮是**实验自变量**, 设计三原则: 映射表数据驱动(家差异一行改) /
不猜不拦(未映射组合不注入, record 记 unmapped; 上游报错原样带回) /
发了什么记什么(payload 带旋钮落 trace, 事件另带 knobs record 免重解)。

```bash
# 便捷 flag + 任意注入(可重复) + env
python at.py --effort low --temperature 0.3
python at.py --knob 'seed=42' --knob 'thinking={"type":"disabled"}'
AT_KNOBS="effort=low,temperature=0.3" python at.py

# REPL 会话内 A/B(改的是同一 dict, 下一轮立即生效)
/knobs              # 查看当前旋钮与落点
/knob effort=low    # 设置
/knob effort=       # 清除
```

- `temperature`/`top_p`/`max_tokens` = 直通顶层; `effort` 按家映射
  (deepseek→`reasoning_effort`, 其他家诚实记 unmapped); 其余名字 generic 直通。
- 真机实测(glm-5.2, OpenAI 兼容通道): `--knob 'thinking={"type":"disabled"}'`
  被上游接受且**真生效** —— 同题 out 7→1 tokens、延迟 5.6s→1.0s;
  该通道与课题在其它通道测到的"5 系 thinking 不可关(400)"行为不同, 差异已进 trace。

## M5: AGENT.md 项目约定 + 任务清单 + /compact

- **AGENT.md 三级注入**(对齐 CLAUDE.md 语义): 用户级 `~/.agent-term/AGENT.md` →
  从盘根到 cwd 沿途的项目级(越近越靠后=优先级越高), 并入系统提示词;
  单文件 16k / 合计 32k 截断留标记. 会话开始时 banner 显示 `AGENT.md ×N`.
- **todo 工具**(全量写式, 对齐 TodoWrite): `items:[{content,status}]`,
  状态 pending/in_progress/done; TUI 彩色渲染任务清单事件.
- **/compact 上下文压缩**: 无工具摘要调用把旧消息换成 `[新系统提示词, 前情摘要]`,
  旧 transcript 原样轮转保留为 `<sid>.jsonl.pre-compact`(append-only 不改写);
  摘要调用走同一 trace 记账. 真机实测: 19 条/4318 字 → 2 条/2224 字,
  下一轮 prompt tokens 2784 → 1723, 且摘要保记忆(能答出压缩前的文件清单).

## 环境备注

- Windows 11 + Python 3.13 首要测试环境; 代码保持 POSIX 可移植(tui 有 termios 后备)
- bash 工具选 bash 的顺序: PATH 里的**真 bash**(Git Bash 优先) → cmd.exe; **跳过 WSL 启动器**
  (两条判据: WindowsApps/System32/WSL 目录名, 或同目录有 wsl.exe —— Store 版 WSL 的
  bash.exe 漏网实测会让 bash 工具整个跑进 /mnt 世界, 与 Windows 路径互不可达)
- 子进程一律 `stdin=DEVNULL`(防吃掉父进程输入通道); 控制台输出 utf-8 严格解码失败回退 gb18030, 行尾统一 LF
- 本仓库与 wechat-eye 均为私有库; 国内直连 github.com 间歇性 connection reset,
  clone/push 失败重试几次即可(实测 2-3 次内必过), 顽固时 `git config http.version HTTP/1.1`

Python ≥ 3.8(用了 walrus 之外的现代特性按 3.8 收敛; 3.13 实测).

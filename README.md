# 产品猎手 Agent · Product Hunter Agent

一个自建的通用 Agent Harness,以及构建在其上的无人值守 AI 产品情报智能体。
同一套 Harness 接上 bash 工具去考 SWE-bench Lite,得分62% 。

> **这个项目衡量的是 harness 工程能力,不是模型能力。** 底层大模型由 API 提供;
> 项目的价值在于把模型包装成能可靠完成长任务的智能体——上下文管理、工具编排、
> 失败恢复、效果评测。

本文档按 **通用 Harness → 产品猎手应用 → SWE-bench 基准验证** 三层递进。每个机制按"是什么 / 怎么实现 / 为什么这么设计"展开。

---

## 项目全景

| 层 | 内容 | 入口 |
|---|---|---|
| **通用 Harness** (`BaseAgent`) | ReAct 主循环 · 渐进披露 skill 体系 · 三层上下文压缩 · 协议统一 · 状态持久化 · memory · 错误处理 · 权限防御| `hunt.py "任意指令"` |
| **产品猎手应用** (`skills/product_hunter`) | 多源抓取 · LLM 四维分类 · 两层去重 · Telegram 推送 + 反馈闭环 | `daily_run.py` |
| **基准验证** (`swebench_runner`) | `BaseAgent` 挂一个 bash 工具,跑 SWE-bench Lite | `run_predict.py` |

> 同一个 `BaseAgent`:手动跑 `hunt.py` 是通用 agent,定时跑 `daily_run.py` 是产品猎手,接上 bash 工具是 SWE-bench 选手。

**Harness 与应用解耦是第一设计原则。**

---

## 快速开始

```bash
pip install -r requirements.txt
cp .env.example .env          # 填入 LLM_API_KEY / LLM_BASE_URL,可选 TELEGRAM_*
python hunt.py "帮我找几个最近有意思的 AI Agent 项目"   # 当通用 agent 用
python daily_run.py                                      # 当产品猎手用(无人值守一轮)
```

---

## 第一层:通用 Agent Harness

agent harness 一般包含 **11 个维度**(ReAct 编排、tools、memory、context
management、提示词构建、输出解析、状态管理、错误处理、护栏安全、循环验证、subagent)。
本项目逐维度实现。

## 先建立全局：一轮 ReAct 循环里数据怎么流动

## 主流程

```
① 组装请求
   self.tools 取 {name, description, schema}
   (handler 不发给模型) + system + messages

            ↓

② 发给模型 — 双协议归一(llm_client) ——→ ③ 模型回复

            ↓
     ┌──────┴──────┐
     ↓             ↓
是「给用户的话」   是「工具调用」
(text)            (tool_use)
→ 这一轮结束,返回      ↓
              ④ 执行工具(_execute_tool)
                 权限检查 → handler → 错误回填
                        ↓
              ⑤ tool_result 回填 messages
                        ↓
              ⑥ 回填前做上下文管理：
                 三层压缩 + SkillReattachHook 补回手册
                        ↓
                 回到 ①(下一轮)
```

## 贯穿始终（不在单轮里，而在整个生命周期）

- **checkpoint**：每轮把 messages 快照存盘 → 崩了能断点续跑。
- **memory**：跨越不同次任务的长期账本（今天推过什么、用户反馈了什么）。

---

| # | 维度 | 本项目怎么做 | 覆盖 |
|---|---|---|---|
| 1 | Agent Loop | ReAct 循环编排 | ✅ |
| 2 | 输出解析 | 统一 Anthropic/Openai返回格式 + 输出解析 | ✅ |
| 3 | 提示词构建 | system prompt + messages + tools + model/max_tokens | ✅ |
| 4 | tools | ToolRegistry 注册 → export 到 self.tools → 每轮发给模型时剥掉 handler;6 个常驻工具 | ✅ |
| 5 | skills | 渐进披露，按需加载；SkillReattachHook 手册补回 | ✅ |
| 6 | context management | 三层压缩 | ✅ |
| 7 | 状态持久化 | SQLite checkpoint 每轮自动存磁盘 + resume 断点续跑 | ✅ |
| 8 | memory | SQLite 跨任务长期记忆 | ✅ |
| 9 | 错误处理 | 三层：自动重试4次→ 重试无效则跳过降级继续流程 → 工具执行报错回填给模型让其自行调试 | ✅ |
| 10 | 权限防御 | 三层：白名单信任→ 参数校验→ 高危确认（danger_level 分级，拒绝不抛异常而是作为 tool_result 返给模型） | ✅ |
| 11 | 循环验证 | 产品猎手的SKILL.md 教 agent 新货不够就换词再抓；但缺少运行时输出质量自检（推送前 summary/分数校验） | ◐ |
| 12 | subagent 编排 | 无需做，主体任务是线性流水线 | ✗ |

---

### 1 · ReAct 循环

**是什么**:agent 的心脏。while 循环:组装请求 → 调模型 → 模型回文本或工具调用 → 执行工具 →
结果回填历史 → 再调模型,直到模型回「给用户的话」或达 `max_iterations`(默认 40)。

### 2 · 输出解析

**模型每轮回复只有两种**:「给用户的话」(text,`stop_reason="end_turn"`,本轮结束)或「工具调用」(tool_use,`stop_reason="tool_use"`,执行后进下一轮)。

**问题**:项目可能接不同厂家的大模型(Anthropic 的 Claude、OpenAI 的 GPT),而这两家返回结果的格式不一样。如果代码直接读原始返回,就得为每家写一套读取逻辑,到处是 if-else,难维护。

1、**协议统一**：把不同厂家模型的返回翻译成统一格式；在 llm_client.py 里做一层翻译:不管底层是 Claude 还是 GPT,都先把它们的返回翻译成同一种统一格式 UnifiedResponse。上层的 agent 代码只认这一种格式,不用关心底下是哪家模型。
    例子:模型回复会带一个"我说完了 / 我要调工具"的信号,Claude 叫 stop_reason、GPT 叫 finish_reason,名字和取值都不同。翻译层把 GPT 的 finish_reason="tool_calls" 统一成 stop_reason="tool_use",上层只认一个词。

2、**防御性解析**: 模型有时不按要求输出。比如要求只返回纯 JSON,它却在外面裹一层 markdown 代码框(```json ```),或返回越界的值(规定 0–10 却给 15)。解析层自动剥掉 markdown 框、把越界值钳回合法范围,保证流进后续业务的永远是干净、合法的数据,不会因模型偶尔抽风就崩。

### 3 · 提示词构建

每轮调 LLM 都重新组装这四样:

1、**system prompt**:系统提示词,包含身份说明和skills菜单

2、**messages**:整个累积的对话历史(self.messages——从第一轮到现在所有的用户输入、模型回复、工具结果)

3、**tools**:工具列表(每轮 _build_tool_schemas 重新构造)

4、**model / max_tokens**:模型参数

### 4 · tools

1. **注册进 `ToolRegistry`**（`tools/__init__.py`）。每个工具定义 `{name, description, input_schema, handler, tags}` 全套，`register` 进注册中心。注册中心是"工具的唯一入口"，好处是统一接口少漏字段、能按 tag 分组、能导出子集。

2. **导出到 `self.tools`**（`registry.export_for_agent()`）。BaseAgent 构造时，把注册中心导出成 `self.tools` —— 一个 `{name: {description, input_schema, handler}}` 的字典。

3. **每轮发给模型时剥掉 handler**（`agent.py` `_build_tool_schemas`）。组装请求时，从 `self.tools` 里**只取 name/description/input_schema 三个字段**拼成发给模型的工具列表，`handler` 不在其中。模型据此知道"有哪些工具、怎么调"，但碰不到实现。

>**一句话**：`ToolRegistry`（全量注册）→ `self.tools`（含 handler，本地持有）→ 每轮发给模型的列表（只有 name/desc/schema，**handler 留在本地**）。模型调用时只给 name + 参数，harness 拿 name 在 `self.tools` 里查到 handler 执行（`_execute_tool`）。


### 5 · skills

**一句话**：skill = 一份手册（`SKILL.md`）+ 一组脚本（`scripts/`），agent 按需加载手册、用 bash 跑脚本干活，手册被压缩驱逐后会自动补回。

**三个核心点**

#### 1. 渐进披露（按需加载）

- 开局 system prompt 里只放 skill 菜单（skill名字 + description）。
- 模型判断需要某 skill → 调 `load_skill` → 该 skill 的 `SKILL.md` 手册全文作为 `tool_result` 注入 messages。
- **好处**：几万字的完整手册不常驻浪费 token，只在真用到时才付出那几千 token。

#### 2. 用 bash 跑脚本

- 能力是 `scripts/` 下的 CLI 脚本（如`product_hunter` skill的四大能力：`fetch` / `classify` / `push` / `read_detail` / `feedback`）。
- agent 读手册后，用常驻的 bash 工具去跑脚本：
  ```bash
  python skills/product_hunter/scripts/fetch.py
  ```

#### 3. 补回机制（SkillReattachHook）

- **问题**：手册是 messages 里的一条 `tool_result`，会被上下文压缩驱逐（Layer1 换占位符、Layer2 删掉）。手册没了，agent 就忘了怎么用脚本。
- **解法**：hook 每轮跑——
  - **capture**：没压缩时把手册原文缓存下来（找 `<<SKILL_MANUAL>>` 标记的那条），并不断更新存档
  - **restore**：压缩后，被换成占位符的就地还原、被删的补到最后一条消息后。
  - 按 token 预算从近到远补，保证 agent 始终"看得到"还在用的手册。

**总结**
```
菜单常驻 → 按需 load 手册 → 用 bash 跑脚本 → 手册被压缩了自动补回
```
- **渐进披露**：省 token
- **bash + 脚本**：保持工具面极简
- **补回机制**：保证长任务里手册不丢

### 6 · context management三层压缩

**三层压缩**:
1. **Layer 1(每轮)**:(默认 **3**)轮以前的 tool_result换成占位符，旧结果通常已被推理消化；

2. **Layer 2(超 token 阈值)**:每次调 LLM 之前"算一次当前 messages 总 token，超过70%的阈值触发压缩，先把整个对话保存到磁盘，LLM 做摘要，替换全部 messages；

3. **Layer 3(模型自决)**:若模型主动调用 compact 工具，则由模型自己决定何时触发，压缩机制与第二层相同。

### 7 · 状态持久化管理(checkpoint)

1、**缓存磁盘**：ReAct 循环每跑完一轮,就把当前对话历史 self.messages 序列化成 JSON,连同 metrics、status、轮数,写入 SQLite 的 sessions 表(每次任务一行,以 8 位 hex 的 session_id 为主键)。采用 WAL 模式,保证每轮写入原子、进程崩溃时已提交轮次不丢。

2、**进程回复**：恢复时,新进程用同一个 .db 文件,调 agent.resume(session_id):load_session 把该 session 的 messages_json 读回塞进 self.messages,agent 从恢复的历史的下一轮继续跑 ReAct 循环,无需从头重来。
作用域是同一次任务跨进程续跑(按 session_id 隔离),不是跨任务共享记忆——后者由 memory 负责。

>恢复的是已完成轮次的对话历史,不是 LLM 推理中间态(无法序列化),即"读历史接着想",非"精确回到崩溃瞬间"。**

**与跨会话长期记忆（memory）相比**:

| | checkpoint | memory |
|---|---|---|
| 存什么 | **一次任务运行内部**的对话历史 | **跨越不同次任务**的长期信息 |
| 目的 | 断点续跑(第 15 轮崩了能接着跑) | 长期不忘(今天推过啥、用户反馈啥) |
| 触发 | **每轮自动存**(harness 调) | 模型主动调 memory 工具,或脚本直接读写 |
| 类比 | 游戏"自动存档" | "长期账本" |

>checkpoint 不是工具,是机制。它由 BaseAgent 主循环每轮自动调 `CheckpointStore`
>写 SQLite(`json.dumps(self.messages)`,WAL 模式崩溃不丢),**模型完全不知道它存在**——
>这正是"工具(模型可见可调)"和"机制(harness 自动跑、对模型透明)"的分界。

### 8 · 跨会话长期记忆（memory）

**是什么**:memory 是磁盘上的一个 SQLite 数据库,存"跨越不同次任务"的长期信息——今天推过什么、用户反馈了什么,明天下次运行还记得。

**memory 是"跨会话去重 + 长期偏好记录 + 反馈闭环"三块**

**怎么实现**(SQLite 五张表):
1、**`pushed`**：推过哪些产品 → 去重靠它(今天推过的,下次别再推)。
2、**`notes`**：(agent 长期判断,如"某类产品用户不感冒")。
3、**`feedback`/`fb_map`/`kv`(反馈闭环)**：Telegram 反馈闭环，用户在 Telegram 点了👍或👎,利用按钮 hash → 产品的映射表拉回，存进feedback表，kv存 Telegram 游标,getUpdates 拉反馈时要告诉 Telegram"我上次拉到哪了,从这之后给我"。


### 9 · 错误处理

> agent 跑长任务,中途出错是常事(网络抖动、模型限流、命令敲错)。错误处理就是让这些错不会让整个任务崩掉,分三层:

- 1、**网络/限流类的"临时错误" → 自动重试**: 网络超时、429 限流、5xx 服务器抽风,这类"等一下再试就好"的错误,自动重试最多 4 次,但 401/400/404(密钥错、格式错、模型名错)重试也没用,立刻抛出。

- 2、**重试也救不回来 → 跳过,继续流程**: 跳过,继续跑剩下的。这类的收场是:错误被接住、就地降级、任务继续——如果漏掉一个环节不重要,没必要为它崩掉整批。

- 3、**工具执行出错 → 把错误"喂回"给模型,让它自己改**: 不把这个错误当成崩溃,而是把错误信息(exit_code、stderr)当成"工具的返回结果",原样塞回去给模型看。模型看到报错就自己换命令重试,像人调试一样"看报错→改命令→再试"(权限拒绝同理:把"不允许"返给模型让它换工具,而非崩掉)。

> 一句话原则:该响的错误立刻响(密钥错就别瞎重试),能自愈的给机会自愈(网络抖动就重试、工具报错就让模型自己改)。

### 10 · 权限防御

每次工具执行**前**都过一道权限检查，按成本从低到高三层，任一层不通过即拒绝（拒绝不抛异常，而是把原因作为 `tool_result` 返给模型——见上方错误处理）：

- **Layer 1 白名单（零信任）**：`default_deny=True` ——工具没注册策略就**默认拒绝**。没有明确授权的工具一律不放行，这是"零信任"基线。

- **Layer 2 参数校验**：每个工具可挂 `param_validator`，执行前校验参数合法性（bash 的 command 不能空、`load_skill` 的 name 必须是已知 skill、`web_search` 的 query 非空）。**校验器自身崩了也判拒绝（fail-safe）**——校验逻辑出问题时宁可拒绝也不放行。

- **Layer 3 高危确认**：工具按 `danger_level` 分级（bash=high，读类=low）。high 危工具若注册了 `confirm_callback` 就需人工确认才放行；CLI 无人值守场景没注册回调 → 自动放行**但留审计日志**（`permission_denials` 计数 + 每次决策记 log）。

**设计取舍**:三层按"先查授权、再查参数、最后才人工"的成本顺序排列——便宜的检查先做，能在前面挡掉的就不进入后面。CLI 下高危自动放行是对无人值守场景的务实妥协，但全程留审计，真要收紧（比如接入人工审批）只需注册一个 `confirm_callback`，不改其余代码。

### 11 · 循环验证（部分覆盖）

**运行时仅初级版**:fetch 返回 new_count,SKILL.md 教 agent"新货不够就换词再抓、凑够再推"。

**仍缺**:运行时对输出质量的自检(推送前确认 summary 非空、分数可信),待完善。

### 12 · subagent 编排

产品猎手是线性流水线(抓→分→推),`parallel_map` 是**多线程并发跑同一函数**(8 线程同时给30 个产品打分),**不是子 agent**——子 agent 有独立对话/记忆/工具循环。这个场景不需要"雇助手",硬加 subagent 是过度工程。

---

## 第二层:产品猎手应用

### 完整工作流

每次 `daily_run.py` 运行 = **先收上轮反馈,再跑三步主流程**,数据靠 `.store/products.json` 和 memory 在步骤间传递:

```
daily_run 开局
  └─ ① feedback.py:把上一轮用户点的 赞/踩 从 Telegram 拉回写进 memory(反馈跨运行,见下)
  ↓
主流程(三步串行,后一步吃前一步输出):
  ② fetch.py    并行抓 4 个源 → 每条查 memory.pushed 标 pushed=true/false(第一层去重:只标不删)
                → 完整产品落盘 .store/products.json,agent 只拿轻量 id
  ↓
  ③ classify.py 提前拉取好了telegram反馈存memory,这一步先读 memory 反馈 → preference_block统计偏好 → 注入打分 prompt
                → parallel_map 8 线程并发,LLM 给每个产品打四维分 + 事实判定（有护栏，只允许微调偏好）
  ↓
  ④ push.py     filter_unpushed 二次拦截(第二层去重)+ 按阈值规则筛
                → 挂 赞/踩 按钮推 Telegram → record_pushed 写回 memory.pushed
```

- **抓取并行(fetch 内 4 源并发)**(fetch→classify→push 顺序)。
- **去重两层、分布两步**:fetch "标记已推送过的";push "拦截去重"。两个脚本各做一次、目的不同。
- **打分(LLM)和筛选推送(代码规则)分开**:classify 只打分,push 才按`is_ai_product AND NOT is_foundation_model AND score≥阈值` 筛，不是 LLM 打完分自动推。
- **反馈跨运行**:点按钮的事件暂存在 Telegram 服务器侧,要等**下次** daily_run 开局由feedback.py 拉回。所以"今天的反馈"在"下次运行"里才被消费。

### 组件细节

- **多源抓取**：每源一个适配器,统一产出 `Product`:
`github.py` / `producthunt.py`:走 API / 常规抓取。
`x_browser.py` / `xiaohongshu_browser.py`:走 **bb-browser** 浏览器 relay——借已登录的真实浏览器会话调站点私有接口(X/小红书无公开 API),用真实登录态、自适应站点改版、规避风控。

- **单源失败独立降级**(跳过该源、用其余源凑数,不整次失败)。
完整 `Product` 落盘 `.store/products.json`;agent 只引用轻量 id,不把全量塞进上下文。

- **LLM 四维分类**(`scripts/classify.py` + `core/filter.py`)。LLM 给每个候选打四维分(inspiration / frontier / uniqueness / buildability)+ 事实判定(is_ai_product /is_foundation_model 等)。`parallel_map` 8 线程并发(单条失败不连累整批)。

- **两层去重**(memory `pushed` 表)。见上方工作流——fetch 早标记 + push 真拦截。

- **Telegram 反馈闭环(偏好学习)**(`push.py` + `feedback.py` + `memory_store.py`):

```
push:  每条产品挂 赞/踩 按钮(callback_data 限 64 字节 → 12 位 sha1 短 hash → fb_map 表存映射)
  ↓    用户点按(事件暂存 Telegram 服务器侧)
feedback.py:  下次运行开局 getUpdates 拉回 → 反查 hash → 写 feedback 表
  ↓
preference_block():  纯代码统计(不调 LLM):按类别统计 赞/踩 + 列最近喜欢/不喜欢的产品名,
                     拼成一段中文偏好文字。省成本、确定性、结构化数据无需语义提取。
  ↓
classify:  这段偏好作为 prompt 一部分喂 LLM,让 LLM 带着口味打分(LLM 在此出现,不在 preference_block 里)
```

两道护栏:**冷启动保护**(反馈 < 5 条不注入,小样本不构成偏好);**注入护栏**(只准微调偏好）
四维分数 ±1~2,不准影响 is_ai_product 等事实判定,防止"客观分类"被"主观喜好"腐蚀)。
偏好为空时 prompt 与历史版本逐字节一致(保证评测基线不被污染)。

- **记忆系统**五张表,是**跨任务长期记忆**(与 checkpoint 的单次任务断点续跑是两回事):`pushed`(跨运行去重)、`notes`(agent 长期判断)、`feedback`(反馈)、`fb_map`(反馈 hash→产品映射)、`kv`(Telegram offset)。

- **无人值守 + 故障告警**(`daily_run.py`)。定时任务调它:收反馈 → 子进程跑 hunt.py(崩溃隔离+ 超时上限)→ 失败发 Telegram 告警。三条 Telegram 消息流:正常产出(带按钮推送)、故障告警(与推送同 bot/chat)、反馈回(下次运行拉取)。"沉默即故障"变成"故障会说话"。

---

## 第三层:SWE-bench 基准验证

### 为什么做

让 harness 去考一场全世界通用的标准化试,得一个分数。

### 两阶段

每题 = 真实开源仓库 + 真实 GitHub bug issue,要求改代码修好。判卷靠藏起来的 FAIL_TO_PASS
测试(当年真人修复 PR 里的测试:打补丁前必挂、打对必过)。
- **答题**(`run_predict.py`):agent 对每题产出 git diff,写官方格式 `predictions.jsonl`。
  **这步没有分数**——标准答案不在手里。
- **阅卷**(官方 harness + Docker):每题在装好依赖的容器里打 patch、跑隐藏测试。

### run_predict.py 五块

1. **工作区准备**:裸镜像缓存(`git clone --bare`,同仓库多题只下载一次)+ 本地 clone +
   checkout base_commit。Lite 里 django 几十题,缓存省几十倍流量和时间。
2. **bash 工具**:与 base_tools 同型,但 cwd 绑死题目工作区——agent 所有命令只在那个文件夹生效,
   `cd ..` 也跳不出去(空间隔离即护栏)。
3. **系统提示词**:四步工作法(grep 定位→sed 分段读→python heredoc 改→看 diff 收尾)+ 明确告知
   "工作区没装依赖,别 import/pytest 验证"(避免烧无效轮次)。
4. **BaseAgent 构造**:`keep_recent_tool_results=12`(失忆循环修复)、`max_iterations=40`(成本闸门)。
5. **批处理**:断点续跑(已出 patch 跳过)+ 单题失败不连累整批 + 空 diff 标记 + `--sample` 随机抽样。

### bash-only 路线

只挂一个 bash 工具,读码/改码/验证全靠 bash(参考 mini-swe-agent)。理由:少两套工具 schema和权限逻辑、管道更简单、和产品猎手"一切能力归于 bash + 脚本"的哲学一脉相承。

### 三个评分版本的区别

- **Lite**(本项目跑的):300 题精简子集,快速测。
- **Verified**:500 题人工校验子集,现在说"SWE-bench 分数"默认指它,榜单顶配 90%+。
- **Pro**:Scale AI 最新最难、防数据污染版,同模型比 Verified 掉 30+ 分。

### 结果

完成评测 ** 135 题**(横跨 django/astropy/sympy/matplotlib/flask/sphinx 等多仓库)中 resolved 84:
- **84/135 ≈ 62%**

**必读口径说明**:
- 这是 Lite 子集(非全 300 题),数字可能偏乐观。
- 该比例反映 **harness 发挥底层模型的工程质量,不是模型本身能力**
- 参照:2026-06 SWE-bench Lite 全量榜首约 69%,被评模型平均约 25.5%。

---

## 目录结构

```
agent.py                 # BaseAgent: ReAct 主循环 + 三层上下文管理 + 工具编排 + 错误处理
llm_client.py            # 双协议归一(UnifiedResponse)+ call_with_retry 重试退避
memory_store.py          # 跨任务记忆(5 表)+ 反馈闭环 + preference_block
checkpoint_store.py      # 单任务 SQLite 会话持久化与 resume
message_compression.py   # Layer1/2 压缩实现
base_tools.py            # 5 个常驻工具
hunt.py                  # 通用 agent 入口
daily_run.py             # 无人值守定时入口 + 故障告警
myagent/
  skills.py              # Skill / SkillManager / load_skill / SkillReattachHook
  workflow.py            # parallel_map 并发执行
tools/__init__.py        # ToolRegistry
skills/product_hunter/
  SKILL.md               # 操作手册(渐进披露注入)
  skill.py               # 纯手册 skill(tools=[],能力走 scripts/ + bash)
  sources/               # github / producthunt / x_browser / xiaohongshu_browser
  scripts/               # fetch / classify / push / read_detail / feedback / 评测脚本
  core/                  # filter(分类)/ notifier(推送)/ product(数据模型)
swebench_runner/
  run_predict.py         # SWE-bench 答题 runner
  README.md              # 评测操作手册
```

## 技术栈

Python · SQLite(WAL)· Anthropic / OpenAI 兼容 API · Telegram Bot API ·
Docker(SWE-bench 评测)· bb-browser(浏览器 relay 抓取)

## License

MIT

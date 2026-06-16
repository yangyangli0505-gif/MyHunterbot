# 产品猎手 Agent —— 架构与设计笔记

> 按"是什么 / 怎么实现 / 亮点（为什么这么设计）"组织，尽量不漏。

## 0. 一句话定位

这是一个**自建的 BaseAgent harness（ReAct 循环框架）+ 一个 product_hunter skill**。你发一句指令，agent 自主调工具把活干完（抓 AI 产品 → 打分 → 推到你 Telegram），干完用一段话汇报。运行环境是 Windows venv（`.venv_win/Scripts/python.exe`，Python 3.14），但能从 WSL 直接调。

---

## 1. 一次请求到底发给大模型什么

`agent.py` 的 `_build_request_kwargs()`（约 line 358）拼出请求，字段就这几样：

- **`model`** —— 从 env `LLM_MODEL` 解析
- **`max_tokens`**
- **`system`** —— 系统提示词
- **`messages`** —— 对话历史（user / assistant / tool_result 交替）
- **`tools`** —— 当前 `self.tools` 投影出的工具 schema（由 `_build_tool_schemas()`，约 line 343 生成）
- **prompt cache** —— 仅 Anthropic 路径加缓存标记

> **亮点**：工具是个"4 元组" `{name, description, input_schema, handler}`，但**只有前三个发给 LLM**，`handler`（真正的 Python 函数）永远留在本地。`_build_tool_schemas()` 投影时就把 handler 丢掉了 —— 模型只知道"有这么个工具、参数长啥样"，不知道也碰不到执行体。

---

## 2. Skills 怎么告诉模型（渐进披露 / Claude Code 式）

skill **不是**开局就把全部工具和手册塞进上下文，而是两段式：

1. **菜单常驻**：`SkillManager.system_prompt()` 把每个 skill 的 `name + description + when_to_use` 一句话塞进 system prompt。开局模型**只有 `load_skill` 这一个 skill 相关工具**。
2. **按需展开**：模型判断该用哪个 skill，调 `load_skill(name)`，手册（`SKILL.md` 全文）才以 **`tool_result`** 的形式注入上下文。

> **亮点**：这就是 Claude Code 的"渐进披露"契约 —— 菜单便宜地常驻，详细手册用到才加载，省上下文。我们对齐的是这个**契约**；至于"`SKILL.md` 在启动时就被读进一个字符串"只是实现细节（进内存 ≠ 进上下文，读进字符串不等于发给模型，要 `load_skill` 后才进 messages）。

---

## 3. 两个工具字典：仓库 vs 工具箱

容易混的核心概念：

| | `ToolRegistry._tools`（仓库） | `BaseAgent.self.tools`（工具箱） |
|---|---|---|
| 角色 | 所有注册过的工具都堆这儿 | 当前**这次能用**的工具 |
| 进上下文？ | 不进 | 投影成 `tools[]` 发给模型 |
| 怎么填 | `register_from_schema(...)` | `export_for_agent()` 从仓库拷过来（agent.py line 291） |

- **常驻工具（base_tools）**：开局就 `register` 进仓库 → `export_for_agent()` 拷进 `self.tools` → 一直发给模型。
- **skill 工具**：`load_skill` 的 handler 闭包**直接写 `agent.tools[tn] = {...}`**，加载后才进工具箱解锁。
- 执行时 `_execute_tool()` 干的是 `handler = self.tools[name]["handler"]; handler(**input)`。

> **亮点**：`load_skill` 这个元工具的 handler 是个**闭包**，靠一个 `_agent_box` 字典持有 agent 引用 —— 解决"handler 需要 agent、agent 又依赖 registry"的循环依赖。

---

## 4. 三层上下文压缩（崩了/超长不丢命）

`_manage_context()`（约 line 500）分层处理：

- **Layer 1 —— tool_result 驱逐**：把老的大 `tool_result` 替换成占位符（原文落盘快照），messages 结构不变但体积骤降。
- **Layer 2 —— LLM 摘要压缩**：超阈值时，调 LLM 把一段历史摘要成散文（`message_compression.py` 明确要求散文段落、不要 bullet），并存磁盘快照。
- **Layer 3 —— 模型主动 compact**：模型自己可以调 compact 工具触发压缩。

---

## 5. SkillReattachHook —— 压缩后手册不消失

- 每份注入的手册带一个**标记** `<<SKILL_MANUAL:name>>`。
- 压缩/驱逐后，`_apply_context_hooks()`（约 line 534）调用 `SkillReattachHook`，把**被调用过的** skill 手册按预算补回上下文。
- 预算限制：**每个 skill 5000、总共 25000**，**最近用的优先**补。

> **亮点**：压缩省了空间，但 agent 不会"失忆"忘了正在用的 skill 怎么操作 —— 这是对标 Claude Code 的关键一环。

---

## 6. 权限三防御

`permissions/manager.py` 的 `PermissionManager.check()` 过三道闸，全过才放行：

1. **白名单**：工具注册了没、`allowed` 是不是 True。没注册 + `default_deny=True` → 直接拒。
2. **参数校验**：跑该工具的 `param_validator`（bash 查命令非空、web_search 查 query 非空）。
3. **人工确认**：`danger_level` 高且配了 `confirm_callback` 时弹给人确认。

> **亮点**：CLI 场景**没配 `confirm_callback`**，所以 bash 这种 `danger_level="high"` 的工具 → 第三道"无人可问 → **自动放行 + 写 audit log**"。不是 bug，是"无人值守自动模式 + 全程审计"的设计。一句话：**默认拒、逐层放行、放行留痕**。审计日志 per-run scoped（每次 run 开局 `reset_log()`）。

---

## 7. 多 Provider 抽象（LLMClient）

`llm_client.py`：

- 两套客户端 —— `AnthropicClient`（直连 Anthropic 协议）和 `OpenAICompatClient`（OpenAI 协议，兼容 DeepSeek/Kimi/中转站）。
- 都转成统一的 **`UnifiedResponse`**（含 `content`=list of `Block`、`stop_reason`、`usage`），上层 BaseAgent 不用关心来源。
- `Block` 是个轻类，模拟 Anthropic SDK 的 content block。
- **prompt cache 仅 Anthropic 原生**；OpenAI 走自动缓存计量。

> **关键细节**（持久化要用到）：OpenAI compat 路径解析 assistant blocks 时**同时兼容对象和 dict**（`block.type if hasattr(block,"type") else block.get("type")`）—— 这让"序列化成 dict 再喂回去"成为可能。

---

## 8. 大重构：product_hunter 改成纯 Claude Code 式（手册 + scripts + bash）

**之前**：skill 把 4 个能力做成"注册进 `self.tools` 的程序化工具"。**之后**：完全对齐 Claude Code ——

- skill **只承载文本手册**（`SKILL.md`），`tools=[]`，不挂任何专属工具。
- 能力变成 `scripts/` 下的 **CLI 脚本**，agent 加载手册后**用常驻 `bash` 工具调脚本**干活。

涉及文件：
- `skills/product_hunter/skill.py` 简化成 `return Skill.from_md(SKILL_MD)`。
- `skills/product_hunter/tools.py` **删除**（原来 4 个 handler + ProductStore + schema 都在这）。
- `SKILL.md` 重写成脚本工作流。

> **亮点**：那 4 个工具没消失，是"换了存在形式"—— 从"注册进字典的函数"变成"盘上的 CLI 脚本"。skill 仍以 `tool_result` 返回手册，只是手册里教的是"用 bash 跑哪个脚本"，而不是"调哪个注册工具"。

---

## 9. 跨进程磁盘 Store（脚本之间怎么共享状态）

每个脚本是**独立进程**，内存里的 `ProductStore` 没法跨进程共享 → 改成**磁盘 JSON store**（`skills/product_hunter/scripts/_common.py`）：

- `.store/products.json` 存完整 Product；脚本只把**短 id + 摘要**打到 stdout（进 agent 上下文），完整 payload 留盘上，agent 用 id 引用 —— 保留了"回摘要不回完整 payload"的取向。
- 短 id 规则 `_ABBR`：github→`gh`、producthunt→`ph`、xiaohongshu→`xhs`、x→`x`，加自增号（gh1/ph2…）。
- `import _common` 时自动 bootstrap：把项目根加进 `sys.path`、强制 utf-8、加载 `.env`。
- `reset_store()`：每次新会话开局清一次（保持"每次干净"）。

---

## 10. 四个脚本

都在 `skills/product_hunter/scripts/` 下，`__init__.py` 是空文件（让 `from ...scripts import _common` 能 import）：

1. **`fetch.py`** —— 抓候选。`--sources github/producthunt/x/xiaohongshu`、`--keywords`、`--limit`（默认 30）。
2. **`classify.py`** —— LLM 批量打标打分。`--ids all` 或具体 id。用 `myagent.workflow.parallel_map`（`max_workers=8, fail_safe=True`）并发跑 `llm_classify_one`，四维打分出 0-10 综合分，生成中文简介/创新点/前景，按分降序。
3. **`read_detail.py`** —— 看某条详情（深挖/核对用）。
4. **`push.py`** —— 推到 Telegram（最终交付）。推送前**必须先 classify**，否则简介/创新点/前景是空的。

**"好货"判据**（打分和挑选）：要"有人真把一个具体产品做出来/开源了"（工具/Agent/框架/CLI/插件/SaaS/小应用都算）；不要纯学习路线/方法论/感想/行业新闻；**唯一硬排除：大厂/lab 的基础模型发布本身**（Llama/Gemini/Qwen/DeepSeek 这类通用大模型权重）；优先近一年的、分高的，质量优先宁缺毋滥。

---

## 11. bash 常驻工具（脚本的执行底座）

`base_tools.py` 加的，`danger_level="high"`：

- 在项目根执行 shell，返回 `exit_code/stdout/stderr`，stdout 尾部截断（12000 字符）。
- **把命令开头的 `python`/`python3` 换成 `sys.executable`** —— 保证脚本用对 venv（Windows 下尤其重要）。

其余常驻工具：`get_current_date`（模型不知道今天几号，判断"近一年"要用）、`list_skills`、`web_search`（Tavily 联网）。

---

## 12. SQLite 状态持久化 + 崩溃恢复（`checkpoint_store.py`）

`agent.py` 早就有 checkpoint **接口**（`create_session/update_session/finalize_session/load_session`、`resume()`、`_react_loop_continue()`），但**没有后端实现**。补上 `SQLiteCheckpointStore`：

- **WAL 模式**（`journal_mode=WAL` + `synchronous=NORMAL`）：一个进程写、另一个进程 `--list-sessions` 读历史不互锁；崩溃时已提交的轮次不丢。
- **每轮落盘**：ReAct loop 每跑完一轮（assistant + tool_results 都进 `messages` 后）调 `_checkpoint_save()` → `update_session()`，把当轮 `messages` + `metrics` 写进库。这就是恢复点。
- **8 位 hex session**：`secrets.token_hex(4)`，撞了重生成。
- **崩溃恢复**：`python hunt.py --resume <session_id>` → `agent.resume()` 从最后存盘那一轮的 messages 接着跑，不重头来。
- **历史查询**：`python hunt.py --list-sessions` 列 id/状态(running/completed/failed)/轮数/指令。
- 表结构：`sessions(session_id, agent_name, user_query, system_prompt, model, status, rounds, messages_json, metrics_json, final_text, error, created_at, updated_at)`，库在 `.checkpoints/hunter.db`。

> **亮点（最硬的坑）**：`self.messages` 里 assistant 的 content 是 **`Block` 对象**（不是 dict），SQLite 存不了。写了 **`serialize_messages()`** 把每个 block 拍平成纯 dict（兼容 Anthropic SDK 的 pydantic block 的 `model_dump()` / 本项目 `Block` / 已是 dict 三种）。反序列化回来是 dict，**两条 provider 路径都吃 dict 形式的 content block**（第 7 节那个兼容写法），所以喂回 LLM 没问题。已用真实 LLM 验证：种一个 running session → 全新 agent（模拟崩溃后新进程）resume → 真实 LLM 调用 → end_turn → 状态 finalize 成 completed。

> **诚实声明**：这不是"完美 resume"—— LLM 中间 reasoning state 不可序列化，恢复的是已完成轮次的 messages 历史，从此为基础进下一轮。

---

## 13. 跨会话记忆（`memory_store.py`）

库在 `.memory/hunter_memory.db`，**永不随会话清空**（这才叫记忆，和 checkpoint/产品 store 的"每次干净"相反）。WAL 模式，两张表：

- **`pushed` 表**（`fingerprint` PK + name/source/url/category/score/session_id/pushed_at）—— 干两件事：
  - **去重**：`is_pushed()` / `filter_unpushed()` / `record_pushed()`。
  - **历史回顾**：`list_pushed(days=7)` 就是"上周推了啥"。
- **`notes` 表**（id/text/tags/created_at）—— 通用长期记忆，`add_note()` / `search_notes()` / `list_notes()`。

**指纹** `product_fingerprint()`：优先 `Product.item_id`（`f"{source}:{native_id}"`，本来就是稳定全局去重键），退到归一化 url，再退到 name。

**常驻 `memory` 工具**（不用 load 任何 skill 就能用），三个 action：
- `remember`（记结论，如"用户不爱看套壳 chatbot"）
- `recall`（关键词搜 notes）
- `recent_pushes`（看最近推过哪些，避免重复）

> **细节**：`MemoryStore` 支持 `HUNTER_MEMORY_DB` 环境变量覆盖库路径（测试/运维换库用）—— 为了能安全测试不污染真库。

---

## 14. 已推产品去重 —— 两层设计

定成**两层**：

| 阶段 | 行为 | 作用 |
|------|------|------|
| **fetch** | 按 `item_id` 给每条打 `pushed` 标 + 报 `new_count` / `already_pushed_count` | 让 agent 提前知道新货够不够，**凑齐再发** |
| **push** | 按 `item_id` 拦截已推的（`--force` 可强推） | **最终硬保险**，绝不重复发 |

- **`fetch.py`**：抓完按 `item_id` 查记忆库，给每条打 `pushed` 标（true=之前推过），并回 `new_count` / `already_pushed_count`。**只标不删** —— 已推的仍在候选里（想看旧货/做对比也行），但 agent 一眼看到有几个是新的。
- **`push.py`**：推送前 `filter_unpushed` 过滤已推的，返回 `skipped_already_pushed`；**若选的全推过，根本不构造 notifier、不打扰 Telegram**；推送成功后 `record_pushed`。
- **`SKILL.md`**：写明流程 —— 优先挑 `pushed=false` 的；新货不够用户要的数量就换词/加源再抓，凑够了**一次性 push，不发半截**；真正的去重拦截仍在 `push.py`（最后一道保险）。

> **亮点（为什么不止放 push）**：只在 push 去重的话，"凑不够数"会在最后一步才暴露 —— agent 挑 5 个、push 一刷发现 3 个推过、只发 2 个，Telegram 上收到"先 2 条再 3 条"两拨，体验碎。fetch 阶段**只标记**让 agent 提前看到新货数、不够就补抓，**push 阶段才拦截**当安全网 —— 和这项目"三防御"一个路子：标记早、拦截晚、defense in depth。

---

## 15. RAG —— 实际不在（死代码）

- `tools/__init__.py` 里 `enable_rag` **默认 False**，开启时才 `from tools.rag import ...`，但 **`tools/rag.py` 文件根本不存在**。
- 而且 `hunt.py` 走的是 `base_tools.py` 那套 `ToolSpec` 列表，**压根没调 `tools/__init__.py` 的构建路径**。
- 结论：RAG 功能等于没有，真要得现写。（同理 `tools/__init__.py` 里那些 `from tools.bash_exec import` 之类也都是指向不存在文件的死代码。）

---

## 16. 文件清单

**新增**：
- `checkpoint_store.py` —— SQLite 状态持久化后端
- `memory_store.py` —— 跨会话记忆后端
- `skills/product_hunter/scripts/{fetch,classify,read_detail,push}.py`、`_common.py`、`__init__.py`

**修改**：
- `hunt.py` —— 接 `checkpoint_store` / `MemoryStore`，加 `--resume` / `--list-sessions`，resume 时不清产品 store
- `base_tools.py` —— 加 `bash` 工具、加 `memory` 常驻工具
- `skills/product_hunter/scripts/fetch.py` —— `pushed` 标记 + `new_count`
- `skills/product_hunter/scripts/push.py` —— 跨会话去重 + `--force`
- `skills/product_hunter/SKILL.md` —— 脚本工作流、去重/记忆/凑数流程
- `skills/product_hunter/skill.py` —— 简化成纯手册

**删除**：
- `skills/product_hunter/tools.py` —— 旧的程序化工具

---

## 17. 推荐运行流程（agent 视角）

```
memory recent_pushes（看最近推过啥）
  → fetch.py（看 new_count，新货不够就再抓/换词凑够）
  → classify.py --ids all（打标打分）
  → read_detail.py（可选，深挖几条）
  → 挑高分且 pushed=false 的，凑齐用户要的数量
  → push.py（一次性推，push 再做最后去重拦截）
  → 一段话汇报：抓了什么、筛了多少、最终推了哪几个+为什么
```

---

## 18. 数据目录小结

| 路径 | 内容 | 生命周期 |
|------|------|----------|
| `.store/products.json` | 当次抓取的完整 Product | 每次会话开局 reset |
| `.checkpoints/hunter.db` | 每个 session 的 messages+metrics | 跨会话保留（崩溃恢复用） |
| `.memory/hunter_memory.db` | 已推去重 + notes 长期记忆 | **永不清空** |

## 评测与代码卫生 (2026-06-11 新增)

### classify 分类器评测 harness

系统的推送决策等价于 `is_ai_product AND NOT is_foundation_model AND interest_score >= t`。
在有人工标注之前, 这套四维打分是未经校准的。新增两个脚本构成验证循环:

1. `scripts/export_labelset.py` — 把 fetch 抓到的真实候选导出成
   `eval/labelset.jsonl` (追加 + 按 item_id 去重, 已标注行不覆盖)。
   人工把每行 `gold_keep` 填成 true/false ("我想不想在 Telegram 收到这条")。
2. `scripts/eval_classify.py --run` — 对标注集真实跑一遍 LLM 分类 (8 线程,
   缓存到 eval/predictions.json), 对阈值 t=0..10 扫描 precision/recall/F1,
   并在指定阈值下列出两类错误: 误杀 (好货被毙, 伤召回) 与漏放 (垃圾被推, 伤精确)。
   `--cached` 用缓存预测重算 (改阈值/标注后不必重新调 API)。

标准迭代流程: 改 filter.py 的 LLM_PROMPT → `--run --save-report` → 对比 F1。
建议标注 ≥50 条再看指标, 否则方差过大。

### 死代码清理

`tools/__init__.py` 原有的 `build_default_registry()` 引用了 6 个从未迁入
本仓库的模块 (python_exec / file_ops / bash_exec / web_tools / browser_use /
rag), 且 hunt.py 的工具构建走 base_tools.py + skill 闭包注册, 不经过它 —
已整体删除, 仅保留真实使用的 ToolRegistry。

## 用户反馈闭环 (2026-06-11 新增)

推送 → 反馈 → 打分的偏好学习闭环, 由四段构成:

1. **push.py / notifier.py**: 每条产品生成 12 位 sha1 短 hash (callback_data 限
   64 字节, item_id 可能超长), hash→产品元数据 存入记忆库 fb_map 表; 推送消息
   挂 inline keyboard, 每个产品一行 [👍/👎], callback_data='fb:u|d:<hash>'。
2. **scripts/feedback.py**: getUpdates 拉回 callback_query (offset 持久化在 kv 表,
   幂等), 反查 hash 落 feedback 表 (同产品重复点按以最后一次为准, 可反悔),
   answerCallbackQuery 给用户轻提示。网络层与解析层分离, process_updates() 纯函数可单测。
3. **memory_store.preference_block()**: 把近 30 天反馈压缩成一小段中文摘要
   (分类 up/down 统计 + 最近喜欢/不喜欢的例子)。冷启动保护: 反馈 <5 条返回空串。
4. **filter.llm_classify_one(prefs=...)**: 摘要注入打分 prompt, 带护栏 — 只允许
   微调四维分数 (±1~2), 不得影响 is_ai_product 等事实判定, 防止偏好把分类器
   带偏成纯迎合的过滤器。prefs="" 时行为与历史版本逐字节一致 (eval 基线不受污染)。

已离线验证: 键盘构建 (callback_data 长度)、update 解析 (反悔/未知hash/非本协议消息)、
冷启动保护、偏好摘要、prompt 双路径格式化、offset 幂等。**Telegram 网络层未实测**
(沙箱不可达), 首次真实运行注意: getUpdates 与 webhook 互斥。

## 可靠性三件套 + SWE-bench

1. **重试退避** (llm_client.call_with_retry): 重试策略从两个 SDK 的隐式默认
   (Anthropic 2 次 / OpenAI 4 次, 均静默) 收口到 LLMClient 层统一做 —— 单一职责点、
   每次重试有日志、避免 SDK x 本层重试叠加成乘法。只重试 transient
   (超时/连接/429/5xx/529), 401/400/404 立刻抛。Telegram sendMessage 同策略 3 次。
2. **无人值守入口** (daily_run.py): 定时任务调它而非 hunt.py。顺序 = 收反馈 →
   子进程跑主任务 (崩溃隔离 + 超时上限) → 失败发 Telegram 告警。"沉默即故障"
   变成"故障会说话"。反馈回收是异步的: 用户随时点按钮, 下次运行开局收走。
3. **SWE-bench runner** (swebench_runner/): bash-only 路线测 BaseAgent harness 本身。
   裸镜像缓存 + 本地 clone + checkout base_commit + git diff 收 patch +
   官方 predictions.jsonl 格式 + 断点续跑。管道已用真实 GitHub clone 冒烟验证;
   LLM 阶段与 Docker 评测需在本地执行 (见 swebench_runner/README.md)。

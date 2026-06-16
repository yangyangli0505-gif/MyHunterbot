"""
Filter — 两层筛选 (面向"有趣的 AI 产品")。

Layer 1: rule prefilter (rule_prefilter)
    不调 LLM。GitHub repo 一律放行 (本来就是产品/项目); 其他源按 AI 关键词或
    热度阈值预筛, 把明显无关的 (纯生活/新闻/八卦) 挡在 LLM 之外, 省 token。

Layer 2: LLM filter (llm_classify_one)
    判 is_ai_product / maker / is_foundation_model / category / interest_score /
    summary_zh / innovation / prospect, 并据此决定 is_interesting。

模型解析遵循 旧 hunter 踩过的坑: 参数 model > env LLM_MODEL > 兜底, 绝不硬编码忽略入参。
"""

import json
import logging
import os
import re
from typing import Optional

from .product import Product

logger = logging.getLogger("product_hunter.filter")


CATEGORIES = "agent / rag / image / video / voice / dev-tool / llm-app / model / data / other"


def rule_prefilter(product: Product) -> bool:
    """决定是否进 LLM。返回 True 进入下一阶段。

    取向: 用户 token 充足, 不要关键词预筛 (会漏掉不含词的好内容)。这里**全放行**,
    把"是不是 AI 产品 / 有不有趣"完全交给 LLM 判断。只挡掉完全空白的垃圾 (省一次无意义调用)。
    """
    blank = not (product.name or product.title or product.description or product.tags)
    product.passed_rules = not blank
    return not blank


LLM_PROMPT = """你是 AI 圈资深产品猎人。用户是 vibecoding 时代的年轻开发者, 想每天看到**最有趣最前沿的
AI 产品和工具**(GitHub/Product Hunt/X/小红书 上近期新出现的), 尤其关注个人开发者 / 小团队
借 AI 搞出的东西。判定核心只有一条: 这条内容能不能让读者 **get 到一个具体的、值得知道的
AI 产品/项目**(有名字、能查到/能去用/能去 star, 或明确指认某个具体产品)。口吻不重要——
不管是发布、安利、测评、吐槽, 还是"我手搓了个项目去上岸"的故事, 只要核心有个具体产品/项目
就要; 只有完全没有具体产品可指认的(纯感想/方法论/行业评论)才不要。谁做的都行(个人/小团队/大厂)。

"产品"从宽认定, 下列**全都算**: 工具 / Agent / 框架 / 库 / CLI / SaaS / 小应用 / 玩具,
浏览器插件、VSCode/Obsidian 等编辑器插件、ChatGPT/Claude 插件, 生产力 & 创作类工具
(如 YouMind 这种 AI 笔记/创作/思考工具) 等等。只要有"东西能用 / 能跑 / 能装"就算产品。

用户**唯一明确不要**的是: 大厂/lab 的**基础模型发布**本身 (如 Llama / Gemini / Gemma /
Qwen / DeepSeek / Mistral / GLM 等官方权重开源 / 通用大模型发布)。除此之外, **大厂做的
有趣产品/工具照样要**, 和 indie 产品一视同仁按"有不有趣 / 前不前沿"打分排序。

输入:
  source: {source}
  name: {name}
  title: {title}
  url: {url}
  is_open_source: {is_open_source}
  author: {author}
  description: {description}
{prefs_section}
只输出 JSON, 不要任何其他文字, 不要 markdown code block:

{{
  "is_ai_product": true/false,
  "is_recent": true/false,
  "maker": "indie / small_co / big_co / unknown 之一",
  "is_foundation_model": true/false,
  "category": "{categories}" 之一,
  "inspiration_score": 0-10,
  "frontier_score": 0-10,
  "uniqueness_score": 0-10,
  "buildability_score": 0-10,
  "summary_zh": "一句话中文介绍这个产品是干嘛的, 40字内",
  "innovation": "亮点/创新点: 和已有产品比新在哪, 50字内",
  "prospect": "可能的应用前景 / 会不会火, 40字内"
}}

判断标准:
- is_ai_product: 核心判据是"帖子里有没有一个**具体的、值得知道的 AI 产品/项目**"
    (工具/Agent/框架/库/CLI/插件/SaaS/小应用/玩具均可)。**按"有没有具体产品"判, 不按口吻判**:
    * true (不论发布/安利/测评/吐槽/上岸故事, 只要核心有个具体产品/项目):
      - 有人做出来/发布/开源了一个具体产品或项目 (有名字、有 repo/链接/可访问)。
      - 包括"我手搓了个 X 项目拿了 offer / 上岸"这类故事 —— **X 这个项目本身就是产品, 要**。
      - 包括对某个**具体已有产品**的测评/吐槽/对比/安利 (让读者 get 到这产品、好不好用),
        例: "要从 Claude Code 搬到 Codex 吗"、"某 GPT 插件实测翻车"。哪怕是转述/安利别人做的也算。
    * false (完全没有具体产品可指认时才 false):
      - 纯学习路线 / 方法论 / 教程框架, 没有一个具体产品 (例: "AI 开发学习路线分享")。
      - 对"AI"的笼统感想 / 情绪 / 认知吐槽, 只把大众皆知的模型当背景板、无具体产品信息
        (例: "认知断层了""又被 GPT 震惊了")。
      - 行业评论 / 新闻 / 融资 / 榜单 / 课程营销。
    一句话: 读者看完能 get 到一个具体的、值得知道的产品/项目吗? 能 → true (哪怕是吐槽或上岸故事);
    完全 get 不到具体东西 → false。
- is_recent: 是不是**近一年 (2025-06 起至今)** 才出现/发布/翻红的新产品或新项目。
    明显是两年前及更早的老东西 → false; 拿不准 / 看起来是近一年的东西 → true。
- maker: 谁做的。indie=个人/独立开发者; small_co=创业团队/小公司; big_co=大厂或知名机构
    (Google/Meta/OpenAI/Anthropic/阿里/字节/腾讯/百度/微软/英伟达/DeepSeek 等); unknown=判断不了。
    线索: author、仓库 owner、描述口吻。判断不了就 unknown。
- is_foundation_model: 是不是一次"基础大模型/通用模型"的发布或权重开源 (而非基于模型做的应用)。
    **只有这一项命中才会被排除**, 其它一律保留。

打分视角: 读者是一名**想做项目、冲大厂工作的年轻 AI 开发者**, 想从这些产品里找灵感、学技术、
看清前沿方向。四个维度**各自独立**打 0-10, 不要互相迁就, 大胆拉开差距 (该 9 给 9, 该 1 给 1):
- inspiration_score 启发性 (最重要): 对这样的开发者, 有多少**可借鉴的思路 / 技术点 / 值得做的方向**。
    0-2 看完毫无收获; 3-5 有点小启发; 6-8 有明确可借鉴的点子/技术; 9-10 让人想立刻动手做点什么。
- frontier_score 前沿度: 技术 / 玩法有多新。
    0-2 老掉牙套路 (又一个套壳 chatbot); 3-5 常规但还算时新; 6-8 用了较前沿的思路 (新的 agent/rag/多模态玩法);
    9-10 走在最前面 / 没见过的新范式。
- uniqueness_score 差异化: 和已有同类比, 角度 / 做法有多独特。
    0-2 和一堆产品没区别; 3-5 略有不同; 6-8 有明显独特角度; 9-10 独一份。
- buildability_score 可上手: 个人 / 小团队能不能复刻、能不能学到东西 (开源 / 有文档 / 思路清晰 加分)。
    0-2 黑盒, 学不到也抄不了; 3-5 思路能猜个大概; 6-8 开源或讲清了做法, 可上手; 9-10 直接能照着复刻。
- innovation: 必须和"已有同类产品"对比着说新在哪 (没有就说"暂无明显差异")。
- prospect: 它解决什么场景、有没有想象空间。
"""


def _coerce_score(raw) -> int:
    try:
        v = int(round(float(raw)))
    except (TypeError, ValueError):
        return 0
    return max(0, min(10, v))


def llm_classify_one(product: Product, llm_client, model: Optional[str] = None,
                     prefs: str = "") -> Product:
    """用 LLM 给单个 product 打标。失败时安全降级 (is_interesting=False)。

    model 解析: 显式参数 > env LLM_MODEL > 兜底 sonnet。
    prefs: 用户近期真实反馈摘要 (来自 Telegram 👍/👎, MemoryStore.preference_block())。
        空串 = 不注入, 行为与历史版本完全一致 (eval 基线、冷启动都走这条路)。
        注入时带护栏: 只允许微调四维分数, 不允许改 is_ai_product 等事实判定 —
        防止偏好把分类器带偏成"只会迎合"的过滤器。
    """
    chosen_model = model or os.getenv("LLM_MODEL") or "claude-sonnet-4-5-20250929"

    prefs_section = ""
    if prefs:
        prefs_section = (
            "\n用户近期对推送的真实反馈 (Telegram 按钮统计, 仅供参考):\n"
            f"{prefs}\n"
            "使用规则: 这些反馈**只能**用来微调 inspiration/frontier/uniqueness/"
            "buildability 四个分数 (与用户口味相符的方向 +1~2 分, 明显反感的 -1~2 分),"
            "**不得**影响 is_ai_product / is_recent / is_foundation_model / maker"
            " 等事实性判定。\n"
        )

    prompt = LLM_PROMPT.format(
        source=product.source,
        name=product.name[:120],
        title=product.title[:200],
        url=product.url,
        is_open_source=product.is_open_source,
        author=(product.author or "")[:80],
        description=(product.description or "")[:1500],
        categories=CATEGORIES,
        prefs_section=prefs_section,
    )

    text = ""
    try:
        resp = llm_client.messages.create(
            model=chosen_model,
            max_tokens=400,
            system="You are a JSON-only response generator. Output only valid JSON, no markdown.",
            messages=[{"role": "user", "content": prompt}],
        )
        for block in resp.content:
            if hasattr(block, "text"):
                text += block.text
        text = text.strip()
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
        data = json.loads(text)

        product.is_ai_product = bool(data.get("is_ai_product", False))
        product.is_recent = bool(data.get("is_recent", True))
        product.category = str(data.get("category", "") or "")
        product.inspiration_score = _coerce_score(data.get("inspiration_score", 0))
        product.frontier_score = _coerce_score(data.get("frontier_score", 0))
        product.uniqueness_score = _coerce_score(data.get("uniqueness_score", 0))
        product.buildability_score = _coerce_score(data.get("buildability_score", 0))
        # 综合分: 偏重"对开发者的启发", 次重前沿度, 再看差异化与可上手。
        product.interest_score = _coerce_score(
            0.35 * product.inspiration_score
            + 0.30 * product.frontier_score
            + 0.20 * product.uniqueness_score
            + 0.15 * product.buildability_score
        )
        product.summary_zh = str(data.get("summary_zh", "") or "")
        product.innovation = str(data.get("innovation", "") or "")
        product.prospect = str(data.get("prospect", "") or "")
        product.maker = str(data.get("maker", "") or "unknown").strip() or "unknown"
        product.is_foundation_model = bool(data.get("is_foundation_model", False))

        # 用户取向: 排除 (a) 大厂/lab 基础模型发布; (b) 明确不是近一年的老东西。
        # 其余 (含大厂的有趣产品) 只要是真 AI 产品就放行, 高低交给 interest_score 排序。
        if product.is_foundation_model or not product.is_recent:
            product.is_interesting = False
        else:
            product.is_interesting = product.is_ai_product
    except json.JSONDecodeError as e:
        logger.warning(f"LLM non-JSON for {product.short_repr()}: {e}; raw={text[:150]}")
        product.is_interesting = False
    except Exception as e:
        logger.error(f"LLM classify failed for {product.short_repr()}: {type(e).__name__}: {e}")
        product.is_interesting = False

    return product

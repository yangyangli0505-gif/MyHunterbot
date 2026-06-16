"""
Product — 单个 AI 产品的数据模型。
============================================

一条 Product 流过 pipeline 的生命周期:
    1. Source 填充原始字段 (name/url/description/score/...)
    2. rule prefilter 设 passed_rules (决定是否进 LLM)
    3. LLM filter 填 is_ai_product / is_interesting / category / interest_score / ...
    4. Notifier 推送 is_interesting=True 的

为什么不复用 apps/hunter 的 Item:
    Item 的 LLM 字段是"变现机会"维度 (opportunity_type / effort / 套利路径),
    这个 app 关心的是"产品"维度 (是不是 AI 产品 / 开不开源 / 有不有趣 / 属于哪类),
    强行复用会让两套语义在同一个 dataclass 里打架。
"""

from dataclasses import dataclass, field, asdict


@dataclass
class Product:
    # ============ Source 填充 ============
    source: str                       # github / producthunt / x / xiaohongshu
    item_id: str                      # 全局唯一去重键: f"{source}:{native_id}"
    name: str                         # 产品名 (尽量干净, 不含描述)
    url: str                          # 主链接 (产品页 / 帖子 / 仓库)
    title: str = ""                   # 原始标题 (可能含描述, 给 LLM 读)
    description: str = ""

    # 开源信息 (这个 app 的核心维度之一)
    is_open_source: bool = False      # 是否已知开源
    repo_url: str = ""                # 开源仓库地址 (若有)

    # 流行度指标 (各源含义不同: stars / votes / likes)
    score: int = 0
    score_delta: int = 0
    comments: int = 0
    age_hours: float = 0.0

    author: str = ""                  # 作者 / 团队 (若有)
    tags: list = field(default_factory=list)   # 源自带标签 (PH topics / github lang)
    raw: dict = field(default_factory=dict)

    # ============ Pipeline 填充 ============
    passed_rules: bool = False

    # LLM 输出
    is_ai_product: bool = False       # 是不是一个 AI 产品/项目 (过滤掉纯新闻/八卦)
    is_recent: bool = True            # 是否近半年新品 (拿不准默认 True, 仅明确老旧才 False)
    is_interesting: bool = False      # 是否值得推送
    category: str = ""                # agent / rag / image / video / voice / dev-tool / llm-app / model / other
    # 综合分 0-10 (排序用) = 启发*0.35 + 前沿*0.30 + 差异*0.20 + 可上手*0.15
    interest_score: int = 0
    inspiration_score: int = 0        # 启发性: 对开发者有多少可借鉴的思路/技术点/方向
    frontier_score: int = 0           # 前沿度: 技术/玩法有多新 (vs 老套路)
    uniqueness_score: int = 0         # 差异化: 和已有同类比有多独特
    buildability_score: int = 0       # 可上手: 个人能不能复刻 / 学到东西
    summary_zh: str = ""              # 一句话中文介绍
    innovation: str = ""              # 亮点/创新点: 对比已有产品, 新在哪
    prospect: str = ""                # 可能的应用前景 / 会不会火
    maker: str = ""                   # 创作者类型: indie / small_co / big_co / unknown
    is_foundation_model: bool = False # 是否是 (大厂) 基础模型发布 — 命中则不推

    def to_dict(self) -> dict:
        return asdict(self)

    def short_repr(self) -> str:
        oss = "OSS" if self.is_open_source else "closed"
        return f"[{self.source}/{oss}] {self.name[:50]} (score={self.score})"

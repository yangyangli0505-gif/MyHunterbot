"""
GitHub Source — 用 Search API 抓**近半年内新建**的 AI 开源项目 (按 star 排)。

为什么不用 trending:
    trending HTML 只有当天上榜那 ~25 个, 且很多是多年老仓库今天才冒头, 拿不到创建时间,
    无法卡"近半年新品"。Search API 支持 created:>DATE + 关键词 + sort:stars, 直接捞出
    "最近半年新建、最受关注"的项目, 召回和新鲜度都远胜 trending。

无 token 也能用 (Search API 未认证限速 10 req/min, 我们一轮只发几个查询)。
设 GITHUB_TOKEN 可提到 30 req/min。AI 相关性的细判仍交给 LLM filter, 这里只负责"捞近半年的"。
"""

import datetime as _dt
import logging
import os
from typing import Optional

from ..core.source import ProductSource
from ..core.product import Product

logger = logging.getLogger("product_hunter.source.github")

# 几组关键词, 拼出广度 (每组一个查询)。GitHub 搜索里空格=AND, 故用 OR + 括号。
DEFAULT_QUERIES = [
    "llm OR agent OR rag OR llmops OR \"ai agent\"",
    "gpt OR copilot OR mcp OR chatbot OR \"prompt engineering\"",
    "diffusion OR multimodal OR \"text-to-image\" OR \"image generation\" OR tts OR \"voice clone\"",
    "\"ai tool\" OR \"ai app\" OR generative OR \"ai assistant\"",
    # RAG / 知识库 / 第二大脑类工具 (单层 OR, GitHub 不接受多个括号 OR 组相 AND)
    "\"semantic search\" OR \"knowledge base\" OR \"second brain\" OR \"vector database\" OR \"rag pipeline\"",
    # AI 插件 / 编辑器&浏览器扩展 / 生产力创作工具 (YouMind 类)
    "\"obsidian plugin\" OR \"raycast extension\" OR \"vscode extension\" OR \"browser extension\" OR \"ai plugin\"",
]


class GitHubSource(ProductSource):
    name = "github"
    SEARCH_URL = "https://api.github.com/search/repositories"

    def __init__(self, since: str = "daily", languages: Optional[list[str]] = None,
                 timeout_s: float = 30.0, recent_days: int = 182, min_stars: int = 8,
                 per_page: int = 50, max_repos: int = 150,
                 queries: Optional[list[str]] = None, token: Optional[str] = None):
        """
        Args:
            recent_days: 只要这么多天内**新建**的仓库 (默认 182 ≈ 半年)
            min_stars:   star 下限, 滤掉没人看的
            per_page:    每个查询取多少 (<=100)
            max_repos:   总上限 (跨查询去重后截断)
            queries:     关键词查询组; None 用 DEFAULT_QUERIES
            token:       GitHub token; None 时读 env GITHUB_TOKEN (有则提速率)
            since/languages: 仅为兼容旧调用保留, 已不参与 (改为按 created 日期捞)
        """
        self.recent_days = recent_days
        self.min_stars = min_stars
        self.per_page = min(per_page, 100)
        self.max_repos = max_repos
        self.queries = queries or DEFAULT_QUERIES
        self.timeout_s = timeout_s
        self.token = token or os.getenv("GITHUB_TOKEN")

    def fetch(self) -> list[Product]:
        since_date = (_dt.date.today() - _dt.timedelta(days=self.recent_days)).isoformat()
        # 每个查询各拿一批 (各自按 star 降序), 再按查询轮流合并, 保证每组都有份额。
        per_query = [
            self._search(f"{kw} created:>{since_date} stars:>={self.min_stars}")
            for kw in self.queries
        ]
        # 额外一轮"新鲜低星"召回: 加 star 上限 + 按最近活跃排序, 否则上面的 star 降序会
        # 把名额全填成 100+ star 的, 早期个人开发(8~60 star)永远露不出来。
        fresh = self._search(
            f"ai OR llm OR agent created:>{since_date} "
            f"stars:{self.min_stars}..60",
            sort="updated")
        per_query.append(fresh)
        seen: set[str] = set()
        products: list[Product] = []
        i = 0
        while len(products) < self.max_repos:
            progressed = False
            for items in per_query:
                if i < len(items):
                    progressed = True
                    full_name = items[i].get("full_name") or ""
                    if not full_name or full_name in seen:
                        continue
                    seen.add(full_name)
                    products.append(self._parse(items[i]))
                    if len(products) >= self.max_repos:
                        break
            if not progressed:
                break
            i += 1
        logger.info(f"GitHub search (created>{since_date}, stars>={self.min_stars}): "
                    f"{len(products)} repos from {len(self.queries)} queries")
        return products

    def _search(self, q: str, sort: str = "stars") -> list[dict]:
        import httpx
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ai-hunter/1.0",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        params = {"q": q, "sort": sort, "order": "desc", "per_page": self.per_page}
        try:
            r = httpx.get(self.SEARCH_URL, headers=headers, params=params,
                          timeout=self.timeout_s, follow_redirects=True)
            r.raise_for_status()
            return r.json().get("items", []) or []
        except Exception as e:
            logger.error(f"github search failed (q={q[:40]}...): {type(e).__name__}: {e}")
            return []

    def _parse(self, it: dict) -> Product:
        full_name = it.get("full_name", "")
        owner = (it.get("owner") or {}).get("login", "") or full_name.partition("/")[0]
        language = it.get("language") or ""
        topics = it.get("topics") or []
        stars = int(it.get("stargazers_count") or 0)
        created_at = it.get("created_at") or ""
        age_hours = self._age_hours(created_at)
        url = it.get("html_url") or f"https://github.com/{full_name}"

        tags = list(topics)
        if language:
            tags.append(language)

        return Product(
            source="github",
            item_id=f"github:{full_name}",
            name=it.get("name") or full_name.partition("/")[2],
            title=full_name + (f" ({language})" if language else ""),
            url=url,
            description=it.get("description") or "",
            is_open_source=True,
            repo_url=url,
            score=stars,
            comments=int(it.get("open_issues_count") or 0),
            age_hours=age_hours,
            author=owner,
            tags=tags,
            raw={"full_name": full_name, "language": language, "stars": stars,
                 "created_at": created_at, "topics": topics,
                 "forks": it.get("forks_count")},
        )

    @staticmethod
    def _age_hours(created_at: str) -> float:
        if not created_at:
            return 0.0
        try:
            dt = _dt.datetime.fromisoformat(created_at.replace("Z", "+00:00"))
            now = _dt.datetime.now(_dt.timezone.utc)
            return max(0.0, (now - dt).total_seconds() / 3600.0)
        except Exception:
            return 0.0

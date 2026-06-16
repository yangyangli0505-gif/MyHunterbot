"""
Product Hunt Source — 抓 PH 当日热门产品。

GraphQL endpoint: https://api.producthunt.com/v2/api/graphql
认证: PRODUCTHUNT_TOKEN (env)。没 token 时 fetch() 返 [] 不抛异常。

开源判定: PH 产品本身不一定开源, 但很多 AI 工具会在 website 放 GitHub 链接。
我们检查 url/website 是否指向 github.com → is_open_source + repo_url。
拿不到 website 字段时只能保守标 closed, 真正的开源识别交给 LLM filter 兜底。
"""

import logging
import os
import re
from typing import Optional

from ..core.source import ProductSource
from ..core.product import Product

logger = logging.getLogger("product_hunter.source.producthunt")

GRAPHQL_QUERY = """
query TodayPosts($first: Int!) {
  posts(first: $first, order: VOTES) {
    edges {
      node {
        id
        name
        tagline
        url
        website
        votesCount
        commentsCount
        createdAt
        description
        topics(first: 5) { edges { node { name } } }
      }
    }
  }
}
"""

_GITHUB_RE = re.compile(r"https?://github\.com/[\w.\-]+/[\w.\-]+", re.I)


class ProductHuntSource(ProductSource):
    name = "producthunt"
    API_URL = "https://api.producthunt.com/v2/api/graphql"

    def __init__(self, token: Optional[str] = None, first: int = 20, timeout_s: float = 30.0):
        self.token = (token or os.getenv("PRODUCTHUNT_TOKEN", "")).strip()
        self.first = first
        self.timeout_s = timeout_s

    def fetch(self) -> list[Product]:
        if not self.token:
            logger.warning("PRODUCTHUNT_TOKEN not set, skipping PH source.")
            return []

        import httpx
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        payload = {"query": GRAPHQL_QUERY, "variables": {"first": self.first}}
        try:
            r = httpx.post(self.API_URL, json=payload, headers=headers, timeout=self.timeout_s)
            r.raise_for_status()
            data = r.json()
        except Exception as e:
            logger.error(f"PH fetch failed: {type(e).__name__}: {e}")
            return []

        if "errors" in data:
            logger.error(f"PH GraphQL errors: {data['errors']}")
            return []

        edges = (data.get("data") or {}).get("posts", {}).get("edges", []) or []
        out = []
        for edge in edges:
            try:
                out.append(self._parse(edge["node"]))
            except Exception as e:
                logger.warning(f"PH parse failed: {e}")
        logger.info(f"PH: fetched {len(out)} posts")
        return out

    def _parse(self, node: dict) -> Product:
        post_id = node["id"]
        name = node.get("name", "")
        tagline = node.get("tagline", "")
        website = (node.get("website") or "").strip()
        ph_url = node.get("url") or f"https://www.producthunt.com/posts/{post_id}"
        description = (node.get("description") or "").strip()

        topic_edges = (node.get("topics") or {}).get("edges", []) or []
        topics = [te["node"]["name"] for te in topic_edges if te.get("node")]

        # 开源探测: website 或描述里有 github 仓库链接
        repo = ""
        for hay in (website, description):
            m = _GITHUB_RE.search(hay or "")
            if m:
                repo = m.group(0)
                break

        return Product(
            source="producthunt",
            item_id=f"producthunt:{post_id}",
            name=name,
            title=(f"{name} — {tagline}" if tagline else name)[:200],
            url=ph_url,
            description=description[:1500],
            is_open_source=bool(repo),
            repo_url=repo,
            score=node.get("votesCount", 0) or 0,
            comments=node.get("commentsCount", 0) or 0,
            tags=topics,
            raw={"ph_id": post_id, "name": name, "tagline": tagline,
                 "website": website, "topics": topics},
        )

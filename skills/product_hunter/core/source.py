"""
ProductSource — 信息源抽象。

设计原则 (沿用 hunter 的经验):
    1. fetch() 返 list[Product], 不做过滤 (过滤是 pipeline 的事)
    2. 失败返 [], 不抛异常 (one source down 不挂整个 pipeline)
    3. 自带速率控制 (sleep 在 fetch 内部)
    4. 同步 (整体跑频率低, 不需要 async)
"""

from abc import ABC, abstractmethod
import logging

from .product import Product

logger = logging.getLogger("product_hunter.source")


class ProductSource(ABC):
    name: str = "unknown"

    @abstractmethod
    def fetch(self) -> list[Product]:
        """拉取最新内容, 返回 Product 列表。失败时返 []。"""
        ...

    def safe_fetch(self) -> list[Product]:
        """带异常保护的 fetch — 单源失败不挂 pipeline。"""
        try:
            products = self.fetch()
            logger.info(f"[{self.name}] fetched {len(products)} products")
            return products
        except Exception as e:
            logger.error(f"[{self.name}] fetch failed: {type(e).__name__}: {e}")
            return []

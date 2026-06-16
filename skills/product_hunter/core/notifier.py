"""
Notifier — 推送抽象 + Telegram 实现 (面向 AI 产品的日报格式)。
"""

from abc import ABC, abstractmethod
from typing import Optional
import os
import logging

from .product import Product

logger = logging.getLogger("product_hunter.notifier")

CATEGORY_LABELS = {
    "agent": "🤖 Agent", "rag": "📚 RAG", "image": "🎨 图像", "video": "🎬 视频",
    "voice": "🎙️ 语音", "dev-tool": "🛠️ 开发工具", "llm-app": "💬 LLM 应用",
    "model": "🧠 模型", "data": "📊 数据", "other": "✨ 其他",
}

SOURCE_LABELS = {
    "github": "GitHub", "producthunt": "ProductHunt", "x": "X", "xiaohongshu": "小红书",
}

MAKER_LABELS = {
    "indie": "👤 个人", "small_co": "🌱 小团队", "big_co": "🏢 大厂", "unknown": "",
}


class Notifier(ABC):
    @abstractmethod
    def send(self, products: list[Product], header: str = "") -> bool:
        ...


class TelegramNotifier(Notifier):
    """Telegram Bot 推送。凭据从 env: TELEGRAM_BOT_TOKEN + TELEGRAM_USER_ID。"""

    API_BASE = "https://api.telegram.org"

    def __init__(self, bot_token: Optional[str] = None, user_id: Optional[str] = None):
        self.bot_token = bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.user_id = user_id or os.getenv("TELEGRAM_USER_ID", "").strip()
        if not self.bot_token or not self.user_id:
            raise RuntimeError("Telegram credentials missing. Set TELEGRAM_BOT_TOKEN "
                               "and TELEGRAM_USER_ID in env or .env.")

    def send(self, products: list[Product], header: str = "",
             feedback_hashes: Optional[dict] = None) -> bool:
        """推送。feedback_hashes: {item_id: 短hash}; 给了就在每页消息下挂
        每个产品一行 [N👍 N👎] 反馈按钮 (callback_data='fb:u/d:<hash>')。"""
        if not products:
            logger.info("no products to push")
            return True

        PAGE_SIZE = 8
        total_pages = (len(products) + PAGE_SIZE - 1) // PAGE_SIZE
        all_ok = True
        for page in range(total_pages):
            chunk = products[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
            base = header or "🚀 今日 AI 产品精选"
            page_header = f"{base} ({page + 1}/{total_pages})" if total_pages > 1 else base
            kb = self._build_keyboard(chunk, feedback_hashes) if feedback_hashes else None
            if not self._send_text(self._format(chunk, page_header), reply_markup=kb):
                all_ok = False
            if page < total_pages - 1:
                import time
                time.sleep(1.0)
        return all_ok

    @staticmethod
    def _build_keyboard(chunk: list[Product], feedback_hashes: dict) -> Optional[dict]:
        """每个产品一行两个按钮: 'N 产品名… 👍' / '👎'。callback_data ≤ 64 字节。"""
        rows = []
        for i, p in enumerate(chunk, 1):
            h = feedback_hashes.get(p.item_id)
            if not h:
                continue
            label = f"{i}. {p.name[:14]}"
            rows.append([
                {"text": f"{label} 👍", "callback_data": f"fb:u:{h}"},
                {"text": "👎", "callback_data": f"fb:d:{h}"},
            ])
        return {"inline_keyboard": rows} if rows else None

    def _format(self, products: list[Product], header: str) -> str:
        lines = [f"<b>{_escape(header)}</b>", ""]
        for i, p in enumerate(products, 1):
            cat = CATEGORY_LABELS.get(p.category, p.category or "✨")
            src = SOURCE_LABELS.get(p.source, p.source)
            oss = "🟢开源" if p.is_open_source else "🔒闭源"
            maker = MAKER_LABELS.get(p.maker, "")
            meta = f"   {cat} · {src} · {oss}" + (f" · {maker}" if maker else "")
            lines.append(f"<b>{i}. {_escape(p.name[:80])}</b>  <i>({p.interest_score}/10)</i>")
            lines.append(meta)
            if p.summary_zh:
                lines.append(f"   💡 {_escape(p.summary_zh)}")
            if p.innovation:
                lines.append(f"   ✨ <b>创新</b>: {_escape(p.innovation)}")
            if p.prospect:
                lines.append(f"   🔭 <b>前景</b>: {_escape(p.prospect)}")
            link = p.repo_url or p.url
            lines.append(f"   🔗 <a href=\"{_escape(link)}\">{'仓库' if p.repo_url else '链接'}</a>")
            lines.append("")
        text = "\n".join(lines)
        if len(text) > 3900:
            logger.warning(f"page text {len(text)} > 3900, truncating")
            text = text[:3900] + "\n\n... (truncated)"
        return text

    def _send_text(self, text: str, reply_markup: Optional[dict] = None) -> bool:
        import httpx
        url = f"{self.API_BASE}/bot{self.bot_token}/sendMessage"
        payload = {"chat_id": self.user_id, "text": text,
                   "parse_mode": "HTML", "disable_web_page_preview": True}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        from llm_client import call_with_retry
        try:
            def _post():
                resp = httpx.post(url, json=payload, timeout=30.0)
                if resp.status_code in (429, 500, 502, 503, 504):
                    # 带 status_code 抛出, call_with_retry 识别为 transient
                    err = RuntimeError(f"telegram http {resp.status_code}")
                    err.status_code = resp.status_code
                    raise err
                return resp
            r = call_with_retry(_post, label="telegram.sendMessage", max_attempts=3)
            data = r.json()
            if not data.get("ok"):
                logger.error(f"Telegram API error: {data}")
                return False
            logger.info(f"Telegram pushed: msg_id={data['result']['message_id']}")
            return True
        except Exception as e:
            logger.error(f"Telegram send failed: {type(e).__name__}: {e}")
            return False


def _escape(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

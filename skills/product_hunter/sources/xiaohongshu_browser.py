"""
Xiaohongshu Source — 通过 bb-browser 用**真实登录态浏览器**按关键词搜小红书笔记。

和 X 源 (x_browser.py) 同一套思路, 只是换成 bb-browser 自带的 xiaohongshu/* adapter:
    在你**已登录 xiaohongshu.com 的真实 Chrome** 标签里跑 JS, 调小红书自己的搜索/笔记
    接口 (带你的 cookie)。adapter 动态适配小红书改版; 是你本人发的请求, 风控最低。

为什么换掉旧的 vendored CDP / MCP 方案:
    旧方案要单独维护一套 Go server / vendored cli + 自己的 9222 Chrome, 多一个进程多一份
    登录态。统一到 bb-browser 后: 一个工具、一套"失败自动跳过"、X 和小红书可共用同一个
    Chrome (bb-browser 按 adapter 域名自动挑对应已登录的标签页)。

依赖:
    1. 装 bb-browser:  npm i -g bb-browser  (本机一次, 已装)
    2. 一个登录了 xiaohongshu.com 的 Chrome:
       - 复用 X 那个 CDP Chrome (设 BB_BROWSER_CDP_URL), 在里面**再开一个标签登小红书**即可
       - 或让 bb-browser 自管 Chrome, `bb-browser open https://www.xiaohongshu.com` 扫码登录一次

bb-browser adapter (只读):
    xiaohongshu/search  <keyword> [--sort general|latest|likes|comments|collects]
        → {result:{keyword, count, notes:[{note_id, xsec_token, title, url, author, likes, time}]}}
    xiaohongshu/note    <note_url>   → {result:{..., desc(正文), tags, interactInfo...}}
    xiaohongshu/comments<note_url>   → {result:{comments:[{author, content, likes, ...}]}}
    注: note/comments 需要 xsec_token, 直接把 search 给的完整 url (内含 token) 当参数传即可。

策略 (沿用旧源): 搜索便宜→全关键词广撒网去重; 笔记正文/评论只在详情接口, 开详情页慢,
    故按点赞降序只精读 top max_enrich 篇, 尾部仅保留本身有标题的搜索结果。

降级: bb-browser 没装 / 没登录 / 浏览器没就绪 → 跳过 (返回已拿到的, 不报错不拖垮 pipeline)。
"""

import json
import logging
import os
import re
import shutil
import subprocess
import time
from typing import Optional

from ..core.source import ProductSource
from ..core.product import Product

logger = logging.getLogger("product_hunter.source.xhs")

DEFAULT_KEYWORDS = [
    "AI 产品", "AI 工具", "开源 AI", "AI Agent", "大模型应用",
    "AI 神器", "GPT 应用", "AI 绘画工具", "AI 编程",
    # indie / 个人开发者向 (补召回)
    "独立开发 AI", "个人开发者 AI", "做了个 AI", "AI 副业", "indie AI",
    "AI 小工具", "AI 插件",
]


def _coerce_count(raw) -> int:
    """小红书计数可能是 '764' / '1.2万' / '1万+' / '' / 数字。统一成 int。"""
    if isinstance(raw, (int, float)):
        return int(raw)
    s = str(raw or "").strip()
    if not s:
        return 0
    s = s.replace("+", "").replace(",", "")
    try:
        if "万" in s:
            return int(float(s.replace("万", "")) * 10000)
        if s[-1] in ("k", "K"):
            return int(float(s[:-1]) * 1000)
        return int(float(s))
    except (ValueError, IndexError):
        return 0


class XiaohongshuBrowserSource(ProductSource):
    name = "xiaohongshu"

    def __init__(self, keywords: Optional[list[str]] = None,
                 sort: str = "general",
                 max_per_keyword: int = 10,
                 enrich_detail: bool = True,
                 max_enrich: int = 8,
                 enrich_comments: bool = True,
                 max_comments: int = 8,
                 cmd: Optional[str] = None,
                 cdp_url: Optional[str] = None,
                 search_timeout_s: float = 60.0,
                 detail_timeout_s: float = 90.0,
                 sleep_between_s: float = 0.5,
                 **_legacy):  # 吞掉旧的 endpoint=/cli_path= 等已弃用参数, 不报错
        if keywords is None:
            raw = os.getenv("XHS_SEARCH_KEYWORDS", "")
            keywords = [k.strip() for k in raw.split(",") if k.strip()]
        self.keywords = keywords or DEFAULT_KEYWORDS
        self.sort = sort if sort in ("general", "latest", "likes", "comments", "collects") else "general"
        self.max_per_keyword = max_per_keyword
        self.enrich_detail = enrich_detail
        self.max_enrich = max_enrich
        self.enrich_comments = enrich_comments
        self.max_comments = max_comments
        self.cmd = cmd or os.getenv("BB_BROWSER_CMD") or "bb-browser"
        self.cdp_url = cdp_url or os.getenv("BB_BROWSER_CDP_URL") or ""
        self.search_timeout_s = search_timeout_s
        self.detail_timeout_s = detail_timeout_s
        self.sleep_between_s = sleep_between_s

    # ---------- bb-browser 调用 ----------

    def _resolve_cmd(self) -> str:
        """把 bb-browser 解析成可执行路径 (Windows 上 npm 装的是 .CMD, subprocess 裸名找不到)。"""
        return shutil.which(self.cmd) or self.cmd

    def _run_bb(self, adapter: str, positional: list[str], timeout: float) -> Optional[dict]:
        """调一个 bb-browser adapter。

        返回:
            dict  — 成功已拆 {"result": ...} 信封后的 payload, 或 {"error":..., "hint":...}
            None  — 致命 (没装/没登录/浏览器没就绪), 上层应停止并跳过整个源
        """
        args = [self._resolve_cmd(), "site", adapter, *positional, "--json"]
        env = dict(os.environ)
        if self.cdp_url:
            env["BB_BROWSER_CDP_URL"] = self.cdp_url
        try:
            # errors="replace": Windows 上 bb-browser 偶尔往 stdout/stderr 写本地编码(cp936)
            # 的日志, 裸 utf-8 解码会让 subprocess reader 线程崩 (UnicodeDecodeError) → 拿到空
            # 输出。replace 把坏字节换成 �, JSON 主体仍可正常解析。
            r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=timeout, env=env)
        except FileNotFoundError:
            logger.warning(f"找不到 bb-browser 命令 ({self.cmd}); 装一下: npm i -g bb-browser")
            return None
        except subprocess.TimeoutExpired:
            logger.error(f"xhs {adapter} 超时 ({timeout}s): {positional[:1]}")
            return {"error": {"message": "timeout"}}
        except Exception as e:
            logger.error(f"xhs {adapter} 调用失败: {type(e).__name__}: {e}")
            return {"error": {"message": f"{type(e).__name__}: {e}"}}

        data = self._parse_json(r.stdout)
        if not isinstance(data, dict):
            logger.error(f"xhs {adapter} 无 JSON 输出: {(r.stderr or r.stdout or '').strip()[:160]}")
            return {"error": {"message": "no json"}}
        if "error" in data:
            msg = str((data.get("error") or {}).get("message") or data.get("error"))
            hint = str(data.get("hint") or "")
            low = (msg + " " + hint).lower()
            # 对所有关键词都一样的致命错误 (没就绪 / 没登录) → 停, 别白搜一圈。
            fatal = ("no page target" in low or "not connected" in low or "daemon" in low
                     or "did not start" in low or "cannot find a chromium" in low
                     or "log in" in low or "登录" in (msg + hint) or "未登录" in (msg + hint)
                     or "unauthorized" in low)
            if fatal:
                logger.warning(f"小红书 (bb-browser) 不可用或未登录: {msg} {hint}".strip())
                return None
            # 非致命 (单篇笔记没了/受限) → 当空结果。
            return {"error": {"message": msg}, "hint": hint}
        # bb-browser --json 把成功结果包在 {"result": {...}} 里。
        return data.get("result") if isinstance(data.get("result"), dict) else data

    @staticmethod
    def _parse_json(stdout: str) -> Optional[dict]:
        s = (stdout or "").strip()
        if not s:
            return None
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            i = s.find("{")
            if i < 0:
                return None
            try:
                return json.loads(s[i:])
            except json.JSONDecodeError:
                return None

    # ---------- 数据访问 ----------

    def _search(self, keyword: str) -> Optional[list[dict]]:
        """搜一个词。返回 notes 列表; None 表示致命 (没装/没登录), [] 表示这个词没结果。"""
        payload = self._run_bb("xiaohongshu/search",
                               [keyword, "--sort", self.sort], self.search_timeout_s)
        if payload is None:
            return None
        if "error" in payload:
            logger.error(f"xhs search '{keyword}' 报错: {payload.get('error')}")
            return []
        notes = payload.get("notes")
        if not isinstance(notes, list):
            return []
        return notes[: self.max_per_keyword]

    def _note_detail(self, note_url: str) -> Optional[dict]:
        """拉笔记正文。返回 note payload 或 None。"""
        if not note_url:
            return None
        payload = self._run_bb("xiaohongshu/note", [note_url], self.detail_timeout_s)
        if not isinstance(payload, dict) or "error" in payload:
            return None
        return payload

    def _note_comments(self, note_url: str) -> list[dict]:
        """拉笔记评论列表 (失败返回 [])。"""
        if not note_url:
            return []
        payload = self._run_bb("xiaohongshu/comments", [note_url], self.detail_timeout_s)
        if not isinstance(payload, dict) or "error" in payload:
            return []
        comments = payload.get("comments")
        return comments if isinstance(comments, list) else []

    # ---------- 主流程 ----------

    def fetch(self) -> list[Product]:
        # 1) 广撒网: 搜所有关键词, 收集去重后的候选 (便宜)。
        candidates: list[tuple[dict, str]] = []
        seen: set[str] = set()
        login_warned = False
        for i, kw in enumerate(self.keywords):
            if i > 0 and self.sleep_between_s:
                time.sleep(self.sleep_between_s)
            notes = self._search(kw)
            if notes is None:  # 致命 — 不必再试其余关键词
                if not login_warned:
                    logger.warning("小红书 (bb-browser) 不可用或未登录, 跳过小红书源。")
                    login_warned = True
                return []
            for note in notes:
                nid = str(note.get("note_id") or "")
                if not nid or nid in seen:
                    continue
                seen.add(nid)
                candidates.append((note, kw))

        # 2) 按点赞降序, 只对最靠前的 max_enrich 篇拉正文 (+评论)。
        candidates.sort(key=lambda nk: _coerce_count(nk[0].get("likes")), reverse=True)

        out: list[Product] = []
        enriched_n = 0
        for note, kw in candidates:
            detail = None
            comments: list[dict] = []
            want_detail = self.enrich_detail and enriched_n < self.max_enrich
            if want_detail:
                detail = self._note_detail(note.get("url") or "")
                if detail is not None:
                    enriched_n += 1
                    if self.enrich_comments:
                        comments = self._note_comments(note.get("url") or "")
                if self.sleep_between_s:
                    time.sleep(self.sleep_between_s)
            else:
                # 尾部不精读: 只保留搜索结果里本身就有标题的 (空标题没内容, 白烧 token)。
                if not str(note.get("title") or "").strip():
                    continue
            try:
                out.append(self._build(note, detail, comments, kw))
            except Exception as e:
                logger.warning(f"xhs parse failed for {note.get('note_id')}: {e}")
                continue
        logger.info(f"xhs: {len(candidates)} unique notes searched, "
                    f"{enriched_n} deep-read (body), {len(out)} kept")
        return out

    # ---------- 解析 ----------

    def _format_comments(self, comments: list[dict]) -> str:
        """按点赞数取 top N 评论正文, 拼成给 LLM 的文本。"""
        ranked = sorted(comments, key=lambda c: _coerce_count(c.get("likes")), reverse=True)
        lines = []
        for c in ranked[: self.max_comments]:
            content = str(c.get("content") or "").strip()
            if not content:
                continue
            likes = _coerce_count(c.get("likes"))
            lines.append(f"- ({likes}赞) {content[:160]}")
        return "\n".join(lines)

    def _build(self, note: dict, detail: Optional[dict],
               comments: list[dict], keyword: str) -> Product:
        nid = str(note.get("note_id") or "")
        detail = detail or {}
        # 优先用 detail (有正文), 没有就退回搜索列表字段。
        title = str(detail.get("title") or note.get("title") or "").strip() or "(无标题)"
        desc = str(detail.get("desc") or "").strip()
        liked = _coerce_count(detail.get("likes") if detail else note.get("likes"))
        comment_count = _coerce_count(detail.get("comments"))
        author = str(detail.get("author") or note.get("author") or "").strip()
        url = str(note.get("url") or detail.get("url")
                  or f"https://www.xiaohongshu.com/explore/{nid}")

        full_text = (title + "\n" + desc).strip()
        comment_text = self._format_comments(comments)
        if comment_text:
            full_text += "\n\n【热门评论】\n" + comment_text

        return Product(
            source="xiaohongshu",
            item_id=f"xiaohongshu:{nid}",
            name=title[:80],
            title=title[:200],
            url=url,
            description=full_text[:2200],
            score=liked,
            comments=comment_count,
            author=author,
            tags=[keyword],
            raw={"keyword": keyword, "note_id": nid,
                 "xsec_token": note.get("xsec_token") or "",
                 "ip": detail.get("ip_location", ""),
                 "has_detail": bool(detail),
                 "n_comments_used": comment_text.count("\n- ") + (1 if comment_text else 0)},
        )

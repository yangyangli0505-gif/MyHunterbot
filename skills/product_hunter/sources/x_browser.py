"""
X (Twitter) Source — 通过 bb-browser 用**真实登录态浏览器**按关键词搜推文。

为什么不再走 RSSHub/Nitter:
    X 砍了免费搜索接口, RSSHub 的 /twitter/keyword 依赖内置 GraphQL queryId, X 一轮换就 404,
    且只能按账号订阅、没法按关键词发现 indie 开发者。bb-browser 换了个思路:
        在你**已登录 x.com 的真实 Chrome** 标签里跑 JS, 调页面自己的 webpack 模块拿
        SearchTimeline queryId, 用你的 cookie 直接 fetch X 的私有搜索 API。
    queryId 动态解析, X 改版自适应; 是你本人发的请求, 基本无风控。

依赖:
    1. 装 bb-browser:        npm i -g bb-browser   (本机一次)
    2. 一个登录了 x.com 的 Chrome:
       - 默认让 bb-browser 自管 Chrome: 先 `bb-browser open https://x.com` 登录一次 (持久 profile)
       - 或复用已有 CDP Chrome: 设 BB_BROWSER_CDP_URL=http://127.0.0.1:9222 (该 profile 须已登录 X)

配置 (env, 都可选):
    X_SEARCH_KEYWORDS   逗号分隔的搜索词; 不设用 DEFAULT_KEYWORDS
    BB_BROWSER_CMD      bb-browser 可执行名/路径 (默认 "bb-browser")
    BB_BROWSER_CDP_URL  要 attach 的 Chrome CDP 地址 (不设则 bb-browser 自管)

降级: bb-browser 没装 / 没登录 / 某个词搜失败 → 跳过 (返回已拿到的, 不报错不影响其他源)。
"""

import json
import logging
import os
import re
import shutil
import subprocess
from typing import Optional

from ..core.source import ProductSource
from ..core.product import Product

logger = logging.getLogger("product_hunter.source.x")

_GITHUB_RE = re.compile(r"https?://github\.com/[\w.\-]+/[\w.\-]+", re.I)

# 面向"发现个人开发者的有趣 AI 产品", 偏 indie / showcase 语气的搜索词。
DEFAULT_KEYWORDS = [
    "built an AI",
    "I built with AI",
    "open source AI tool",
    "AI agent",
    "shipped an AI",
    "indie AI app",
    "made an AI",
    "AI side project",
]


class XBrowserSource(ProductSource):
    name = "x"

    def __init__(self, keywords: Optional[list[str]] = None, count: int = 20,
                 result_type: str = "latest", cmd: Optional[str] = None,
                 cdp_url: Optional[str] = None, timeout_s: float = 90.0,
                 sleep_between_s: float = 0.5, **_legacy):
        """
        Args:
            keywords:    搜索词列表; None 时读 env X_SEARCH_KEYWORDS, 再退 DEFAULT_KEYWORDS
            count:       每个词取多少条 (bb-browser 上限 50)
            result_type: "latest" (最新) 或 "top" (热门)
            cmd:         bb-browser 命令; None 读 env BB_BROWSER_CMD, 再退 "bb-browser"
            cdp_url:     attach 的 Chrome CDP; None 读 env BB_BROWSER_CDP_URL (不设则 bb 自管)
            timeout_s:   每次搜索子进程超时
        """
        if keywords is None:
            raw = os.getenv("X_SEARCH_KEYWORDS", "")
            keywords = [k.strip() for k in raw.split(",") if k.strip()]
        self.keywords = keywords or DEFAULT_KEYWORDS
        self.count = min(int(count), 50)
        self.result_type = result_type if result_type in ("latest", "top") else "latest"
        self.cmd = cmd or os.getenv("BB_BROWSER_CMD") or "bb-browser"
        self.cdp_url = cdp_url or os.getenv("BB_BROWSER_CDP_URL") or ""
        self.timeout_s = timeout_s
        self.sleep_between_s = sleep_between_s

    def fetch(self) -> list[Product]:
        out: list[Product] = []
        seen: set[str] = set()
        login_warned = False
        for kw in self.keywords:
            tweets = self._search(kw)
            if tweets is None:  # 致命 (没装/没登录) — 不必再试其余关键词
                if not login_warned:
                    logger.warning("X (bb-browser) 不可用或未登录 x.com, 跳过 X 源。")
                    login_warned = True
                break
            for tw in tweets:
                tid = str(tw.get("id") or "")
                if not tid or tid in seen:
                    continue
                seen.add(tid)
                out.append(self._build(tw))
            if self.sleep_between_s:
                import time
                time.sleep(self.sleep_between_s)
        logger.info(f"X: fetched {len(out)} tweets from {len(self.keywords)} keyword searches")
        return out

    def _resolve_cmd(self) -> str:
        """把 bb-browser 解析成可执行路径。

        Windows 上 npm 装的是 bb-browser.CMD; Python 的 subprocess(不走 shell)对裸名
        不做 PATHEXT 解析会 FileNotFoundError, 而 shutil.which 会找到 .CMD/.exe 全路径,
        subprocess 拿全路径就能跑。找不到时退回裸名 (让上层走 FileNotFoundError 优雅跳过)。
        """
        return shutil.which(self.cmd) or self.cmd

    def _search(self, keyword: str) -> Optional[list[dict]]:
        """搜一个词。返回推文列表; None 表示致命错误 (没装/没登录), [] 表示这个词没结果。"""
        args = [self._resolve_cmd(), "site", "twitter/search", keyword,
                "--count", str(self.count), "--type", self.result_type, "--json"]
        env = dict(os.environ)
        if self.cdp_url:
            env["BB_BROWSER_CDP_URL"] = self.cdp_url
        try:
            # errors="replace": Windows 上 bb-browser 偶尔写本地编码(cp936)日志到流里,
            # 裸 utf-8 解码会让 subprocess reader 线程崩 → 空输出。replace 保住 JSON 主体。
            r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=self.timeout_s, env=env)
        except FileNotFoundError:
            logger.warning(f"找不到 bb-browser 命令 ({self.cmd}); 装一下: npm i -g bb-browser")
            return None
        except subprocess.TimeoutExpired:
            logger.error(f"X 搜索超时 ({self.timeout_s}s): '{keyword}'")
            return []
        except Exception as e:
            logger.error(f"X 搜索调用失败 '{keyword}': {type(e).__name__}: {e}")
            return []

        data = self._parse_json(r.stdout)
        if not isinstance(data, dict):
            logger.error(f"X 搜索 '{keyword}' 无 JSON 输出: {(r.stderr or r.stdout or '').strip()[:160]}")
            return []
        if "error" in data:
            msg = str((data.get("error") or {}).get("message") or data.get("error"))
            hint = str(data.get("hint") or "")
            low = (msg + " " + hint).lower()
            # 致命错误 (没登录 / 浏览器没就绪) 对所有关键词都一样, 直接停, 别白搜一圈。
            fatal = ("ct0" in msg or "log in" in low or "no page target" in low
                     or "not connected" in low or "daemon" in low or "did not start" in low)
            if fatal:
                logger.warning(f"X (bb-browser) 不可用: {msg} {hint}".strip())
                return None
            logger.error(f"X 搜索 '{keyword}' 报错: {msg} {hint}")
            return []
        # bb-browser --json 把成功结果包在 {"result": {...}} 里; 错误才是顶层 {"error":...}。
        payload = data.get("result") if isinstance(data.get("result"), dict) else data
        tweets = payload.get("tweets")
        return tweets if isinstance(tweets, list) else []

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

    def _build(self, tw: dict) -> Product:
        text = str(tw.get("text") or "").strip()
        author = str(tw.get("author") or "")
        tid = str(tw.get("id") or "")
        url = str(tw.get("url") or (f"https://x.com/{author or '_'}/status/{tid}"))
        m = _GITHUB_RE.search(text)
        repo = m.group(0) if m else ""
        try:
            likes = int(tw.get("likes") or 0)
        except (TypeError, ValueError):
            likes = 0
        return Product(
            source="x",
            item_id=f"x:{tid}",
            name=text[:80] or (author and f"@{author}") or "tweet",
            title=(f"@{author}: " + text)[:200] if author else text[:200],
            url=url,
            description=text[:1500],
            is_open_source=bool(repo),
            repo_url=repo,
            score=likes,
            author=author,
            raw={"id": tid, "retweets": tw.get("retweets"), "created_at": tw.get("created_at"),
                 "name": tw.get("name")},
        )

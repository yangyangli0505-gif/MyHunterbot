"""
daily_run.py — 无人值守每日运行入口 (定时任务调这个, 不直接调 hunt.py)。

"定时跑怎么在 Telegram 里反馈" 的完整答案 (异步闭环, 三条消息流):
    1. 正常产出: hunt 跑完, push.py 推的产品消息**本身**就是成功信号 (带 👍/👎 按钮)。
    2. 故障告警: 本脚本把整个 run 包在 try/except 里, hunt 崩了/超时/退出码非零,
       就直接发一条 "❌ 今日 hunt 失败: <错误摘要>" 到同一个 Telegram。
       "沉默即故障" 变成 "故障会说话" —— 你不用每天去确认它还活着。
    3. 反馈回收: 你在任意时刻点的 👍/👎 存在 Telegram 服务器侧,
       **下一次**定时运行开局由 feedback.py 拉走入库 (本脚本第一步)。
       所以反馈生效有最多一天的延迟 —— 这是轮询架构的固有取舍, 单用户场景够用;
       要实时就得上 webhook (需要公网端点, 不值得)。

每次运行的顺序:
    feedback.py 收反馈 → hunt.py 跑主任务 (子进程, 崩溃隔离) → 失败则告警

用法:
    python daily_run.py                          # 用默认指令
    python daily_run.py --instruction "..."      # 自定义指令
    python daily_run.py --notify-success         # 成功也发一条简报 (默认只报故障)
    python daily_run.py --timeout 1800           # 单次 run 上限秒数 (默认 30 分钟)

定时配置:
    WSL cron (每天 9 点):
        crontab -e 加一行:
        0 9 * * * cd /path/to/hunter && .venv_win/Scripts/python.exe daily_run.py >> .logs/daily.log 2>&1
        (WSL 下 cron 服务要先 sudo service cron start; 想开机自启见 wsl.conf boot.command)
    Windows 任务计划程序 (更稳, 推荐):
        schtasks /Create /TN "hunter_daily" /SC DAILY /ST 09:00 ^
          /TR "C:\\path\\to\\hunter\\.venv_win\\Scripts\\python.exe C:\\path\\to\\hunter\\daily_run.py"
"""

import argparse
import os
import subprocess
import sys
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_INSTRUCTION = "帮我找 5 个最近最有趣的 AI 产品推到 Telegram, 优先新货, 宁缺毋滥。"


def _bootstrap_env() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except ImportError:
        pass


def send_alert(text: str) -> bool:
    """直发一条纯文本 Telegram 消息 (告警通道, 不走产品格式化, 带重试)。"""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_USER_ID", "").strip()
    if not token or not chat:
        print("[alert] Telegram 未配置, 告警只能打到日志:", text, file=sys.stderr)
        return False
    import httpx
    sys.path.insert(0, str(ROOT))
    from llm_client import call_with_retry
    try:
        def _post():
            r = httpx.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat, "text": text[:3900]},
                timeout=30.0,
            )
            if r.status_code in (429, 500, 502, 503, 504):
                e = RuntimeError(f"http {r.status_code}")
                e.status_code = r.status_code
                raise e
            return r
        return bool(call_with_retry(_post, label="telegram.alert",
                                    max_attempts=3).json().get("ok"))
    except Exception as e:
        print(f"[alert] 告警发送失败: {e}", file=sys.stderr)
        return False


def run_step(cmd: list[str], timeout: int) -> tuple[int, str]:
    """跑一个子进程步骤, 返回 (exit_code, 输出尾部)。子进程崩溃不连累本脚本。"""
    try:
        p = subprocess.run(cmd, cwd=str(ROOT), capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=timeout)
        tail = ((p.stdout or "") + "\n" + (p.stderr or ""))[-1500:]
        return p.returncode, tail
    except subprocess.TimeoutExpired:
        return -1, f"timeout after {timeout}s"


def main() -> int:
    ap = argparse.ArgumentParser(description="无人值守每日运行")
    ap.add_argument("--instruction", default=DEFAULT_INSTRUCTION)
    ap.add_argument("--notify-success", action="store_true")
    ap.add_argument("--timeout", type=int, default=1800)
    args = ap.parse_args()

    _bootstrap_env()
    py = sys.executable
    today = datetime.now().strftime("%Y-%m-%d %H:%M")

    # ---- 步骤 1: 收反馈 (失败不致命, 记录后继续) ----
    code, out = run_step(
        [py, "skills/product_hunter/scripts/feedback.py"], timeout=120)
    if code != 0:
        print(f"[daily] feedback 收集失败 (继续主任务): {out}", file=sys.stderr)

    # ---- 步骤 2: 主任务 ----
    code, out = run_step([py, "hunt.py", args.instruction], timeout=args.timeout)

    if code != 0:
        send_alert(f"❌ {today} 每日 hunt 失败 (exit={code})\n"
                   f"最后输出:\n{out[-1200:]}")
        return 1

    if args.notify_success:
        send_alert(f"✅ {today} 每日 hunt 完成。")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        # 最外层兜底: 连 main 自己都崩了也要发出告警
        send_alert("❌ daily_run.py 自身异常:\n" + traceback.format_exc()[-1200:])
        raise

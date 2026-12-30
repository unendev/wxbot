# -*- coding: utf-8 -*-
"""
微信 AI 智能全能助手 (SQLCipher 只读数据库 + DPI 自适应坐标发送引擎)
架构特性：
1. 零 UIA / 零讲述人 / 零微信内存写入：收消息直读本地 SQLCipher 4 快照（含实时 -wal），
   兼容微信 4.1 / 4.2.0.53 及后续自动更新，不受窗口重叠与无障碍封锁影响；
2. Per-Monitor V2 DPI 自适应底部输入框定位：每次发消息实时查询 GetWindowRect 与
   GetDpiForWindow，完全免疫 RDP 重连 / disconnect_rdp.bat 分辨率与缩放切换；
3. 精准群聊与私聊策略：私聊白名单免 @ 直聊，群聊基于 <atuserlist> + 别名精准唤醒；
4. 拟人化打字时延 + 纯 Win32 SendInput 发送 + UTF-8 滚动日志落盘。
"""
import ctypes
import logging
import os
import random
import re
import sys
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# =========================================================
# 1. DPI 感知、控制台编码与 UTF-8 滚动日志初始化
# =========================================================
if sys.platform == "win32":
    try:
        # Per-Monitor V2 DPI Awareness (-4): 确保 GetWindowRect 与鼠标物理坐标 100% 一致
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    try:
        ctypes.windll.kernel32.SetConsoleCP(65001)
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
    except Exception:
        pass

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

_log_handlers = [logging.StreamHandler(sys.stdout)]
try:
    _log_handlers.append(
        RotatingFileHandler(
            Path(__file__).parent / "wxbot.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=2,
            encoding="utf-8",
        )
    )
except Exception:
    pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=_log_handlers,
)
logger = logging.getLogger("wxbot")

import win32api
import win32clipboard
import win32con
import win32gui

import memory_store
import priceai_monitor
from llm_service import (
    MEME_TAG_RE,
    call_llm,
    get_deepseek_balance,
    mark_meme_sent,
    maybe_proactive_reply,
    record_observer_message,
    rename_chat_session,
    resolve_meme_filename,
)
from wx_db_reader import InboundMessage, WeChatDBReader

# =========================================================
# 2. 配置区：私聊白名单与机器人外号
# =========================================================
PRIVATE_TARGETS = ["bot", "渥奇", "活出自己"]

BOT_ALIASES = [
    a.strip() for a in os.getenv(
        "BOT_ALIASES",
        "bot,Bot,BOT,小丑,大丑,中丑,AI,机器人"
    ).split(",") if a.strip()
]

# 禁用 Windows 控制台快速编辑模式 (防止鼠标误点黑框导致进程被系统暂停)
try:
    kernel32 = ctypes.windll.kernel32
    h_stdin = kernel32.GetStdHandle(-10)
    mode = ctypes.c_uint32()
    if kernel32.GetConsoleMode(h_stdin, ctypes.byref(mode)):
        ENABLE_QUICK_EDIT_MODE = 0x0040
        ENABLE_EXTENDED_FLAGS = 0x0080
        new_mode = (mode.value & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS
        kernel32.SetConsoleMode(h_stdin, new_mode)
except Exception:
    pass

APP_AUXILIARY_TITLES = {"微信", "WeChat", "Weixin", "腾讯微信", "Tencent WeChat"}
IGNORED_WINDOW_KEYWORDS = ("图片查看", "视频播放", "截屏", "设置", "意见反馈", "关于微信", "订阅号", "视频号")

BALANCE_ALERT_THRESHOLD = float(os.getenv("DEEPSEEK_BALANCE_ALERT_THRESHOLD", "5.0"))
BALANCE_CHECK_INTERVAL = int(os.getenv("DEEPSEEK_BALANCE_CHECK_INTERVAL", "3600"))
BALANCE_ALERT_COOLDOWN = int(os.getenv("DEEPSEEK_BALANCE_ALERT_COOLDOWN", "43200"))
BALANCE_ALERT_TARGET = os.getenv("DEEPSEEK_BALANCE_ALERT_TARGET", "渥奇").strip() or "渥奇"
PRICEAI_CHECK_INTERVAL = priceai_monitor.POLL_INTERVAL_SECONDS
PRICEAI_ALERT_TARGET = os.getenv("PRICEAI_PUSH_TARGET", BALANCE_ALERT_TARGET).strip() or BALANCE_ALERT_TARGET

# =========================================================
# 3. 纯 Win32 输入与剪贴板原语 (零 UIA / 零 COM 依赖)
# =========================================================
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
VK_CONTROL = 0x11
VK_V = 0x56
VK_RETURN = 0x0D


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("_pad", ctypes.c_ubyte * 32)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("union", _INPUT_UNION)]


def _send_vk_combo(vks_down: List[int], vks_up: List[int]):
    events = []
    for vk in vks_down:
        inp = INPUT(type=INPUT_KEYBOARD)
        inp.union.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=0, time=0, dwExtraInfo=0)
        events.append(inp)
    for vk in vks_up:
        inp = INPUT(type=INPUT_KEYBOARD)
        inp.union.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)
        events.append(inp)
    arr = (INPUT * len(events))(*events)
    ctypes.windll.user32.SendInput(len(events), ctypes.byref(arr), ctypes.sizeof(INPUT))


def set_clipboard_text(text: str) -> bool:
    for _ in range(5):
        try:
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
            finally:
                win32clipboard.CloseClipboard()
            return True
        except Exception:
            time.sleep(0.05)
    return False


def set_clipboard_image(img_path: Path) -> bool:
    try:
        import io
        from PIL import Image
        with Image.open(img_path) as im:
            buf = io.BytesIO()
            im.convert("RGB").save(buf, format="BMP")
            dib_data = buf.getvalue()[14:]
    except Exception as e:
        logger.warning("Failed to prepare DIB for %s: %s", img_path, e)
        return False

    for _ in range(5):
        try:
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32con.CF_DIB, dib_data)
            finally:
                win32clipboard.CloseClipboard()
            return True
        except Exception:
            time.sleep(0.05)
    return False


def get_window_dpi_scale(hwnd: int) -> float:
    try:
        dpi = ctypes.windll.user32.GetDpiForWindow(hwnd)
        if dpi and dpi > 0:
            return float(dpi) / 96.0
    except Exception:
        pass
    return 1.0


def bring_window_to_front(hwnd: int):
    """强力将目标微信窗口置顶并获取焦点 (穿透 Windows SetForegroundWindow 锁定)"""
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        else:
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)

        # 轻触 Alt 键绕过 Windows 前台焦点锁
        ctypes.windll.user32.keybd_event(0x12, 0, 0, 0)
        ctypes.windll.user32.keybd_event(0x12, 0, 2, 0)

        win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0,
                              win32con.SWP_NOMOVE | win32con.SWP_NOSIZE)
        win32gui.SetWindowPos(hwnd, win32con.HWND_NOTOPMOST, 0, 0, 0, 0,
                              win32con.SWP_NOMOVE | win32con.SWP_NOSIZE)
        win32gui.BringWindowToTop(hwnd)
        win32gui.SetForegroundWindow(hwnd)
    except Exception as e:
        logger.debug("bring_window_to_front fallback (%s)", e)


def scan_standalone_chat_windows() -> Dict[str, int]:
    """扫描所有已独立弹出的微信聊天窗口，返回 {normalized_title: hwnd}"""
    windows: Dict[str, int] = {}

    def enum_cb(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd).strip()
        if not title or title in APP_AUXILIARY_TITLES:
            return True
        if any(k in title for k in IGNORED_WINDOW_KEYWORDS):
            return True
        cls = win32gui.GetClassName(hwnd)
        if not any(tag in cls for tag in ("Qt", "WeChat", "ChatWnd")):
            return True
        try:
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            if (r - l) > 200 and (b - t) > 200:
                windows[title] = hwnd
                stripped = re.sub(r"\s*\(\d+\)$", "", title).strip()
                if stripped and stripped not in windows:
                    windows[stripped] = hwnd
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(enum_cb, None)
    except Exception:
        pass
    return windows


def find_chat_hwnd(candidate_names: List[str], fallback_hwnd: Optional[int] = None) -> Optional[Tuple[int, str]]:
    windows = scan_standalone_chat_windows()
    for name in candidate_names:
        if not name:
            continue
        if name in windows:
            return windows[name], name
        stripped = re.sub(r"\s*\(\d+\)$", "", name).strip()
        if stripped in windows:
            return windows[stripped], stripped
    # 兜底1：若未命名群成员较多导致窗口标题被微信截断（如 "A、B、C..."），按成员集合前缀/子集匹配
    for name in candidate_names:
        if "、" not in name:
            continue
        cand_parts = set(p.strip() for p in name.split("、") if p.strip())
        if len(cand_parts) < 2:
            continue
        for win_title, hwnd in windows.items():
            if "、" not in win_title:
                continue
            clean_win = re.sub(r"\.\.\.$|…$", "", win_title).strip()
            win_parts = [p.strip() for p in clean_win.split("、") if p.strip()]
            if len(win_parts) >= 2 and set(win_parts).issubset(cand_parts):
                return hwnd, win_title
    # 兜底2：微信桌面端改群名后已打开的独立窗口标题不会立即刷新，直接复用之前绑定的有效 HWND
    if fallback_hwnd:
        for win_title, hwnd in windows.items():
            if hwnd == fallback_hwnd:
                return hwnd, win_title
    return None


def _split_long_reply(text: str, max_chunk: int = 160) -> List[str]:
    """将超长回复按段落/句末自然拆分为多条短消息，避免整段粘贴超长文本"""
    t = (text or "").strip()
    if len(t) <= max_chunk:
        return [t] if t else []

    chunks: List[str] = []
    cur = ""
    # 优先按换行和句末标点切分
    segments = re.split(r"(\n+|[。！？!?])", t)
    units = []
    for i in range(0, len(segments), 2):
        part = segments[i]
        sep = segments[i + 1] if i + 1 < len(segments) else ""
        piece = (part + sep).strip()
        if piece:
            units.append(piece)

    for u in units:
        if len(cur) + len(u) + 1 <= max_chunk:
            cur = f"{cur}\n{u}".strip() if cur else u
        else:
            if cur:
                chunks.append(cur)
            if len(u) <= max_chunk:
                cur = u
            else:
                for idx in range(0, len(u), max_chunk):
                    sub = u[idx:idx + max_chunk]
                    if idx + max_chunk < len(u):
                        chunks.append(sub)
                    else:
                        cur = sub
    if cur:
        chunks.append(cur)
    return chunks or [t]


def _focus_input_and_paste(hwnd: int, chat_name: str, paste_fn, log_label: str) -> bool:
    if not win32gui.IsWindow(hwnd):
        logger.warning("[%s] Target window HWND=%d no longer exists", chat_name, hwnd)
        return False

    bring_window_to_front(hwnd)
    time.sleep(0.12)

    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    width = right - left
    height = bottom - top
    if width < 180 or height < 180:
        logger.warning("[%s] Window rect abnormal (%dx%d), aborting send", chat_name, width, height)
        return False

    dpi_scale = get_window_dpi_scale(hwnd)
    bottom_offset = max(48, min(int(72 * dpi_scale), int(height * 0.16)))
    click_x = left + width // 2
    click_y = bottom - bottom_offset

    win32api.SetCursorPos((click_x, click_y))
    time.sleep(0.03)
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
    time.sleep(0.08)

    if not paste_fn():
        return False
    time.sleep(0.12)

    _send_vk_combo([VK_CONTROL, VK_V], [VK_V, VK_CONTROL])
    time.sleep(0.22)
    _send_vk_combo([VK_RETURN], [VK_RETURN])
    time.sleep(0.10)

    logger.info(
        "[%s] %s dispatched (HWND=%d, rect=%dx%d, dpi=%.2f)",
        chat_name, log_label, hwnd, width, height, dpi_scale
    )
    return True


def _paste_and_send_once(hwnd: int, chat_name: str, chunk: str, send_lock=None) -> bool:
    if send_lock:
        with send_lock:
            return _focus_input_and_paste(
                hwnd, chat_name, lambda: set_clipboard_text(chunk), f"Reply (len={len(chunk)})"
            )
    return _focus_input_and_paste(
        hwnd, chat_name, lambda: set_clipboard_text(chunk), f"Reply (len={len(chunk)})"
    )


def _paste_meme_once(hwnd: int, chat_name: str, meme_path: Path, send_lock=None) -> bool:
    if send_lock:
        with send_lock:
            return _focus_input_and_paste(
                hwnd, chat_name, lambda: set_clipboard_image(meme_path), f"Meme ({meme_path.name})"
            )
    return _focus_input_and_paste(
        hwnd, chat_name, lambda: set_clipboard_image(meme_path), f"Meme ({meme_path.name})"
    )


def send_text_reply_to_hwnd(hwnd: int, chat_name: str, reply_text: str, llm_elapsed: float = 0.0, send_lock=None) -> bool:
    """DPI 自适应底部输入框点击 + 人类极限节奏分段发送（仅在真正聚焦粘贴的瞬间持锁，休眠不阻塞其他会话）"""
    try:
        chunks = _split_long_reply(reply_text, max_chunk=160)
        if not chunks:
            return False

        hour = datetime.now().hour
        night_extra = random.uniform(1.5, 4.0) if (1 <= hour < 7) else 0.0

        for idx, chunk in enumerate(chunks):
            n_chars = len(chunk)
            if idx == 0:
                if n_chars <= 30:
                    delay = random.uniform(0.35, 0.70) + night_extra
                else:
                    delay = min(0.5 + (n_chars - 30) * random.uniform(0.045, 0.065), 8.5) + night_extra
                delay = max(0.35, delay - max(0.0, llm_elapsed))
            else:
                delay = min(1.5 + n_chars * random.uniform(0.030, 0.045), 6.5)

            logger.info("[%s] Pacing delay: %.2fs (part %d/%d, len=%d)", chat_name, delay, idx + 1, len(chunks), n_chars)
            time.sleep(delay)

            if not _paste_and_send_once(hwnd, chat_name, chunk, send_lock=send_lock):
                return False

        return True
    except Exception as e:
        logger.error("[%s] Failed to send reply text: %s", chat_name, e)
        return False


# =========================================================
# 4. 消息路由、@ 判定与主调度循环
# =========================================================
def is_private_whitelisted(candidate_names: List[str]) -> bool:
    return any(name in PRIVATE_TARGETS for name in candidate_names)


def check_text_at_bot(text: str) -> bool:
    if "@" not in text:
        return False
    mentions = re.findall(r"@([^\s\u2005\u00a0:：]+)", text)
    for m in mentions:
        ml = m.lower()
        for alias in BOT_ALIASES:
            al = alias.lower()
            if ml == al:
                return True
            if al.isascii():
                if re.search(rf"(?<![a-z0-9]){re.escape(al)}(?![a-z0-9])", ml):
                    return True
            elif len(al) >= 2 and al in ml:
                return True
    return False


def strip_bot_mentions(text: str) -> str:
    clean_t = text
    for alias in BOT_ALIASES:
        clean_t = re.sub(rf"@{re.escape(alias)}[\s\u2005\u00a0]*", "", clean_t, flags=re.IGNORECASE)
    clean_t = clean_t.strip()
    return clean_t if clean_t else text.strip()


DEBOUNCE_TEXT_SECONDS = 1.2   # 普通纯文字极速防抖（总延迟 ~3s）
DEBOUNCE_MEDIA_SECONDS = 2.8  # 发图或疑似等图提问时多等 2.8s，确保“前后文字 + 图片”打包成同一轮

_VISUAL_CUE_RE = re.compile(r"(图|壁纸|截图|照片|表情|视频|画面|看看|这是啥|什么内容|怎么样|怎么看|刚才|那张|上面|里面|左下|右下|左上|右上)")

PROACTIVE_ENABLED = os.getenv("PROACTIVE_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
PROACTIVE_COOLDOWN_SEC = int(os.getenv("PROACTIVE_COOLDOWN_SEC", "900"))  # 同群至少间隔 15 分钟才允许主动冒泡
PROACTIVE_MIN_MSGS = int(os.getenv("PROACTIVE_MIN_MSGS", "4"))          # 至少积累 4 条他人发言后才评估是否接话
STICKY_WINDOW_SEC = int(os.getenv("STICKY_WINDOW_SEC", "180"))          # 群聊 @ 一次后保持 3 分钟免 @ 追问窗口


_MEMES_DIR = Path(__file__).parent / "memes"


def _extract_meme_and_text(raw_reply: str) -> Tuple[str, Optional[Path]]:
    meme_path = None
    for m in MEME_TAG_RE.finditer(raw_reply or ""):
        if meme_path:
            break
        resolved = resolve_meme_filename(m.group(1))
        if resolved:
            cand = (_MEMES_DIR / resolved).resolve()
            if cand.parent == _MEMES_DIR.resolve() and cand.exists():
                meme_path = cand
    clean_text = MEME_TAG_RE.sub("", raw_reply or "").strip()
    return clean_text, meme_path


def _send_reply_with_meme(
    chat_username: str,
    chat_name: str,
    is_group: bool,
    candidate_names: List[str],
    raw_reply: str,
    llm_elapsed: float,
    recent_bot_replies: Dict[str, deque],
    proactive_state: Dict[str, Dict],
    sticky_until: Dict[str, float],
    known_chat_hwnds: Dict[str, int],
    send_lock,
    state_lock,
    open_sticky: bool = True,
) -> bool:
    clean_text, meme_path = _extract_meme_and_text(raw_reply)
    if not clean_text and not meme_path:
        return False

    with state_lock:
        fallback_hwnd = known_chat_hwnds.get(chat_username)
    refreshed = find_chat_hwnd(candidate_names, fallback_hwnd=fallback_hwnd)
    if not refreshed:
        logger.warning("[%s] Target window closed before reply dispatch", chat_name)
        return False
    target_hwnd, matched_title = refreshed
    with state_lock:
        known_chat_hwnds[chat_username] = target_hwnd

    sent_ok = True
    if clean_text:
        sent_ok = send_text_reply_to_hwnd(target_hwnd, matched_title, clean_text, llm_elapsed=llm_elapsed, send_lock=send_lock)
    if sent_ok and meme_path:
        if clean_text:
            time.sleep(random.uniform(0.7, 1.3))
        sent_ok = _paste_meme_once(target_hwnd, matched_title, meme_path, send_lock=send_lock)
        if sent_ok:
            mark_meme_sent(chat_name)
    if sent_ok:
        now_done = time.time()
        with state_lock:
            recent_bot_replies[chat_username].append(clean_text or raw_reply)
            st = proactive_state.setdefault(chat_username, {"last_ts": 0.0, "msg_count": 0})
            st["last_ts"] = now_done
            st["msg_count"] = 0
            if is_group and open_sticky:
                sticky_until[chat_username] = now_done + STICKY_WINDOW_SEC
    return sent_ok


def _dispatch_reply_task(
    chat_username: str,
    chat_name: str,
    is_group: bool,
    sticky_followup: bool,
    candidate_names: List[str],
    question_text: str,
    attached_imgs: List[Path],
    recent_bot_replies: Dict[str, deque],
    proactive_state: Dict[str, Dict],
    sticky_until: Dict[str, float],
    known_chat_hwnds: Dict[str, int],
    send_lock,
    state_lock,
):
    t_llm0 = time.time()
    reply = call_llm(chat_name, question_text, image_paths=attached_imgs, sticky_followup=sticky_followup)
    llm_elapsed = time.time() - t_llm0
    if not reply:
        if sticky_followup:
            with state_lock:
                sticky_until.pop(chat_username, None)
            if question_text:
                record_observer_message(chat_name, "", question_text)
        else:
            logger.warning("[%s] Empty LLM response, skipped sending", chat_name)
        return

    _send_reply_with_meme(
        chat_username, chat_name, is_group, candidate_names, reply, llm_elapsed,
        recent_bot_replies, proactive_state, sticky_until, known_chat_hwnds, send_lock, state_lock,
    )


def _proactive_task(
    chat_username: str,
    chat_name: str,
    candidate_names: List[str],
    proactive_imgs: List[Path],
    pending_image_ctx: Dict[str, deque],
    recent_bot_replies: Dict[str, deque],
    proactive_state: Dict[str, Dict],
    sticky_until: Dict[str, float],
    known_chat_hwnds: Dict[str, int],
    send_lock,
    state_lock,
):
    t_llm0 = time.time()
    reply = maybe_proactive_reply(chat_name, image_paths=proactive_imgs)
    llm_elapsed = time.time() - t_llm0
    if not reply:
        return
    if _send_reply_with_meme(
        chat_username, chat_name, True, candidate_names, reply, llm_elapsed,
        recent_bot_replies, proactive_state, sticky_until, known_chat_hwnds, send_lock, state_lock,
        open_sticky=False,
    ):
        if proactive_imgs:
            consumed = set(proactive_imgs)
            with state_lock:
                if chat_username in pending_image_ctx:
                    pending_image_ctx[chat_username] = deque(
                        ((p, ts) for p, ts in pending_image_ctx[chat_username] if p not in consumed),
                        maxlen=5,
                    )


def _send_alert_to_target(send_lock, target_name: str, msg: str, label: str = "Alert") -> bool:
    """复用机器人发送锁向已弹出的独立聊天窗口主动推送通知。"""
    target = find_chat_hwnd([target_name])
    if not target:
        logger.warning("%s skipped: standalone window for '%s' is not open", label, target_name)
        return False
    hwnd, title = target
    return send_text_reply_to_hwnd(hwnd, title, msg, send_lock=send_lock)


def _check_deepseek_balance_task(send_lock, alert_state: Dict):
    try:
        bal = get_deepseek_balance()
        if not bal:
            return
        total = bal["total_balance"]
        cur = bal["currency"]
        logger.info(
            "DeepSeek balance: %.2f %s (granted=%.2f, topped_up=%.2f, threshold=%.2f)",
            total, cur, bal["granted_balance"], bal["topped_up_balance"], BALANCE_ALERT_THRESHOLD,
        )
        now = time.time()
        need_alert = (not bal["is_available"]) or (total <= BALANCE_ALERT_THRESHOLD)
        if not need_alert:
            return
        last_ts = alert_state.get("last_alert_ts", 0.0)
        last_val = alert_state.get("last_alert_val")
        dropped_further = last_val is not None and (last_val - total) >= 2.0
        if (now - last_ts) < BALANCE_ALERT_COOLDOWN and not dropped_further:
            return
        msg = (
            f"DeepSeek 余额预警：当前仅剩 {total:.2f} {cur}"
            f"（赠送 {bal['granted_balance']:.2f} / 充值 {bal['topped_up_balance']:.2f}），"
            f"已低于警戒线 {BALANCE_ALERT_THRESHOLD:.2f} {cur}，请及时充值。"
        )
        if _send_alert_to_target(send_lock, BALANCE_ALERT_TARGET, msg, label="Balance alert"):
            alert_state["last_alert_ts"] = now
            alert_state["last_alert_val"] = total
    except Exception as e:
        logger.debug("Balance monitor task error: %s", e)
    finally:
        alert_state["in_flight"] = False


def _check_priceai_task(send_lock, sched_state: Dict):
    try:
        state = priceai_monitor.load_state()
        priceai_monitor.run_check(
            state,
            notify_fn=lambda msg: _send_alert_to_target(send_lock, PRICEAI_ALERT_TARGET, msg, label="PriceAI alert"),
        )
    except Exception as e:
        logger.warning("PriceAI monitor task error: %s", e)
    finally:
        sched_state["in_flight"] = False


_INSTANCE_MUTEX = None


def _acquire_single_instance_mutex() -> bool:
    """获取 Windows 命名互斥锁，防止计划任务与手动启动重叠导致双开抢窗口。"""
    global _INSTANCE_MUTEX
    if sys.platform != "win32":
        return True
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        k32.CreateMutexW.restype = ctypes.c_void_p
        handle = k32.CreateMutexW(None, False, "Local\\WxBot_SingleInstance_Mutex")
        err = ctypes.get_last_error()
        if not handle:
            return True
        if err == 183:  # ERROR_ALREADY_EXISTS
            k32.CloseHandle(handle)
            return False
        _INSTANCE_MUTEX = handle
        return True
    except Exception as e:
        logger.debug("Single-instance mutex skipped: %s", e)
        return True


def main():
    if not _acquire_single_instance_mutex():
        logger.warning("Another wxbot instance is already running, exiting duplicate process.")
        return

    logger.info("Initializing WeChat Bot (SQLCipher DB + WebSearch + LongTermMemory + FastSender)")
    logger.info(
        "Private Targets: %s | Proactive Watering: %s (cooldown=%ds, min_msgs=%d)",
        PRIVATE_TARGETS, PROACTIVE_ENABLED, PROACTIVE_COOLDOWN_SEC, PROACTIVE_MIN_MSGS
    )

    def _handle_chat_renamed(old_name: str, new_name: str):
        logger.info("Detected chat rename: '%s' -> '%s', migrating memory & notes", old_name, new_name)
        memory_store.rename_chat_memory(old_name, new_name)
        rename_chat_session(old_name, new_name)

    key_file = Path(__file__).parent / "db_keys.json"
    reader = WeChatDBReader(key_file=key_file, on_chat_renamed=_handle_chat_renamed)

    open_wins = scan_standalone_chat_windows()
    logger.info("Currently open standalone chat windows: %s", sorted(set(open_wins.keys())))

    recent_bot_replies: Dict[str, deque] = defaultdict(lambda: deque(maxlen=20))
    pending_image_ctx: Dict[str, deque] = defaultdict(lambda: deque(maxlen=5))
    recent_visual_archive: Dict[str, Tuple[List[Path], float]] = {}
    pending_batches: Dict[str, Dict] = {}
    proactive_state: Dict[str, Dict] = {}
    sticky_until: Dict[str, float] = {}
    known_chat_hwnds: Dict[str, int] = {}
    in_flight_chats = set()

    import threading
    send_lock = threading.Lock()
    state_lock = threading.Lock()
    executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="wxbot_worker")
    balance_state: Dict = {"next_check_ts": time.time() + 5.0, "last_alert_ts": 0.0, "last_alert_val": None, "in_flight": False}
    priceai_state: Dict = {"next_check_ts": time.time() + 15.0, "in_flight": False}

    def _release_in_flight(_f, u):
        with state_lock:
            in_flight_chats.discard(u)

    while True:
        try:
            now = time.time()
            if now >= balance_state["next_check_ts"] and not balance_state["in_flight"]:
                balance_state["in_flight"] = True
                balance_state["next_check_ts"] = now + BALANCE_CHECK_INTERVAL
                executor.submit(_check_deepseek_balance_task, send_lock, balance_state)
            if now >= priceai_state["next_check_ts"] and not priceai_state["in_flight"]:
                priceai_state["in_flight"] = True
                priceai_state["next_check_ts"] = now + PRICEAI_CHECK_INTERVAL
                executor.submit(_check_priceai_task, send_lock, priceai_state)

            new_msgs = reader.poll_new_messages()

            if new_msgs:
                for m in new_msgs:
                    chat_username = m.chat_username
                    chat_name = m.chat_name
                    is_group = m.is_group
                    candidate_names = reader.get_chat_match_names(chat_username)

                    if not is_group and not is_private_whitelisted(candidate_names):
                        continue
                    if m.is_self:
                        continue
                    with state_lock:
                        is_echo = bool(m.text and m.text in recent_bot_replies[chat_username])
                    if is_echo:
                        continue

                    if m.text and m.text.startswith("[文件附件] "):
                        first_line = m.text.splitlines()[0]
                        fname = first_line[len("[文件附件] "):].strip()
                        if fname:
                            memory_store.record_chat_file(chat_name, fname)

                    if m.is_image:
                        wait_sec = DEBOUNCE_MEDIA_SECONDS
                    elif m.text:
                        clean_preview = strip_bot_mentions(m.text) if is_group else m.text.strip()
                        if not clean_preview or len(clean_preview) <= 3 or _VISUAL_CUE_RE.search(clean_preview):
                            wait_sec = DEBOUNCE_MEDIA_SECONDS
                        else:
                            wait_sec = DEBOUNCE_TEXT_SECONDS
                    else:
                        wait_sec = DEBOUNCE_TEXT_SECONDS
                    batch = pending_batches.get(chat_username)
                    if batch is None:
                        batch = {
                            "chat_name": chat_name,
                            "is_group": is_group,
                            "candidate_names": candidate_names,
                            "texts": [],
                            "raw_observer_msgs": [],
                            "has_at": False,
                            "has_new_image": False,
                            "has_non_sticker_media": False,
                            "deadline": now + wait_sec,
                        }
                        pending_batches[chat_username] = batch
                    else:
                        batch["deadline"] = max(batch["deadline"], now + wait_sec)

                    if m.is_image:
                        low32 = m.local_type & 0xFFFFFFFF
                        img_file = reader.resolve_message_image(m)
                        if img_file:
                            with state_lock:
                                pending_image_ctx[chat_username].append((img_file, now))
                                q_len = len(pending_image_ctx[chat_username])
                            batch["has_new_image"] = True
                            if low32 != 47:
                                batch["has_non_sticker_media"] = True
                            logger.info("[%s] Visual context staged: %s (type=%d, queue=%d)",
                                        chat_name, img_file.name, m.local_type, q_len)
                        if is_group and m.sender_name:
                            media_label = "[发送了表情包]" if low32 == 47 else ("[发送了视频]" if low32 == 43 else "[发送了图片]")
                            batch["raw_observer_msgs"].append((m.sender_name, media_label))
                        continue

                    if m.text:
                        if m.at_self or check_text_at_bot(m.text):
                            batch["has_at"] = True
                        clean_t = strip_bot_mentions(m.text) if is_group else m.text.strip()
                        if is_group and m.sender_name:
                            batch["texts"].append(f"【{m.sender_name}】: {clean_t}")
                            batch["raw_observer_msgs"].append((m.sender_name, clean_t))
                        else:
                            batch["texts"].append(clean_t)
                            batch["raw_observer_msgs"].append((m.sender_name or chat_name, clean_t))

            with state_lock:
                ready_chats = [u for u, b in pending_batches.items() if now >= b["deadline"] and u not in in_flight_chats]
            for chat_username in ready_chats:
                batch = pending_batches.pop(chat_username)
                chat_name = batch["chat_name"]
                is_group = batch["is_group"]
                candidate_names = batch["candidate_names"]
                incoming_texts = batch["texts"]
                has_at_mention = batch["has_at"]
                new_image_in_batch = batch["has_new_image"]
                has_non_sticker_media = batch.get("has_non_sticker_media", False)

                if not incoming_texts and not new_image_in_batch:
                    continue

                with state_lock:
                    in_sticky = is_group and (now < sticky_until.get(chat_username, 0.0))
                    fallback_hwnd = known_chat_hwnds.get(chat_username)

                # 群聊静默观察记录 + 克制主动水群评估（非 @ 且不在 3 分钟粘性窗口内）
                if is_group and not has_at_mention and not in_sticky:
                    for s_name, s_txt in batch["raw_observer_msgs"]:
                        record_observer_message(chat_name, s_name, s_txt)

                    if PROACTIVE_ENABLED and batch["raw_observer_msgs"] and find_chat_hwnd(candidate_names, fallback_hwnd=fallback_hwnd):
                        should_proactive = False
                        proactive_imgs: List[Path] = []
                        with state_lock:
                            st = proactive_state.setdefault(chat_username, {"last_ts": 0.0, "msg_count": 0})
                            st["msg_count"] += len(batch["raw_observer_msgs"])
                            proactive_imgs = [
                                p for p, ts in list(pending_image_ctx.get(chat_username, ()))
                                if (now - ts) <= 900.0 and p.exists()
                            ][-4:]
                            min_msgs = min(2, PROACTIVE_MIN_MSGS) if proactive_imgs else PROACTIVE_MIN_MSGS
                            if st["msg_count"] >= min_msgs and (now - st["last_ts"]) >= PROACTIVE_COOLDOWN_SEC:
                                st["msg_count"] = 0
                                st["last_ts"] = now
                                in_flight_chats.add(chat_username)
                                should_proactive = True
                        if should_proactive:
                            fut = executor.submit(
                                _proactive_task,
                                chat_username, chat_name, candidate_names, proactive_imgs, pending_image_ctx,
                                recent_bot_replies, proactive_state, sticky_until, known_chat_hwnds, send_lock, state_lock,
                            )
                            fut.add_done_callback(lambda _f, u=chat_username: _release_in_flight(_f, u))
                    continue

                # 单独发送纯表情包（无文字、非图片/视频）时不主动单独回复，仅留在视觉队列中待后续引用
                if not incoming_texts and not has_non_sticker_media:
                    continue

                attached_imgs: List[Path] = []
                with state_lock:
                    if chat_username in pending_image_ctx and pending_image_ctx[chat_username]:
                        for img_path, img_ts in list(pending_image_ctx[chat_username]):
                            if (now - img_ts) <= 900.0 and img_path.exists():
                                attached_imgs.append(img_path)
                        pending_image_ctx[chat_username].clear()

                question_text = "\n".join(incoming_texts) if incoming_texts else ""
                if attached_imgs:
                    recent_visual_archive[chat_username] = (list(attached_imgs), now)
                elif question_text and _VISUAL_CUE_RE.search(question_text):
                    archived = recent_visual_archive.get(chat_username)
                    if archived and (now - archived[1]) <= 1800.0:
                        recalled = [p for p in archived[0] if p.exists()]
                        if recalled:
                            attached_imgs.extend(recalled)
                            logger.info("[%s] Recalled %d recent visual(s) for follow-up query", chat_name, len(recalled))
                sticky_followup = is_group and (not has_at_mention) and in_sticky
                query_kind = "Group-Sticky" if sticky_followup else ("Group-Mention" if is_group else "Private")
                logger.info(
                    "[%s] Inbound query (Type: %s, Text: '%s', Images: %s)",
                    chat_name,
                    query_kind,
                    question_text[:120] if question_text else "<Pure-Image>",
                    [p.name for p in attached_imgs] if attached_imgs else "None",
                )

                matched_win = find_chat_hwnd(candidate_names, fallback_hwnd=fallback_hwnd)
                if not matched_win:
                    logger.warning(
                        "[%s] No open standalone window matched %s (currently open: %s). "
                        "Please pop out this chat window on desktop to enable replies.",
                        chat_name, candidate_names, sorted(set(scan_standalone_chat_windows().keys()))
                    )
                    continue
                with state_lock:
                    known_chat_hwnds[chat_username] = matched_win[0]
                    in_flight_chats.add(chat_username)

                fut = executor.submit(
                    _dispatch_reply_task,
                    chat_username, chat_name, is_group, sticky_followup, candidate_names,
                    question_text, attached_imgs,
                    recent_bot_replies, proactive_state, sticky_until, known_chat_hwnds, send_lock, state_lock,
                )
                fut.add_done_callback(lambda _f, u=chat_username: _release_in_flight(_f, u))

        except Exception as e:
            logger.error("Runtime loop exception: %s", e, exc_info=True)

        time.sleep(0.35)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logger.info("Bot process exited gracefully.")

# -*- coding: utf-8 -*-
"""
YouTube 轻量无下载解析器（纯内存：元数据 + 字幕提取 + 3x3 全片关键帧九宫格）
特性：
1. 零视频下载、零 ffmpeg、零本地落盘：仅调用 YouTube ANDROID Innertube 接口与 i.ytimg.com 静态图；
2. 无惧 1 小时以上超长视频：无论 30 秒还是 3 小时，均在 1~3 秒内拿到标题、频道、时长、简介、字幕与 9 帧九宫格；
3. 自动优先选择中文/英文/人工字幕；超长字幕自动头-中-尾采样，兼顾开篇、主体与结论。
"""
import base64
import html
import io
import logging
import math
import re
import socket
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests
from PIL import Image

logger = logging.getLogger("wxbot.youtube")

YOUTUBE_URL_RE = re.compile(
    r"https?://(?:www\.|m\.|music\.)?(?:youtube\.com/(?:watch\?[^\s<>\"']*?\bv=|shorts/|live/|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)

_INNERTUBE_PLAYER_URL = "https://www.youtube.com/youtubei/v1/player?prettyPrint=false"
_ANDROID_CONTEXT = {
    "client": {
        "clientName": "ANDROID",
        "clientVersion": "20.10.38",
        "hl": "zh-CN",
    }
}
_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


@dataclass
class YouTubeContext:
    video_id: str
    url: str
    title: str
    author: str
    length_seconds: int
    description: str
    transcript: str
    transcript_lang: str
    cover_b64: Optional[str] = None
    grid_b64: Optional[str] = None
    grid_frame_count: int = 0

    def format_text_block(self, max_desc: int = 1200, max_transcript: int = 6000) -> str:
        dur = _format_duration(self.length_seconds)
        parts = [
            f"【YouTube 视频信息】({self.url})",
            f"标题：{self.title or '未知'}",
            f"频道：{self.author or '未知'} | 时长：{dur}",
        ]
        if self.description:
            desc = self.description.strip()
            if len(desc) > max_desc:
                desc = desc[:max_desc] + "…"
            parts.append(f"简介：{desc}")
        if self.transcript:
            tr = _sample_long_text(self.transcript, max_chars=max_transcript)
            lang_note = f"（{self.transcript_lang}，原长 {len(self.transcript)} 字）" if self.transcript_lang else ""
            parts.append(f"字幕内容{lang_note}：\n{tr}")
        else:
            parts.append("字幕内容：（该视频无可用文字字幕，请结合标题、简介与附带的关键帧画面及联网信息回答）")
        if self.grid_b64:
            parts.append(f"画面说明：已附带封面图与按全片时间轴均匀抽取的 {self.grid_frame_count} 帧关键帧九宫格。")
        return "\n".join(parts)

    def to_image_blocks(self) -> List[Dict]:
        blocks: List[Dict] = []
        if self.cover_b64:
            blocks.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{self.cover_b64}"}})
        if self.grid_b64:
            blocks.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{self.grid_b64}"}})
        return blocks


def extract_youtube_ids(text: str, limit: int = 2) -> List[str]:
    if not text:
        return []
    seen: List[str] = []
    for m in YOUTUBE_URL_RE.finditer(text):
        vid = m.group(1)
        if vid not in seen:
            seen.append(vid)
            if len(seen) >= limit:
                break
    return seen


def _format_duration(seconds: int) -> str:
    sec = max(0, int(seconds or 0))
    if sec <= 0:
        return "未知"
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}小时{m:02d}分{s:02d}秒"
    return f"{m}分{s:02d}秒"


def _sample_long_text(text: str, max_chars: int = 6000) -> str:
    t = (text or "").strip()
    if len(t) <= max_chars:
        return t
    head_len = int(max_chars * 0.42)
    mid_len = int(max_chars * 0.30)
    tail_len = max_chars - head_len - mid_len
    mid_start = max(head_len, (len(t) - mid_len) // 2)
    return (
        f"{t[:head_len]}\n\n[... 中前段省略 ...]\n\n"
        f"{t[mid_start:mid_start + mid_len]}\n\n[... 中后段省略 ...]\n\n"
        f"{t[-tail_len:]}"
    )


def _check_proxy_reachable(proxy_url: str, timeout: float = 0.6) -> bool:
    if not proxy_url:
        return True
    p = urlparse(proxy_url)
    if not p.hostname or not p.port:
        return False
    try:
        with socket.create_connection((p.hostname, p.port), timeout=timeout):
            return True
    except Exception:
        return False


def _make_session(proxy_url: str = "") -> requests.Session:
    s = requests.Session()
    s.trust_env = False
    s.headers.update(_HTTP_HEADERS)
    if proxy_url:
        s.proxies = {"http": proxy_url, "https": proxy_url}
    return s


def _pick_best_caption_track(tracks: List[Dict]) -> Optional[Dict]:
    if not tracks:
        return None

    def score(t: Dict) -> Tuple[int, int]:
        lang = (t.get("languageCode") or "").lower()
        is_asr = 1 if t.get("kind") == "asr" else 0
        if lang in ("zh-hans", "zh-cn", "zh"):
            lang_rank = 0
        elif lang.startswith("zh"):
            lang_rank = 1
        elif lang in ("en", "en-us", "en-gb"):
            lang_rank = 2
        elif lang.startswith("en"):
            lang_rank = 3
        else:
            lang_rank = 4
        return (lang_rank, is_asr)

    return min(tracks, key=score)


def _fetch_caption_text(session: requests.Session, track: Dict) -> str:
    base_url = (track.get("baseUrl") or "").strip()
    if not base_url:
        return ""
    try:
        r = session.get(base_url, timeout=8)
        if r.status_code != 200 or not r.text.strip():
            return ""
        root = ET.fromstring(r.text)
        chunks: List[str] = []
        for elem in root.iter():
            if elem.tag in ("p", "text"):
                txt = html.unescape("".join(elem.itertext())).replace("\n", " ")
                txt = re.sub(r"\s+", " ", txt).strip()
                if txt and (not chunks or chunks[-1] != txt):
                    chunks.append(txt)
        return " ".join(chunks)
    except Exception as e:
        logger.debug("YouTube caption parse error: %s", e)
        return ""


def _image_to_jpeg_b64(img: Image.Image, quality: int = 85) -> str:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _fetch_cover_b64(session: requests.Session, video_id: str) -> Optional[str]:
    for name in ("hqdefault.jpg", "mqdefault.jpg"):
        try:
            r = session.get(f"https://i.ytimg.com/vi/{video_id}/{name}", timeout=6)
            if r.status_code == 200 and len(r.content) > 1024:
                with Image.open(io.BytesIO(r.content)) as im:
                    return _image_to_jpeg_b64(im, quality=84)
        except Exception:
            continue
    return None


def _build_storyboard_grid(session: requests.Session, spec: str) -> Tuple[Optional[str], int]:
    """从 YouTube storyboard spec 中均匀抽取最多 9 帧拼成 3x3 九宫格（纯内存）。"""
    if not spec or "|" not in spec:
        return None, 0
    parts = spec.split("|")
    base = parts[0]
    levels = parts[1:]
    if not levels:
        return None, 0

    # 选择清晰度最高的一档（通常 L2: 160x90 或 L3: 320x180）
    chosen_lvl = len(levels) - 1
    flds = levels[chosen_lvl].split("#")
    if len(flds) < 8:
        return None, 0
    try:
        fw, fh = int(flds[0]), int(flds[1])
        total_frames = int(flds[2])
        cols, rows = int(flds[3]), int(flds[4])
        name_tpl, sigh = flds[6], flds[7]
    except Exception:
        return None, 0
    if fw <= 0 or fh <= 0 or total_frames <= 0 or cols <= 0 or rows <= 0:
        return None, 0

    per_sheet = cols * rows
    num_samples = min(9, total_frames)
    if num_samples == 1:
        sample_indices = [0]
    else:
        # 从约 5% 到 95% 均匀采样，避开首尾纯黑淡入淡出
        lo = int(total_frames * 0.05) if total_frames >= 20 else 0
        hi = max(lo, int(total_frames * 0.95) - 1) if total_frames >= 20 else (total_frames - 1)
        if hi <= lo:
            sample_indices = [min(i, total_frames - 1) for i in range(num_samples)]
        else:
            sample_indices = [
                int(round(lo + i * (hi - lo) / (num_samples - 1)))
                for i in range(num_samples)
            ]

    sep = "&" if "?" in base else "?"
    needed_sheets = sorted({idx // per_sheet for idx in sample_indices})
    sheet_urls = {
        sidx: base.replace("$L", str(chosen_lvl)).replace("$N", name_tpl.replace("$M", str(sidx))) + f"{sep}sigh={sigh}"
        for sidx in needed_sheets
    }

    def _download_sheet(item: Tuple[int, str]) -> Tuple[int, Optional[bytes]]:
        sidx, u = item
        try:
            r = session.get(u, timeout=6)
            if r.status_code == 200 and len(r.content) > 512:
                return sidx, r.content
        except Exception:
            pass
        return sidx, None

    sheets_raw: Dict[int, bytes] = {}
    with ThreadPoolExecutor(max_workers=min(4, max(1, len(sheet_urls)))) as ex:
        for sidx, content in ex.map(_download_sheet, sheet_urls.items()):
            if content:
                sheets_raw[sidx] = content

    if not sheets_raw:
        return None, 0

    opened_sheets: Dict[int, Image.Image] = {}
    frames: List[Image.Image] = []
    try:
        for sidx, raw in sheets_raw.items():
            opened_sheets[sidx] = Image.open(io.BytesIO(raw)).convert("RGB")
        for idx in sample_indices:
            sidx = idx // per_sheet
            im = opened_sheets.get(sidx)
            if im is None:
                continue
            local_i = idx % per_sheet
            r_i, c_i = divmod(local_i, cols)
            x0, y0 = c_i * fw, r_i * fh
            if x0 + fw <= im.width and y0 + fh <= im.height:
                frames.append(im.crop((x0, y0, x0 + fw, y0 + fh)))

        if not frames:
            return None, 0

        grid_cols = 3 if len(frames) >= 3 else len(frames)
        grid_rows = math.ceil(len(frames) / grid_cols)
        pad = 2
        # 若单帧偏小（如 160x90）适当等比放大至宽 240 便于视觉模型辨认细节
        scale = 1.5 if fw < 200 else 1.0
        tw, th = int(round(fw * scale)), int(round(fh * scale))
        canvas = Image.new("RGB", (grid_cols * tw + (grid_cols - 1) * pad, grid_rows * th + (grid_rows - 1) * pad), (18, 18, 18))
        for i, fr in enumerate(frames):
            gr, gc = divmod(i, grid_cols)
            tile = fr.resize((tw, th), Image.Resampling.LANCZOS) if scale != 1.0 else fr
            canvas.paste(tile, (gc * (tw + pad), gr * (th + pad)))
        return _image_to_jpeg_b64(canvas, quality=86), len(frames)
    finally:
        for im in opened_sheets.values():
            try:
                im.close()
            except Exception:
                pass


def _build_fallback_thumb_grid(session: requests.Session, video_id: str) -> Tuple[Optional[str], int]:
    """无 storyboard 时的兜底：拉取 YouTube 自动生成的 hq1/hq2/hq3 关键帧拼成横排图。"""
    frames: List[Image.Image] = []
    for name in ("hq1.jpg", "hq2.jpg", "hq3.jpg"):
        try:
            r = session.get(f"https://i.ytimg.com/vi/{video_id}/{name}", timeout=5)
            if r.status_code == 200 and len(r.content) > 1024:
                frames.append(Image.open(io.BytesIO(r.content)).convert("RGB"))
        except Exception:
            continue
    if not frames:
        return None, 0
    try:
        tw, th = 320, 180
        pad = 2
        canvas = Image.new("RGB", (len(frames) * tw + (len(frames) - 1) * pad, th), (18, 18, 18))
        for i, fr in enumerate(frames):
            canvas.paste(fr.resize((tw, th), Image.Resampling.LANCZOS), (i * (tw + pad), 0))
        return _image_to_jpeg_b64(canvas, quality=85), len(frames)
    finally:
        for fr in frames:
            try:
                fr.close()
            except Exception:
                pass


def fetch_youtube_context(
    video_id: str,
    proxy_url: str = "",
    proxy_urls: Optional[List[str]] = None,
) -> Optional[YouTubeContext]:
    """拉取单个 YouTube 视频的元数据、字幕与 3x3 关键帧九宫格（纯内存，支持多代理自动降级，失败返回 None）。"""
    if not video_id:
        return None

    candidates: List[str] = []
    for p in (proxy_urls or []):
        p = (p or "").strip()
        if p and p not in candidates:
            candidates.append(p)
    if proxy_url and proxy_url.strip() not in candidates:
        candidates.append(proxy_url.strip())
    if not candidates:
        candidates = [""]

    session = None
    data = None
    used_proxy = ""
    for cand in candidates:
        if cand and not _check_proxy_reachable(cand, timeout=0.45):
            logger.debug("YouTube proxy %s unreachable, trying next", cand)
            continue
        s = _make_session(cand)
        try:
            resp = s.post(
                _INNERTUBE_PLAYER_URL,
                json={"videoId": video_id, "context": _ANDROID_CONTEXT},
                timeout=10,
            )
            if resp.status_code == 200:
                session = s
                data = resp.json()
                used_proxy = cand or "direct"
                break
            logger.warning("YouTube player API via %s returned HTTP %d for %s", cand or "direct", resp.status_code, video_id)
        except Exception as e:
            logger.warning("YouTube player API via %s failed for %s: %s", cand or "direct", video_id, e)

    if session is None or not isinstance(data, dict):
        return None

    vd = data.get("videoDetails") or {}
    title = (vd.get("title") or "").strip()
    author = (vd.get("author") or "").strip()
    try:
        length_sec = int(vd.get("lengthSeconds") or 0)
    except Exception:
        length_sec = 0
    description = (vd.get("shortDescription") or "").strip()

    tracks = (data.get("captions") or {}).get("playerCaptionsTracklistRenderer", {}).get("captionTracks") or []
    best_track = _pick_best_caption_track(tracks)
    transcript = _fetch_caption_text(session, best_track) if best_track else ""
    transcript_lang = (best_track.get("languageCode") or "") if (best_track and transcript) else ""

    sb_spec = (data.get("storyboards") or {}).get("playerStoryboardSpecRenderer", {}).get("spec") or ""
    cover_b64 = _fetch_cover_b64(session, video_id)
    grid_b64, frame_cnt = _build_storyboard_grid(session, sb_spec)
    if not grid_b64:
        grid_b64, frame_cnt = _build_fallback_thumb_grid(session, video_id)

    if not title and not transcript and not cover_b64 and not grid_b64:
        return None

    logger.info(
        "YouTube extracted [%s] via %s: title='%s', dur=%ds, transcript=%d chars (%s), grid=%d frames",
        video_id, used_proxy, title[:40], length_sec, len(transcript), transcript_lang or "none", frame_cnt,
    )
    return YouTubeContext(
        video_id=video_id,
        url=f"https://www.youtube.com/watch?v={video_id}",
        title=title,
        author=author,
        length_seconds=length_sec,
        description=description,
        transcript=transcript,
        transcript_lang=transcript_lang,
        cover_b64=cover_b64,
        grid_b64=grid_b64,
        grid_frame_count=frame_cnt,
    )

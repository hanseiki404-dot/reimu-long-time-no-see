"""
cogs/media_vision.py
====================
Cog thị giác (đọc hình ảnh + đọc GIF động bằng Pillow filmstrip -> Gemini Vision),
tự động chọn lọc GIF Touhou người dùng gửi, và gửi random GIF Touhou mỗi 2-3 tin nhắn
trả lời của Reimu theo đúng tâm trạng hội thoại.

- Không cần thêm thư viện mới (dùng sẵn Pillow, aiohttp, discord.py, google-genai).
- Tối ưu RAM cho Render Free 512 MB:
  + Tải ảnh/GIF theo stream, giới hạn cứng <= 6 MB / file, tối đa 2 file / tin nhắn.
  + Mọi xử lý ảnh & ghép 4 khung hình GIF làm hoàn toàn trong RAM (io.BytesIO) và đóng ngay.
  + Cache URL GIF nhẹ (< 50 KB), tự dọn dữ liệu kênh cũ.
- Không cần API key bắt buộc: ưu tiên kho GIF chọn lọc -> Tenor API (nếu có TENOR_API_KEY)
  -> Safebooru API miễn phí không cần key (nhiều nghìn GIF Touhou SFW).
"""

from __future__ import annotations

import asyncio
from collections import deque
import io
import json
import os
import random
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from google.genai import types
from PIL import Image, ImageDraw, ImageOps, ImageSequence

# ==============================================================================
# 1. CẤU HÌNH & HẰNG SỐ
# ==============================================================================
SAFE_MENTIONS = discord.AllowedMentions.none()

GIF_MIN_INTERVAL = max(1, int(os.getenv("TOUHOU_GIF_MIN_TURNS", "2")))
GIF_MAX_INTERVAL = max(GIF_MIN_INTERVAL, int(os.getenv("TOUHOU_GIF_MAX_TURNS", "3")))
AUTO_CURATE_USER_GIFS = os.getenv("AUTO_CURATE_USER_GIFS", "true").strip().lower() in (
    "1", "true", "yes", "on"
)
TENOR_API_KEY = os.getenv("TENOR_API_KEY", "").strip()

MAX_MEDIA_BYTES = 10 * 1024 * 1024  # Tối đa 10 MB mỗi ảnh/GIF để đọc được cả GIF HD mà vẫn an toàn RAM 512 MB
MAX_MEDIA_PER_MSG = 2               # Tối đa 2 ảnh/GIF mỗi tin nhắn gửi cho Gemini
HTTP_TIMEOUT_SECONDS = 10.0
MAX_CURATED_GIFS = 200
SAFEBOORU_CACHE_TTL = 1800.0        # Làm mới cache Safebooru sau 30 phút

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CURATED_FILE_PATH = os.path.join(BASE_DIR, "touhou_gifs_curated.json")

SAFEBOORU_API = "https://safebooru.org/index.php"
DANBOORU_API = "https://danbooru.donmai.us/posts.json"
TENOR_API = "https://tenor.googleapis.com/v2/search"

# Danh sách dự phòng 100% SFW Touhou GIF đã kiểm chứng trên cdn.donmai.us
# (đảm bảo luôn có GIF Touhou ngay cả khi mọi API đều bị chặn trên IP hosting)
BUILTIN_TOUHOU_GIFS: List[str] = [
    "https://cdn.donmai.us/original/79/68/7968b53e670ed92a36ce021a9bd2b6e7.gif",
    "https://cdn.donmai.us/original/b1/81/b1817825bfdd50b4fd0b0096bf18b576.gif",
    "https://cdn.donmai.us/original/af/d4/afd49f0f22dac113b3563bfa7a7de29d.gif",
    "https://cdn.donmai.us/original/6e/2d/6e2d9d0df16b66ba922b53d1ceb9b6ba.gif",
    "https://cdn.donmai.us/original/2b/04/2b0480c33c551cbe57139d959bb33e31.gif",
    "https://cdn.donmai.us/original/61/13/6113aa5073c9c3d99c34e95277857e66.gif",
    "https://cdn.donmai.us/original/0b/58/0b58cce927f787e0a1885b817d6ac157.gif",
    "https://cdn.donmai.us/original/6c/d4/6cd47eb9950fb83feb0adc2c8b5372fb.gif",
]

DANBOORU_MOOD_TAGS: Dict[str, List[str]] = {
    "tea_chill": ["hakurei_reimu animated_gif", "touhou animated_gif"],
    "angry_sassy": ["hakurei_reimu animated_gif", "touhou animated_gif"],
    "happy_smug": ["hakurei_reimu animated_gif", "kirisame_marisa animated_gif", "touhou animated_gif"],
    "shy_blush": ["hakurei_reimu animated_gif", "touhou animated_gif"],
    "battle_danmaku": ["hakurei_reimu animated_gif", "kirisame_marisa animated_gif"],
    "shocked": ["touhou animated_gif", "hakurei_reimu animated_gif"],
    "general": ["hakurei_reimu animated_gif", "kirisame_marisa animated_gif", "touhou animated_gif"],
}

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
TENOR_GIF_META_RE = re.compile(
    r"https://media1?\.tenor\.com/m/[A-Za-z0-9_-]+/[^\"'\s<>]+\.gif",
    re.IGNORECASE,
)
OG_IMAGE_RE = re.compile(
    r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
GIF_EXTS = (".gif",)

# Các nhóm tâm trạng chuẩn cho cả phân loại GIF và chọn GIF hợp ngữ cảnh Reimu
MOOD_LABELS = {
    "tea_chill": "🍵 Thư giãn / Uống trà",
    "angry_sassy": "💢 Đanh đá / Cà khịa / Bực mình",
    "happy_smug": "😄 Vui vẻ / Tự mãn / Cười",
    "shy_blush": "😳 Ngượng ngùng / Đỏ mặt / Tsundere",
    "battle_danmaku": "✨ Chiến đấu / Bùa chú / Danmaku",
    "shocked": "😲 Bất ngờ / Ngơ ngác",
    "general": "🌸 Touhou ngẫu nhiên",
}

MOOD_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "shy_blush": (
        "đỏ mặt", "ửng hồng", "ửng đỏ", "ngượng", "lí nhí", "vành tai",
        "người yêu", "đừng có hiểu lầm", "đừng nói với ai", "lúng túng",
    ),
    "angry_sassy": (
        "giả mạo", "lôi đình", "đập", "đuổi", "cút", "lượn", "đồ ngốc",
        "phiền phức", "tặc lưỡi", "nhíu mày", "lạnh như băng", "kẻ phản bội",
        "bực bội", "đanh đá", "cằn nhằn",
    ),
    "battle_danmaku": (
        "ofuda", "âm dương ngọc", "danmaku", "spell card", "linh lực",
        "yêu khí", "trừ tà", "chiến đấu", "phóng vút", "gohei",
    ),
    "tea_chill": (
        "chén trà", "trà xanh", "nhấp ngụm trà", "dango", "wagashi",
        "ngáp dài", "phơi nắng", "hiên đền", "suika", "rượu", "nhậu",
    ),
    "shocked": (
        "giật bắn mình", "giật mình", "ngơ ngác", "cứng đờ", "chớp mắt",
        "sửng sốt", "hả?!", "cái gì",
    ),
    "happy_smug": (
        "cười", "mỉm cười", "hài lòng", "tuyệt vời", "hòm công đức",
        "tiền công đức", "vui", "thích thú",
    ),
}

# Ánh xạ tâm trạng -> tag Safebooru (cách nhau bằng dấu cách để aiohttp encode đúng) & từ khóa Tenor
SAFEBOORU_MOOD_TAGS: Dict[str, List[str]] = {
    "tea_chill": ["hakurei_reimu animated_gif", "touhou animated_gif tea", "touhou animated_gif food"],
    "angry_sassy": ["hakurei_reimu animated_gif", "touhou animated_gif angry"],
    "happy_smug": ["touhou animated_gif smile", "hakurei_reimu animated_gif", "cirno animated_gif"],
    "shy_blush": ["touhou animated_gif blush", "hakurei_reimu animated_gif"],
    "battle_danmaku": ["hakurei_reimu animated_gif", "kirisame_marisa animated_gif", "touhou animated_gif"],
    "shocked": ["touhou animated_gif surprised", "touhou animated_gif"],
    "general": ["hakurei_reimu animated_gif", "touhou animated_gif", "kirisame_marisa animated_gif", "cirno animated_gif"],
}

TENOR_MOOD_QUERIES: Dict[str, str] = {
    "tea_chill": "touhou reimu tea chill",
    "angry_sassy": "touhou reimu angry",
    "happy_smug": "touhou anime happy dance",
    "shy_blush": "touhou blush shy",
    "battle_danmaku": "touhou reimu spell card danmaku",
    "shocked": "touhou surprised shocked",
    "general": "touhou project reimu fumo",
}

SAFEBOORU_BLOCKED_TAGS = {
    "gore", "blood", "guro", "feces", "urine", "nsfw", "explicit",
    "questionable", "nude", "swimsuit", "bikini", "underwear", "panties",
    "upskirt", "ecchi", "suggestive", "loli_nsfw", "horror", "creepy",
}


# ==============================================================================
# 2. DATA MODELS & TIỆN ÍCH XỬ LÝ ẢNH / GIF TRONG RAM (PILLOW)
# ==============================================================================
@dataclass
class ExtractedMedia:
    jpeg_bytes: bytes
    is_gif: bool
    frame_count: int
    source_url: str
    is_permanent_url: bool
    caption_hint: str = ""


def is_permanent_gif_url(url: str) -> bool:
    """
    Link đính kèm trực tiếp của Discord CDN có tham số `?ex=...` sẽ hết hạn sau ~24 giờ.
    Chỉ đánh dấu permanent cho link Tenor, Giphy, Safebooru, Imgur, v.v. để tránh link chết.
    """
    try:
        parsed = urlparse(url)
        host = (parsed.netloc or "").lower()
        if any(h in host for h in ("cdn.discordapp.com", "media.discordapp.net")):
            return False
        return parsed.scheme in ("http", "https") and bool(host)
    except Exception:
        return False


def detect_mood_from_text(text: str) -> str:
    low = (text or "").lower()
    scores: Dict[str, int] = {}
    for mood, keywords in MOOD_KEYWORDS.items():
        hit = sum(1 for kw in keywords if kw in low)
        if hit > 0:
            scores[mood] = hit
    if not scores:
        return "general"
    return max(scores.items(), key=lambda kv: kv[1])[0]


def _process_media_sync(
    raw_bytes: bytes, force_gif: bool = False
) -> Optional[Tuple[bytes, bool, int]]:
    """
    Xử lý ảnh tĩnh hoặc ảnh động GIF trong RAM bằng Pillow:
    - Ảnh tĩnh: resize tối đa 1024px, xuất JPEG gọn nhẹ (~50-150 KB).
    - GIF động (>1 frame): trích xuất tối đa 4 khung hình đại diện (đầu/giữa/cuối)
      rồi ghép thành lưới 2x2 có đánh số 1->4 để Gemini Vision hiểu được chuyển động!
    Trả về (jpeg_bytes, is_animated_gif, n_frames).
    """
    try:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            n_frames = int(getattr(im, "n_frames", 1) or 1)
            is_gif = (im.format == "GIF" and n_frames > 1) or (force_gif and n_frames > 1)

            if not is_gif:
                frame = ImageOps.exif_transpose(im)
                if frame.mode in ("RGBA", "LA", "P"):
                    rgba = frame.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (245, 245, 245))
                    bg.paste(rgba, mask=rgba.split()[-1])
                    rgb = bg
                else:
                    rgb = frame.convert("RGB")
                rgb.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
                out = io.BytesIO()
                rgb.save(out, format="JPEG", quality=82, optimize=True)
                return out.getvalue(), False, 1

            # Trích xuất 4 khung hình trải đều theo thời gian của GIF
            sample_count = min(4, n_frames)
            if sample_count == 1:
                indices = [0]
            else:
                indices = sorted({
                    int(round(i * (n_frames - 1) / (sample_count - 1)))
                    for i in range(sample_count)
                })

            frames: List[Image.Image] = []
            for idx in indices:
                try:
                    im.seek(idx)
                    rgba = im.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (32, 32, 36))
                    bg.paste(rgba, mask=rgba.split()[-1])
                    bg.thumbnail((360, 360), Image.Resampling.LANCZOS)
                    frames.append(bg)
                except EOFError:
                    break

            if not frames:
                return None

            # Ghép thành lưới 2x2 (hoặc 1x2 nếu chỉ có 2 khung)
            cell_w = max(f.width for f in frames)
            cell_h = max(f.height for f in frames)
            cols = 2 if len(frames) >= 2 else 1
            rows = 2 if len(frames) >= 3 else 1
            pad = 6

            sheet_w = cols * cell_w + (cols + 1) * pad
            sheet_h = rows * cell_h + (rows + 1) * pad
            sheet = Image.new("RGB", (sheet_w, sheet_h), (24, 24, 28))
            draw = ImageDraw.Draw(sheet)

            for i, f in enumerate(frames):
                r, c = divmod(i, cols)
                x = pad + c * (cell_w + pad) + (cell_w - f.width) // 2
                y = pad + r * (cell_h + pad) + (cell_h - f.height) // 2
                sheet.paste(f, (x, y))
                # Nhãn số thứ tự khung hình (1, 2, 3, 4) ở góc trên trái mỗi ô
                bx = pad + c * (cell_w + pad) + 3
                by = pad + r * (cell_h + pad) + 3
                draw.rectangle([bx, by, bx + 18, by + 16], fill=(0, 0, 0))
                draw.text((bx + 5, by + 2), str(i + 1), fill=(255, 255, 255))

            out = io.BytesIO()
            sheet.save(out, format="JPEG", quality=80, optimize=True)
            return out.getvalue(), True, n_frames
    except Exception:
        return None


def _parse_json_block(text: str) -> Optional[dict]:
    """Bóc tách JSON từ câu trả lời của Gemini (kể cả khi bọc trong ```json ... ```)."""
    if not text:
        return None
    s = text.strip()
    m = re.search(r"\{.*\}", s, re.DOTALL)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


# ==============================================================================
# 3. COG CHÍNH: MEDIAVISIONCOG (VISION + CHỌN LỌC GIF + RANDOM TOUHOU GIF)
# ==============================================================================
class MediaVisionCog(commands.Cog, name="MediaVisionCog"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._session: Optional[aiohttp.ClientSession] = None

        # Bộ đếm 2-3 tin nhắn/kênh để gửi random GIF Touhou
        self._reply_counter: Dict[int, int] = {}
        self._next_gif_target: Dict[int, int] = {}
        self._recent_gifs: Dict[int, Deque[str]] = {}

        # Kho GIF Touhou đã được AI đọc & chọn lọc: list[dict]
        # {"url": str, "mood": str, "character": str, "note": str, "added_by": str, "ts": float}
        self.curated_gifs: List[Dict[str, Any]] = []
        self._curated_url_set: set[str] = set()
        self._curating_inflight: set[str] = set()
        self.auto_curate_enabled: bool = AUTO_CURATE_USER_GIFS

        # Cache Safebooru & Danbooru nhẹ trong RAM: key -> (ts, list[url])
        self._safebooru_cache: Dict[str, Tuple[float, List[str]]] = {}
        self._danbooru_cache: Dict[str, Tuple[float, List[str]]] = {}

        self._load_curated_store()

    async def cog_load(self) -> None:
        print(
            f"🎞️ [MEDIA] MediaVisionCog đã sẵn sàng (Vision + Random GIF Touhou mỗi {GIF_MIN_INTERVAL}-{GIF_MAX_INTERVAL} tin).",
            flush=True,
        )

    async def cog_unload(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(
                total=HTTP_TIMEOUT_SECONDS,
                connect=min(4.0, HTTP_TIMEOUT_SECONDS),
            )
            self._session = aiohttp.ClientSession(
                timeout=timeout,
                headers={"User-Agent": "HakureiReimuBot/2.9 (Discord Vision+GIF)"},
            )
        return self._session

    # ---------- LƯU / NẠP KHO GIF CHỌN LỌC ----------
    def _load_curated_store(self) -> None:
        # 1. Nạp từ file JSON cục bộ (nếu có)
        if os.path.isfile(CURATED_FILE_PATH):
            try:
                with open(CURATED_FILE_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    for item in data[:MAX_CURATED_GIFS]:
                        if isinstance(item, dict) and item.get("url"):
                            u = str(item["url"]).strip()
                            if u and u not in self._curated_url_set:
                                self.curated_gifs.append(item)
                                self._curated_url_set.add(u)
            except Exception as e:
                print(f"⚠️ [GIF STORE] Không đọc được file kho GIF: {e}", flush=True)

        # 2. Nạp thêm từ biến môi trường CUSTOM_TOUHOU_GIFS (phân cách bằng dấu phẩy) nếu có
        env_gifs = os.getenv("CUSTOM_TOUHOU_GIFS", "").strip()
        if env_gifs:
            for raw in env_gifs.split(","):
                u = raw.strip()
                if u.startswith(("http://", "https://")) and u not in self._curated_url_set:
                    self.curated_gifs.append({
                        "url": u,
                        "mood": "general",
                        "character": "Touhou",
                        "note": "Từ CUSTOM_TOUHOU_GIFS",
                        "added_by": "env",
                        "ts": time.time(),
                    })
                    self._curated_url_set.add(u)

        if self.curated_gifs:
            print(f"🎞️ [GIF] Đã nạp {len(self.curated_gifs)} GIF Touhou chọn lọc.", flush=True)

    def _save_curated_store(self) -> None:
        try:
            with open(CURATED_FILE_PATH, "w", encoding="utf-8") as f:
                json.dump(self.curated_gifs[:MAX_CURATED_GIFS], f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"⚠️ [GIF STORE] Không lưu được file kho GIF: {e}", flush=True)

    def _add_curated_gif(
        self,
        url: str,
        mood: str,
        character: str,
        note: str,
        added_by: str,
    ) -> bool:
        url = (url or "").strip()
        if not url or url in self._curated_url_set:
            return False
        if mood not in MOOD_LABELS:
            mood = "general"
        entry = {
            "url": url,
            "mood": mood,
            "character": (character or "Touhou")[:60],
            "note": (note or "")[:140],
            "added_by": (added_by or "user")[:60],
            "ts": time.time(),
        }
        self.curated_gifs.append(entry)
        self._curated_url_set.add(url)
        while len(self.curated_gifs) > MAX_CURATED_GIFS:
            old = self.curated_gifs.pop(0)
            self._curated_url_set.discard(old.get("url", ""))
        self._save_curated_store()
        return True

    # ---------- TẢI ẢNH / GIẢI MÃ LINK TENOR / GIPHY ----------
    async def _download_bytes_limited(self, url: str) -> Optional[Tuple[bytes, str]]:
        """Tải theo stream, ngắt ngay nếu quá 6 MB để không bao giờ tràn RAM."""
        try:
            session = await self._get_session()
            async with session.get(url, allow_redirects=True) as resp:
                if resp.status != 200:
                    return None
                ctype = (resp.headers.get("Content-Type") or "").lower()
                clen = resp.headers.get("Content-Length")
                if clen and clen.isdigit() and int(clen) > MAX_MEDIA_BYTES:
                    return None
                buf = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    buf.extend(chunk)
                    if len(buf) > MAX_MEDIA_BYTES:
                        return None
                return bytes(buf), ctype
        except Exception:
            return None

    async def _resolve_gif_page_to_direct_url(self, page_url: str) -> Optional[str]:
        """Chuyển link trang tenor.com/view/... hoặc giphy.com/... sang URL .gif trực tiếp."""
        low = page_url.lower()
        if low.split("?")[0].endswith(".gif"):
            return page_url

        if "giphy.com/gifs/" in low:
            # https://giphy.com/gifs/slug-ID -> https://media.giphy.com/media/ID/giphy.gif
            slug = page_url.rstrip("/").split("/")[-1]
            gid = slug.split("-")[-1]
            if gid and gid.isalnum():
                return f"https://media.giphy.com/media/{gid}/giphy.gif"

        if "tenor.com/view/" in low or "tenor.com/" in low:
            try:
                session = await self._get_session()
                async with session.get(page_url, allow_redirects=True) as resp:
                    if resp.status != 200:
                        return None
                    # Chỉ đọc tối đa 250 KB HTML đầu
                    raw = await resp.content.read(256 * 1024)
                html = raw.decode("utf-8", errors="ignore")
                m = TENOR_GIF_META_RE.search(html)
                if m:
                    return m.group(0)
                og = OG_IMAGE_RE.search(html)
                if og and og.group(1).startswith("http"):
                    return og.group(1)
            except Exception:
                return None

        return None

    def _collect_media_candidates(
        self, message: discord.Message
    ) -> List[Tuple[str, bool, str]]:
        """
        Thu thập tối đa MAX_MEDIA_PER_MSG ứng viên (download_url, is_gif_hint, canonical_url)
        từ attachments, embeds, stickers và URL trong nội dung tin nhắn.
        """
        candidates: List[Tuple[str, bool, str]] = []
        seen: set[str] = set()

        def _push(dl_url: str, is_gif: bool, canonical: str) -> None:
            if not dl_url or dl_url in seen or len(candidates) >= MAX_MEDIA_PER_MSG:
                return
            seen.add(dl_url)
            candidates.append((dl_url, is_gif, canonical))

        # 1. File đính kèm trực tiếp
        for att in message.attachments:
            ctype = (att.content_type or "").lower()
            fname = (att.filename or "").lower()
            if ctype == "image/gif" or fname.endswith(".gif"):
                _push(att.url, True, att.url)
            elif ctype.startswith("image/") or fname.endswith(IMAGE_EXTS):
                _push(att.url, False, att.url)

        # 2. URL trong nội dung tin nhắn (Tenor, Giphy, link ảnh/GIF trực tiếp)
        for u in URL_RE.findall(message.content or ""):
            u_clean = u.rstrip(").,!?;]")
            low_path = urlparse(u_clean).path.lower()
            low_host = urlparse(u_clean).netloc.lower()
            if "tenor.com" in low_host or "giphy.com" in low_host:
                _push(u_clean, True, u_clean)
            elif low_path.endswith(GIF_EXTS):
                _push(u_clean, True, u_clean)
            elif low_path.endswith(IMAGE_EXTS):
                _push(u_clean, False, u_clean)

        # 3. Embeds do Discord tự unfurl (Tenor/Giphy/ảnh link)
        if len(candidates) < MAX_MEDIA_PER_MSG:
            for emb in message.embeds:
                canon = emb.url or ""
                if emb.image and emb.image.url:
                    iu = emb.image.url
                    is_g = ".gif" in iu.lower() or "tenor.com" in canon.lower() or "giphy.com" in canon.lower()
                    _push(iu, is_g, canon or iu)
                elif emb.thumbnail and emb.thumbnail.url:
                    tu = emb.thumbnail.url
                    is_g = ".gif" in tu.lower() or "tenor.com" in canon.lower() or "giphy.com" in canon.lower()
                    _push(tu, is_g, canon or tu)

        # 4. Sticker tĩnh (PNG)
        if len(candidates) < MAX_MEDIA_PER_MSG:
            for st in message.stickers:
                if getattr(st, "format", None) in (
                    discord.StickerFormatType.png,
                    discord.StickerFormatType.apng,
                    discord.StickerFormatType.gif,
                ):
                    _push(st.url, st.format == discord.StickerFormatType.gif, st.url)

        return candidates

    async def extract_vision_media(
        self, message: discord.Message
    ) -> List[ExtractedMedia]:
        """
        Tải và chuyển đổi ảnh/GIF trong tin nhắn (hoặc tin nhắn đang được reply nếu tin hiện tại không có ảnh)
        thành JPEG/filmstrip trong RAM để đưa thẳng cho Gemini Vision.
        """
        candidates = self._collect_media_candidates(message)

        # Nếu tin hiện tại không có ảnh/GIF nhưng đang reply vào 1 tin nhắn có ảnh/GIF -> đọc luôn tin đó!
        if not candidates and message.reference is not None:
            ref_msg = message.reference.resolved
            if isinstance(ref_msg, discord.Message):
                candidates = self._collect_media_candidates(ref_msg)

        if not candidates:
            return []

        results: List[ExtractedMedia] = []
        for dl_url, is_gif_hint, canonical in candidates[:MAX_MEDIA_PER_MSG]:
            fetch_url = dl_url
            resolved_direct_gif: Optional[str] = None
            if is_gif_hint and not urlparse(dl_url).path.lower().endswith(".gif"):
                resolved_direct_gif = await self._resolve_gif_page_to_direct_url(dl_url)
                if resolved_direct_gif:
                    fetch_url = resolved_direct_gif

            dl = await self._download_bytes_limited(fetch_url)
            if dl is None:
                continue
            raw_bytes, ctype = dl
            if not (ctype.startswith("image/") or ctype == "application/octet-stream" or is_gif_hint):
                continue

            processed = await asyncio.to_thread(
                _process_media_sync, raw_bytes, is_gif_hint or ("gif" in ctype)
            )
            if processed is None:
                continue
            jpeg_bytes, is_anim_gif, n_frames = processed

            # Ưu tiên giữ URL trực tiếp .gif (media.tenor.com / safebooru / giphy) nếu giải mã được
            best_url = resolved_direct_gif or canonical or dl_url
            perm = is_permanent_gif_url(best_url)
            hint = (
                f"Ảnh động GIF ({n_frames} khung hình, đã ghép 4 khung tiêu biểu 1→4)"
                if is_anim_gif
                else "Hình ảnh tĩnh"
            )
            results.append(
                ExtractedMedia(
                    jpeg_bytes=jpeg_bytes,
                    is_gif=is_anim_gif or is_gif_hint,
                    frame_count=n_frames,
                    source_url=best_url,
                    is_permanent_url=perm,
                    caption_hint=hint,
                )
            )
        return results

    @staticmethod
    def build_vision_parts(media_list: List[ExtractedMedia]) -> Tuple[List[types.Part], str]:
        """Tạo danh sách types.Part.from_bytes và dòng hướng dẫn ngắn cho Gemini."""
        if not media_list:
            return [], ""
        parts: List[types.Part] = []
        notes: List[str] = []
        for idx, m in enumerate(media_list, 1):
            parts.append(types.Part.from_bytes(data=m.jpeg_bytes, mime_type="image/jpeg"))
            if m.is_gif:
                notes.append(
                    f"Media #{idx}: Ảnh động GIF (được ghép thành lưới khung hình đánh số 1→4 theo trình tự thời gian để bạn thấy chuyển động & cảm xúc)."
                )
            else:
                notes.append(f"Media #{idx}: Hình ảnh tĩnh do người chơi gửi.")
        system_note = (
            "\n[HỆ THỐNG THỊ GIÁC: Người dùng có gửi kèm hình ảnh/GIF sau: "
            + " ".join(notes)
            + " Hãy quan sát kỹ chi tiết, chữ viết, nhân vật hoặc hành động trong hình/GIF và phản hồi tự nhiên đúng tính cách Hakurei Reimu!]"
        )
        return parts, system_note

    # ---------- AI ĐỌC & CHỌN LỌC GIF NGƯỜI DÙNG GỬI ----------
    async def evaluate_gif_for_curation(
        self, media: ExtractedMedia
    ) -> Optional[Dict[str, Any]]:
        """Nhờ Gemini Vision xem 4 khung hình GIF và quyết định có lưu vào kho Touhou hay không."""
        ask_gemini_fn: Optional[Callable] = getattr(self.bot, "ask_gemini_fn", None)
        if ask_gemini_fn is None:
            return None

        prompt = (
            "Hãy quan sát hình ảnh / lưới khung hình GIF này và trả về DUY NHẤT 1 JSON hợp lệ "
            "(không giải thích thêm, không markdown) theo đúng schema:\n"
            '{"is_touhou": true/false, "is_sfw": true/false, "quality": "good" hoặc "bad", '
            '"mood": "tea_chill"|"angry_sassy"|"happy_smug"|"shy_blush"|"battle_danmaku"|"shocked"|"general", '
            '"character": "tên nhân vật Touhou nếu có hoặc unknown", "note": "mô tả rất ngắn tiếng Việt dưới 12 từ"}\n'
            "Quy tắc:\n"
            "- is_touhou=true nếu là nhân vật/fumo/cảnh thuộc Touhou Project (Reimu, Marisa, Cirno, Sakuya, Remilia, Flandre, Suika, Sanae, Yukari, Patchouli, Youmu, Yuyuko, Koishi, Reisen, Aya, v.v.).\n"
            "- is_sfw=false nếu có nội dung 18+, hở hang quá mức, máu me/kinh dị.\n"
            "- quality='bad' nếu ảnh quá mờ, lỗi, hoặc chỉ toàn chữ quảng cáo."
        )
        contents = [
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(text=prompt),
                    types.Part.from_bytes(data=media.jpeg_bytes, mime_type="image/jpeg"),
                ],
            )
        ]
        try:
            text, ok = await ask_gemini_fn(
                contents,
                "Bạn là bộ lọc kiểm duyệt và phân loại GIF Touhou Project chính xác, chỉ xuất JSON.",
                temperature=0.1,
                top_p=0.9,
            )
            if not ok or not text:
                return None
            return _parse_json_block(text)
        except Exception:
            return None

    async def _background_curate_gif(self, media: ExtractedMedia, author_name: str) -> None:
        url = media.source_url
        if (
            not url
            or not media.is_permanent_url
            or url in self._curated_url_set
            or url in self._curating_inflight
        ):
            return
        self._curating_inflight.add(url)
        try:
            verdict = await self.evaluate_gif_for_curation(media)
            if not verdict:
                return
            if (
                verdict.get("is_touhou") is True
                and verdict.get("is_sfw") is True
                and verdict.get("quality", "good") == "good"
            ):
                mood = str(verdict.get("mood") or "general")
                char = str(verdict.get("character") or "Touhou")
                note = str(verdict.get("note") or "")
                added = self._add_curated_gif(url, mood, char, note, author_name)
                if added:
                    print(
                        f"🎞️ [GIF CURATED] Đã chọn lọc & lưu GIF ({char} | {mood}): {note}",
                        flush=True,
                    )
        finally:
            self._curating_inflight.discard(url)

    # ---------- NGUỒN RANDOM GIF TOUHOU (KHO CHỌN LỌC -> TENOR -> SAFEBOORU) ----------
    async def _fetch_tenor_touhou_gif(
        self, mood: str, exclude: set[str]
    ) -> Optional[str]:
        if not TENOR_API_KEY:
            return None
        query = TENOR_MOOD_QUERIES.get(mood, TENOR_MOOD_QUERIES["general"])
        try:
            session = await self._get_session()
            params = {
                "q": query,
                "key": TENOR_API_KEY,
                "limit": "25",
                "media_filter": "gif,tinygif",
                "contentfilter": "medium",
            }
            async with session.get(TENOR_API, params=params) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
            results = data.get("results") or []
            urls: List[str] = []
            for item in results:
                mf = item.get("media_formats") or {}
                u = (mf.get("gif") or mf.get("tinygif") or {}).get("url")
                if u and u not in exclude:
                    urls.append(u)
            return random.choice(urls) if urls else None
        except Exception:
            return None

    async def _fetch_danbooru_touhou_gif(
        self, mood: str, exclude: set[str]
    ) -> Optional[str]:
        """Danbooru public JSON API (không cần key, CDN cdn.donmai.us siêu nhanh & tương thích Render)."""
        tag_choices = DANBOORU_MOOD_TAGS.get(mood, DANBOORU_MOOD_TAGS["general"])
        tag = random.choice(tag_choices)

        now = time.time()
        cached = self._danbooru_cache.get(tag)
        pool: List[str] = []
        if cached and (now - cached[0]) < SAFEBOORU_CACHE_TTL and cached[1]:
            pool = cached[1]
        else:
            try:
                session = await self._get_session()
                params = {
                    "tags": tag,
                    "limit": "40",
                    "page": str(random.randint(1, 3)),
                }
                async with session.get(DANBOORU_API, params=params) as resp:
                    if resp.status == 200:
                        posts = await resp.json(content_type=None)
                        if isinstance(posts, list):
                            for p in posts:
                                if p.get("rating") != "g":
                                    continue
                                u = str(p.get("file_url") or "")
                                if not u.lower().endswith(".gif"):
                                    continue
                                if int(p.get("file_size") or 0) > 6_000_000:
                                    continue
                                p_tags = set(str(p.get("tag_string") or "").lower().split())
                                if p_tags & SAFEBOORU_BLOCKED_TAGS:
                                    continue
                                pool.append(u)
                    else:
                        print(f"⚠️ [GIF] Danbooru HTTP {resp.status} ({tag})", flush=True)
                if pool:
                    self._danbooru_cache[tag] = (now, pool)
                    if len(self._danbooru_cache) > 15:
                        oldest = min(self._danbooru_cache, key=lambda k: self._danbooru_cache[k][0])
                        self._danbooru_cache.pop(oldest, None)
            except Exception as e:
                print(f"⚠️ [GIF] Danbooru lỗi: {type(e).__name__}: {e}", flush=True)
                pool = []

        fresh = [u for u in pool if u not in exclude]
        candidates = fresh or pool
        return random.choice(candidates) if candidates else None

    async def _fetch_safebooru_touhou_gif(
        self, mood: str, exclude: set[str], _is_fallback: bool = False
    ) -> Optional[str]:
        tag_choices = SAFEBOORU_MOOD_TAGS.get(mood, SAFEBOORU_MOOD_TAGS["general"])
        tag = "touhou animated_gif" if _is_fallback else random.choice(tag_choices)

        now = time.time()
        cached = self._safebooru_cache.get(tag)
        pool: List[str] = []
        if cached and (now - cached[0]) < SAFEBOORU_CACHE_TTL and cached[1]:
            pool = cached[1]
        else:
            try:
                session = await self._get_session()
                pid = random.randint(0, 2) if tag == "touhou animated_gif" else 0
                params = {
                    "page": "dapi",
                    "s": "post",
                    "q": "index",
                    "json": "1",
                    "limit": "45",
                    "pid": str(pid),
                    "tags": tag,
                }
                async with session.get(SAFEBOORU_API, params=params) as resp:
                    if resp.status == 200:
                        raw_txt = await resp.text()
                        posts = json.loads(raw_txt) if raw_txt.strip() else []
                        if isinstance(posts, list):
                            for p in posts:
                                img_name = str(p.get("image") or "")
                                if not img_name.lower().endswith(".gif"):
                                    continue
                                p_tags = set(str(p.get("tags") or "").lower().split())
                                if p_tags & SAFEBOORU_BLOCKED_TAGS:
                                    continue
                                w = int(p.get("width") or 0)
                                h = int(p.get("height") or 0)
                                if w > 1200 or h > 1200:
                                    continue
                                u = p.get("file_url") or (
                                    f"https://safebooru.org/images/{p.get('directory')}/{img_name}"
                                )
                                if u.startswith("http"):
                                    pool.append(u)
                    else:
                        print(f"⚠️ [GIF] Safebooru HTTP {resp.status} ({tag})", flush=True)
                if pool:
                    self._safebooru_cache[tag] = (now, pool)
                    if len(self._safebooru_cache) > 20:
                        oldest = min(self._safebooru_cache, key=lambda k: self._safebooru_cache[k][0])
                        self._safebooru_cache.pop(oldest, None)
            except Exception as e:
                print(f"⚠️ [GIF] Safebooru lỗi: {type(e).__name__}: {e}", flush=True)
                pool = []

        if not pool and not _is_fallback and tag != "touhou animated_gif":
            return await self._fetch_safebooru_touhou_gif("general", exclude, _is_fallback=True)

        fresh = [u for u in pool if u not in exclude]
        candidates = fresh or pool
        return random.choice(candidates) if candidates else None

    async def pick_touhou_gif(
        self, channel_id: int, mood: str = "general"
    ) -> Optional[str]:
        """Chọn 1 GIF Touhou hợp tâm trạng và tránh lặp lại 15 GIF gần nhất của kênh."""
        recent = self._recent_gifs.setdefault(channel_id, deque(maxlen=15))
        exclude = set(recent)

        chosen: Optional[str] = None

        # 1. Ưu tiên kho GIF Touhou đã được AI chọn lọc (65% xác suất nếu có GIF phù hợp)
        if self.curated_gifs and random.random() < 0.65:
            same_mood = [
                g["url"] for g in self.curated_gifs
                if g.get("mood") == mood and g["url"] not in exclude
            ]
            if same_mood:
                chosen = random.choice(same_mood)
            else:
                any_curated = [g["url"] for g in self.curated_gifs if g["url"] not in exclude]
                if any_curated:
                    chosen = random.choice(any_curated)

        # 2. Tenor API v2 (nếu có TENOR_API_KEY)
        if chosen is None and TENOR_API_KEY:
            chosen = await self._fetch_tenor_touhou_gif(mood, exclude)

        # 3. Danbooru API (ổn định nhất trên IP cloud/Render, CDN cdn.donmai.us)
        if chosen is None:
            chosen = await self._fetch_danbooru_touhou_gif(mood, exclude)

        # 4. Safebooru API miễn phí không cần key
        if chosen is None:
            chosen = await self._fetch_safebooru_touhou_gif(mood, exclude)

        # 5. Fallback cuối: kho chọn lọc hoặc danh sách Touhou GIF dự phòng tích hợp sẵn (không bao giờ None)
        if chosen is None and self.curated_gifs:
            chosen = random.choice(self.curated_gifs)["url"]
        if chosen is None and BUILTIN_TOUHOU_GIFS:
            fresh_builtin = [u for u in BUILTIN_TOUHOU_GIFS if u not in exclude]
            chosen = random.choice(fresh_builtin or BUILTIN_TOUHOU_GIFS)

        if chosen:
            recent.append(chosen)
            if len(self._recent_gifs) > 300:
                for k in list(self._recent_gifs)[:100]:
                    self._recent_gifs.pop(k, None)
        return chosen

    async def send_gif_to_channel(
        self, channel: discord.abc.Messageable, gif_url: str
    ) -> None:
        is_blocked_fn = getattr(self.bot, "is_discord_blocked_fn", None)
        if is_blocked_fn and is_blocked_fn():
            return
        handle_err_fn = getattr(self.bot, "handle_http_error_fn", None)
        try:
            low_path = urlparse(gif_url).path.lower()
            if low_path.endswith(".gif"):
                embed = discord.Embed(color=0xDC2626)
                embed.set_image(url=gif_url)
                await channel.send(embed=embed, allowed_mentions=SAFE_MENTIONS)
            else:
                # Link Tenor/Giphy dạng trang -> gửi thẳng để Discord tự dựng trình phát GIF
                await channel.send(gif_url, allowed_mentions=SAFE_MENTIONS)
        except discord.HTTPException as e:
            if handle_err_fn:
                handle_err_fn(e)
        except Exception as e:
            print(f"⚠️ [GIF SEND] Không gửi được GIF: {e}", flush=True)

    # ---------- HOOK GỌI SAU MỖI LẦN REIMU TRẢ LỜI ----------
    async def after_reimu_reply(
        self,
        message: discord.Message,
        reply_text: str,
        extracted_media: List[ExtractedMedia],
    ) -> None:
        """
        1. Nếu người dùng gửi GIF có URL vĩnh viễn -> chạy nền AI đọc & chọn lọc vào kho Touhou.
        2. Đếm lượt trả lời của Reimu theo kênh: cứ mỗi 2-3 tin nhắn tự gửi 1 random GIF Touhou hợp tâm trạng!
        """
        # 1. Chọn lọc GIF người dùng gửi ở chế độ nền (không làm chậm chat)
        if self.auto_curate_enabled and extracted_media:
            for m in extracted_media:
                if m.is_gif and m.is_permanent_url and m.source_url not in self._curated_url_set:
                    asyncio.create_task(
                        self._background_curate_gif(m, message.author.display_name)
                    )

        # 2. Đếm chu kỳ 2-3 tin nhắn mỗi kênh để gửi random GIF Touhou
        cid = message.channel.id
        if cid not in self._next_gif_target:
            self._next_gif_target[cid] = random.randint(GIF_MIN_INTERVAL, GIF_MAX_INTERVAL)

        count = self._reply_counter.get(cid, 0) + 1
        target = self._next_gif_target[cid]

        if count >= target:
            self._reply_counter[cid] = 0
            self._next_gif_target[cid] = random.randint(GIF_MIN_INTERVAL, GIF_MAX_INTERVAL)
            mood = detect_mood_from_text(reply_text)
            gif_url = await self.pick_touhou_gif(cid, mood=mood)
            if gif_url:
                print(f"🎞️ [GIF] Kênh {cid}: gửi Touhou GIF ({mood})", flush=True)
                await asyncio.sleep(0.5)
                await self.send_gif_to_channel(message.channel, gif_url)
            else:
                print(f"⚠️ [GIF] Kênh {cid}: không tìm được GIF nào!", flush=True)
        else:
            self._reply_counter[cid] = count

        # Dọn bộ đếm nếu có quá nhiều kênh để giữ RAM gọn
        if len(self._reply_counter) > 500:
            for k in list(self._reply_counter)[:200]:
                self._reply_counter.pop(k, None)
                self._next_gif_target.pop(k, None)

    # ---------- SLASH COMMANDS QUẢN LÝ & TEST GIF ----------
    @app_commands.command(
        name="touhougif",
        description="Gửi ngay 1 GIF Touhou ngẫu nhiên (hoặc theo tâm trạng)",
    )
    @app_commands.guild_only()
    @app_commands.describe(tam_trang="Chọn tâm trạng GIF muốn xem")
    @app_commands.choices(
        tam_trang=[
            app_commands.Choice(name="🌸 Ngẫu nhiên", value="general"),
            app_commands.Choice(name="🍵 Uống trà / Thư giãn", value="tea_chill"),
            app_commands.Choice(name="💢 Đanh đá / Bực mình", value="angry_sassy"),
            app_commands.Choice(name="😄 Vui vẻ / Cười", value="happy_smug"),
            app_commands.Choice(name="😳 Ngượng ngùng / Đỏ mặt", value="shy_blush"),
            app_commands.Choice(name="✨ Chiến đấu / Danmaku", value="battle_danmaku"),
            app_commands.Choice(name="😲 Bất ngờ / Ngơ ngác", value="shocked"),
        ]
    )
    async def slash_touhougif(
        self,
        interaction: discord.Interaction,
        tam_trang: app_commands.Choice[str] = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("⛩️ Lệnh này chỉ dùng trong server!", ephemeral=True)
            return
        await interaction.response.defer()
        mood = tam_trang.value if tam_trang else "general"
        gif_url = await self.pick_touhou_gif(interaction.channel_id, mood=mood)
        if not gif_url:
            await interaction.followup.send(
                "⛩️ *Reimu lục tung ngăn kéo.* \"Tạm thời không tìm thấy GIF Touhou nào, thử lại lát nữa nhé!\"",
                allowed_mentions=SAFE_MENTIONS,
            )
            return

        if urlparse(gif_url).path.lower().endswith(".gif"):
            embed = discord.Embed(
                title=f"🎞️ Touhou GIF • {MOOD_LABELS.get(mood, mood)}",
                color=0xDC2626,
            )
            embed.set_image(url=gif_url)
            await interaction.followup.send(embed=embed, allowed_mentions=SAFE_MENTIONS)
        else:
            await interaction.followup.send(gif_url, allowed_mentions=SAFE_MENTIONS)

    @app_commands.command(
        name="addgif",
        description="Gửi link GIF để Reimu đọc 4 khung hình và tự chọn lọc vào kho Touhou",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        url="Link GIF (Tenor, Giphy hoặc link .gif trực tiếp)",
        bo_qua_loc="Bỏ qua bước kiểm tra Touhou (chỉ dành cho Admin/Quản lý tin nhắn)",
    )
    async def slash_addgif(
        self,
        interaction: discord.Interaction,
        url: str,
        bo_qua_loc: bool = False,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("⛩️ Lệnh này chỉ dùng trong server!", ephemeral=True)
            return

        url = url.strip()
        if not url.startswith(("http://", "https://")):
            await interaction.response.send_message(
                "❌ Link không hợp lệ! Hãy dán link bắt đầu bằng `https://` (Tenor, Giphy hoặc `.gif`).",
                ephemeral=True,
            )
            return

        if not is_permanent_gif_url(url):
            await interaction.response.send_message(
                "⚠️ Link Discord CDN sẽ tự hết hạn sau 24 giờ! Hãy dùng link **Tenor**, **Giphy**, **Safebooru** hoặc **Imgur** để lưu lâu dài nhé.",
                ephemeral=True,
            )
            return

        if url in self._curated_url_set:
            await interaction.response.send_message(
                "ℹ️ GIF này đã có sẵn trong kho chọn lọc của Reimu rồi!", ephemeral=True
            )
            return

        await interaction.response.defer()

        direct_url = await self._resolve_gif_page_to_direct_url(url) or url
        if direct_url in self._curated_url_set:
            await interaction.followup.send(
                "ℹ️ GIF này đã có sẵn trong kho chọn lọc của Reimu rồi!",
                ephemeral=True,
            )
            return

        dl = await self._download_bytes_limited(direct_url)
        if dl is None:
            await interaction.followup.send(
                "❌ Không tải được GIF từ link này (link hỏng hoặc vượt quá 10 MB).",
                allowed_mentions=SAFE_MENTIONS,
            )
            return
        raw_bytes, _ = dl
        processed = await asyncio.to_thread(_process_media_sync, raw_bytes, True)
        if processed is None:
            await interaction.followup.send(
                "❌ Link này không phải ảnh/GIF hợp lệ!",
                allowed_mentions=SAFE_MENTIONS,
            )
            return

        jpeg_bytes, is_anim, n_frames = processed
        media = ExtractedMedia(
            jpeg_bytes=jpeg_bytes,
            is_gif=is_anim,
            frame_count=n_frames,
            source_url=direct_url,
            is_permanent_url=True,
        )

        # Kiểm tra quyền bỏ qua lọc
        perms = getattr(interaction.user, "guild_permissions", None)
        can_bypass = bo_qua_loc and (
            interaction.user.id == getattr(self.bot, "authorized_admin_id", 0)
            or (perms is not None and (perms.manage_messages or perms.administrator))
        )

        verdict = await self.evaluate_gif_for_curation(media)
        if verdict is None and not can_bypass:
            await interaction.followup.send(
                "⚠️ Gemini tạm thời bận nên chưa thẩm định được GIF này, hãy thử lại sau nhé!",
                allowed_mentions=SAFE_MENTIONS,
            )
            return

        verdict = verdict or {"is_touhou": True, "is_sfw": True, "quality": "good", "mood": "general", "character": "Touhou", "note": "Admin duyệt"}
        is_touhou = bool(verdict.get("is_touhou"))
        is_sfw = bool(verdict.get("is_sfw", True))
        quality = str(verdict.get("quality") or "good")
        mood = str(verdict.get("mood") or "general")
        character = str(verdict.get("character") or "Touhou")
        note = str(verdict.get("note") or "")

        if not is_sfw:
            await interaction.followup.send(
                "⛩️ *Reimu vung gohei gạt phăng tấm GIF.* \"Thứ nhạy cảm thế này đừng hòng nhét vào kho đền Hakurei!\"",
                allowed_mentions=SAFE_MENTIONS,
            )
            return

        if (not is_touhou or quality != "good") and not can_bypass:
            reason = "không phải Touhou Project" if not is_touhou else "chất lượng ảnh kém/nhiễu"
            await interaction.followup.send(
                f"⛩️ *Reimu nheo mắt nhìn kỹ từng khung hình rồi lắc đầu.* "
                f"\"Ta vừa xem qua rồi — GIF này **{reason}** (`{note or 'không rõ'}`), không cho vào kho Touhou đâu!\"",
                allowed_mentions=SAFE_MENTIONS,
            )
            return

        self._add_curated_gif(
            url=direct_url,
            mood=mood,
            character=character,
            note=note,
            added_by=interaction.user.display_name,
        )
        embed = discord.Embed(
            title="✅ Đã duyệt & thêm GIF vào kho Touhou!",
            description=(
                f"👤 **Nhân vật:** `{character}`\n"
                f"🎭 **Tâm trạng:** {MOOD_LABELS.get(mood, mood)}\n"
                f"📝 **AI nhận xét ({n_frames} khung):** {note or 'Đạt chuẩn Touhou SFW'}\n"
                f"📦 **Tổng kho chọn lọc:** `{len(self.curated_gifs)}/{MAX_CURATED_GIFS}` GIF"
            ),
            color=0x10B981,
        )
        if urlparse(direct_url).path.lower().endswith(".gif"):
            embed.set_image(url=direct_url)
        await interaction.followup.send(embed=embed, allowed_mentions=SAFE_MENTIONS)

    @app_commands.command(
        name="gifstatus",
        description="Xem trạng thái kho GIF Touhou chọn lọc và bật/tắt tự động lọc GIF",
    )
    @app_commands.guild_only()
    @app_commands.describe(tu_dong_loc="Bật/tắt tự động đọc & lưu GIF Touhou người dùng gửi khi chat (cần quyền Quản lý)")
    async def slash_gifstatus(
        self,
        interaction: discord.Interaction,
        tu_dong_loc: Optional[bool] = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("⛩️ Lệnh này chỉ dùng trong server!", ephemeral=True)
            return

        if tu_dong_loc is not None:
            perms = getattr(interaction.user, "guild_permissions", None)
            allowed = (
                interaction.user.id == getattr(self.bot, "authorized_admin_id", 0)
                or (perms is not None and (perms.manage_messages or perms.administrator))
            )
            if not allowed:
                await interaction.response.send_message(
                    "❌ Chỉ Admin hoặc người có quyền Quản lý tin nhắn mới đổi được thiết lập này!",
                    ephemeral=True,
                )
                return
            self.auto_curate_enabled = tu_dong_loc

        counts: Dict[str, int] = {k: 0 for k in MOOD_LABELS}
        for g in self.curated_gifs:
            m = g.get("mood", "general")
            counts[m] = counts.get(m, 0) + 1

        mood_summary = "\n".join(
            f"• {MOOD_LABELS[k]}: **{v}**" for k, v in counts.items() if v > 0
        ) or "_Chưa có GIF tự chọn lọc (bot đang dùng nguồn Safebooru Touhou tự động)._"

        sources = ["Kho chọn lọc AI"]
        if TENOR_API_KEY:
            sources.append("Tenor API v2")
        sources.append("Safebooru Touhou API (miễn phí)")

        embed = discord.Embed(
            title="🎞️ Trạng Thái Thị Giác & Kho GIF Touhou",
            description=(
                f"• **Tần suất gửi GIF:** mỗi `{GIF_MIN_INTERVAL}–{GIF_MAX_INTERVAL}` tin nhắn trả lời của Reimu\n"
                f"• **Đọc ảnh & GIF (Gemini Vision):** `Đang bật` (tối đa {MAX_MEDIA_PER_MSG} ảnh/lượt, ≤ 10 MB)\n"
                f"• **Tự động lọc GIF người dùng gửi:** `{'Đang bật' if self.auto_curate_enabled else 'Đang tắt'}`\n"
                f"• **Nguồn GIF:** {' → '.join(sources)}\n"
                f"• **Kho GIF đã duyệt:** `{len(self.curated_gifs)}/{MAX_CURATED_GIFS}` GIF"
            ),
            color=0xDC2626,
        )
        embed.add_field(name="📊 Phân loại theo tâm trạng", value=mood_summary, inline=False)
        embed.set_footer(text="Dùng /addgif <link> để gửi GIF cho Reimu thẩm định, hoặc /touhougif để xem ngay!")
        await interaction.response.send_message(embed=embed, allowed_mentions=SAFE_MENTIONS)

    async def cog_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        orig = getattr(error, "original", error)
        print(f"❌ [MEDIA SLASH ERROR] {type(orig).__name__}: {orig}", flush=True)
        try:
            msg = f"❌ Lỗi lệnh GIF/Media: `{type(orig).__name__}`"
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception:
            pass


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MediaVisionCog(bot))

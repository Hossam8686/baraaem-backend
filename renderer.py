"""
Baraaem — Match Video Renderer
محرك إخراج فيديو المباراة (Backend)

المسؤوليات:
  - توليد الـ overlays (دخلة، نتيجة مستمرة، بطاقات الأهداف، الملخص) بـ Pillow
  - جراحة FFmpeg: دخلة + ماتش بالنتيجة + إعادة سلو موشن في منتصف الماتش (وقت الجول) + ملخص
  - كوديك مضمون للموبايل: libx264 + yuv420p + faststart

يعتمد على أن الموبايل (Flutter) يرفع الفيديو الخام + JSON الأحداث فقط.
"""

import os
import re
import math
import shutil
import subprocess
import tempfile
import requests
from PIL import Image, ImageDraw, ImageFont, ImageFilter

try:
    import arabic_reshaper
    from bidi.algorithm import get_display
    _HAS_AR = True
except Exception:
    _HAS_AR = False

# ── إعدادات الإخراج ───────────────────────────────────────────────────────────
# W,H = مقاس لوحة الـ overlays (مرجع ثابت). VW,VH = مقاس الفيديو النهائي (حسب الجودة).
W, H, FPS = 1280, 720, 30
VW, VH = 1280, 720   # تتغيّر حسب الجودة (set_quality)
_CRF = 21            # جودة الترميز (أقل = أعلى جودة)
FFMPEG = os.environ.get("FFMPEG_BIN", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE_BIN", "ffprobe")


def set_quality(q: str):
    """يضبط مقاس الفيديو النهائي حسب الجودة المطلوبة."""
    global VW, VH, _CRF
    if q in ("high", "1080", "1080p", "fhd"):
        VW, VH, _CRF = 1920, 1080, 20
    elif q in ("max", "1440", "2k"):
        VW, VH, _CRF = 2560, 1440, 20
    else:  # normal / 720p
        VW, VH, _CRF = 1280, 720, 21

_FONT_DIR = os.path.join(os.path.dirname(__file__), "fonts")

# مرشّحات الخط (يدعم العربي) — أول ملف موجود يُستخدم
_BOLD_CANDIDATES = [
    os.path.join(_FONT_DIR, "Cairo-Bold.ttf"),                              # لو المستخدم أضافه
    "/usr/share/fonts/truetype/hosny-amiri/Amiri-Bold.ttf",                  # fonts-hosny-amiri
    "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",               # fonts-noto-core
    "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
    "/usr/share/fonts/truetype/kacst/KacstOne.ttf",                          # fonts-kacst
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",                  # لاتيني احتياطي
    "C:/Windows/Fonts/arialbd.ttf",                                          # ويندوز محلياً
]
_REG_CANDIDATES = [
    os.path.join(_FONT_DIR, "Cairo-Regular.ttf"),
    "/usr/share/fonts/truetype/hosny-amiri/Amiri-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
    "/usr/share/fonts/truetype/kacst/KacstOne.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/arial.ttf",
]


def _first_font(candidates):
    for p in candidates:
        if os.path.exists(p):
            return p
    return None


FONT_BOLD = _first_font(_BOLD_CANDIDATES)
FONT_REG = _first_font(_REG_CANDIDATES) or FONT_BOLD


# ── أدوات نصّ عربي ─────────────────────────────────────────────────────────────
def ar(text: str) -> str:
    """يعيد تشكيل النص العربي ليُرسم صحيحاً في Pillow."""
    if not text:
        return ""
    if _HAS_AR:
        try:
            return get_display(arabic_reshaper.reshape(text))
        except Exception:
            return text
    return text


def font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont:
    path = (FONT_BOLD if bold else FONT_REG)
    if path:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            pass
    try:
        return ImageFont.load_default(size)
    except Exception:
        return ImageFont.load_default()


def hex_color(c: str, default=(27, 94, 32)):
    if not c:
        return default
    c = c.lstrip("#")
    if len(c) == 8:  # ARGB/RGBA من فلاتر (0xAARRGGBB)
        c = c[2:]
    try:
        return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))
    except Exception:
        return default


def abbr(name: str) -> str:
    name = (name or "").strip()
    if not name:
        return "FC"
    parts = name.split()
    if len(parts) >= 2:
        return (parts[0][:1] + parts[1][:2]).upper()
    return name[:3].upper()


def _text_centered(draw, cx, y, text, fnt, fill, shadow=True):
    bbox = draw.textbbox((0, 0), text, font=fnt)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    x = cx - tw / 2
    if shadow:
        draw.text((x + 2, y + 2), text, font=fnt, fill=(0, 0, 0, 160))
    draw.text((x, y), text, font=fnt, fill=fill)
    return th


def _circle_photo(path, size, border=(255, 255, 255), bw=4, fallback_color=(40, 40, 40)):
    """يقصّ صورة دائرية بحافة."""
    base = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size, size), fill=255)
    if path and os.path.exists(path):
        try:
            ph = Image.open(path).convert("RGBA").resize((size, size))
            base.paste(ph, (0, 0), mask)
        except Exception:
            ImageDraw.Draw(base).ellipse((0, 0, size, size), fill=fallback_color + (255,))
    else:
        ImageDraw.Draw(base).ellipse((0, 0, size, size), fill=fallback_color + (255,))
    d = ImageDraw.Draw(base)
    d.ellipse((bw // 2, bw // 2, size - bw // 2, size - bw // 2), outline=border, width=bw)
    return base


# ════════════════════════════════════════════════════════════════════════════
#  مولّدات الـ Overlays (PNG شفاف بحجم الإطار)
# ════════════════════════════════════════════════════════════════════════════

def render_scoreboard(team_a, color_a, team_b, color_b, score_a, score_b, minute=None):
    """بار البث (الركن العلوي الأيسر) — شفاف بحجم الإطار."""
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    x, y, h = 24, 22, 50
    fnt_abbr = font(24)
    fnt_score = font(30)

    aw = 78  # عرض تبويب الفريق
    sw = 52  # عرض خانة النتيجة
    total = aw * 2 + sw * 2 + (70 if minute is not None else 0)

    # خلفية النتيجة (وسط أسود)
    d.rounded_rectangle((x, y, x + total, y + h), radius=6, fill=(0, 0, 0, 210))
    cx = x
    # تبويب A
    d.rectangle((cx, y, cx + aw, y + h), fill=color_a + (255,))
    _text_centered(d, cx + aw / 2, y + 12, ar(abbr(team_a)), fnt_abbr, (255, 255, 255), shadow=False)
    cx += aw
    # نتيجة A
    _text_centered(d, cx + sw / 2, y + 8, str(score_a), fnt_score, (255, 255, 255), shadow=False)
    cx += sw
    # نتيجة B
    _text_centered(d, cx + sw / 2, y + 8, str(score_b), fnt_score, (255, 255, 255), shadow=False)
    cx += sw
    # تبويب B
    d.rectangle((cx, y, cx + aw, y + h), fill=color_b + (255,))
    _text_centered(d, cx + aw / 2, y + 12, ar(abbr(team_b)), fnt_abbr, (255, 255, 255), shadow=False)
    cx += aw
    if minute is not None:
        d.rounded_rectangle((cx, y, cx + 70, y + h), radius=6, fill=(255, 215, 0, 255))
        _text_centered(d, cx + 35, y + 14, f"{minute}'", font(22), (0, 0, 0), shadow=False)
    return img


def render_goal_card(scorer_name, scorer_number, photo_path, team_color, team_name=""):
    """بطاقة الهدف (وسط الشاشة) — GOAL + صورة واسم ورقم اللاعب."""
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # GOAL
    fnt_goal = font(96)
    _text_centered(d, W / 2, H * 0.18, "GOAL!", fnt_goal, (255, 215, 0))

    has_scorer = bool(scorer_name) or bool(photo_path) or bool(scorer_number)
    cy = int(H * 0.42)
    if has_scorer:
        # بطاقة سفلية
        card_w, card_h = 560, 150
        cx = (W - card_w) // 2
        d.rounded_rectangle((cx, cy, cx + card_w, cy + card_h), radius=16, fill=(0, 0, 0, 170),
                            outline=team_color + (255,), width=3)
        # صورة دائرية
        ph = _circle_photo(photo_path, 110, border=(255, 255, 255), bw=3,
                           fallback_color=team_color)
        img.paste(ph, (cx + 20, cy + 20), ph)
        tx = cx + 150
        if scorer_number:
            d.text((tx, cy + 22), f"#{scorer_number}", font=font(28), fill=(255, 215, 0))
        d.text((tx, cy + 58), ar(scorer_name or team_name or "اللاعب"),
               font=font(38), fill=(255, 255, 255))
    else:
        d.rounded_rectangle((W / 2 - 160, cy, W / 2 + 160, cy + 60), radius=8,
                            fill=team_color + (255,))
        _text_centered(d, W / 2, cy + 12, ar(team_name or "هدف"), font(34), (255, 255, 255), shadow=False)
    return img


def render_replay_badge():
    """شارة (إعادة / REPLAY) أعلى اليمين + شريط سفلي."""
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    bw, bh = 170, 46
    x, y = W - bw - 24, 22
    d.rounded_rectangle((x, y, x + bw, y + bh), radius=8, fill=(200, 0, 60, 230))
    # نقطة + نص
    d.ellipse((x + 14, y + bh / 2 - 7, x + 28, y + bh / 2 + 7), fill=(255, 255, 255))
    d.text((x + 38, y + 10), "REPLAY", font=font(22), fill=(255, 255, 255))
    return img


def _intro_bg_image(img, bg_image_path):
    """يضع صورة المستخدم كخلفية (ملء الإطار) مع تعتيم للقراءة. يرجّع الصورة الجديدة."""
    bg = Image.open(bg_image_path).convert("RGBA")
    scale = max(W / bg.width, H / bg.height)
    bg = bg.resize((max(1, int(bg.width * scale)), max(1, int(bg.height * scale))))
    ox = (bg.width - W) // 2
    oy = (bg.height - H) // 2
    bg = bg.crop((ox, oy, ox + W, oy + H))
    img.paste(bg, (0, 0))
    # تعتيم متدرّج (أغمق فوق وتحت للنصوص)
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    od.rectangle((0, 0, W, int(H * 0.30)), fill=(5, 8, 15, 170))
    od.rectangle((0, int(H * 0.30), W, int(H * 0.70)), fill=(5, 8, 15, 90))
    od.rectangle((0, int(H * 0.70), W, H), fill=(5, 8, 15, 175))
    return Image.alpha_composite(img, overlay)


def render_intro(team_a, color_a, logo_a, team_b, color_b, logo_b, text, style=0,
                 half="الشوط الأول", bg_image_path=None):
    """دخلة كاملة الإطار (صورة مخصّصة أو Champions / Cinematic / Classic)."""
    img = Image.new("RGBA", (W, H), (0, 0, 0, 255))
    d = ImageDraw.Draw(img)
    accent = (255, 215, 0)
    used_image = False

    if bg_image_path and os.path.exists(bg_image_path):
        try:
            img = _intro_bg_image(img, bg_image_path)
            d = ImageDraw.Draw(img)
            used_image = True
        except Exception as e:
            print("intro bg image failed:", e)

    if not used_image:
        if style == 1:  # Cinematic
            d.rectangle((0, 0, W, H), fill=(5, 5, 5))
            d.rectangle((0, 0, W, 50), fill=(0, 0, 0))
            d.rectangle((0, H - 50, W, H), fill=(0, 0, 0))
        elif style == 2:  # Classic green
            for i in range(H):
                g = int(20 + 60 * (1 - abs(i - H / 2) / (H / 2)))
                d.line((0, i, W, i), fill=(13, g, 18))
            d.ellipse((40 - 6, 28 - 6, 40 + 6, 28 + 6), fill=(220, 0, 0))
            d.text((58, 18), "LIVE", font=font(22), fill=(255, 255, 255))
        else:  # Champions (افتراضي)
            for i in range(H):
                t = i / H
                r = int(8 + 14 * (1 - t)); g = int(20 + 30 * (1 - t)); b = int(50 + 50 * (1 - t))
                d.line((0, i, W, i), fill=(r, g, b))

    # العنوان
    _text_centered(d, W / 2, 90, ar(text or "براعم"), font(34, bold=True), (255, 235, 180))

    # الشعارات + VS
    logo_size = 130
    la = _circle_photo(logo_a, logo_size, border=color_a, bw=4, fallback_color=color_a)
    lb = _circle_photo(logo_b, logo_size, border=color_b, bw=4, fallback_color=color_b)
    gap = 170
    cy = int(H * 0.34)
    img.paste(la, (int(W / 2 - gap - logo_size), cy), la)
    img.paste(lb, (int(W / 2 + gap), cy), lb)
    # VS
    d.rounded_rectangle((W / 2 - 55, cy + 30, W / 2 + 55, cy + 100), radius=6, fill=accent)
    _text_centered(d, W / 2, cy + 42, "VS", font(46), (10, 20, 40), shadow=False)
    # أسماء الفرق
    _text_centered(d, int(W / 2 - gap - logo_size / 2), cy + logo_size + 12, ar(team_a), font(28), color_a)
    _text_centered(d, int(W / 2 + gap + logo_size / 2), cy + logo_size + 12, ar(team_b), font(28), color_b)
    # الشوط
    _text_centered(d, W / 2, int(H * 0.82), ar(half), font(24), accent)
    _text_centered(d, W / 2, H - 44, "BARAAEM", font(18, bold=False), (255, 255, 255, 90), shadow=False)
    return img


def render_summary_title():
    img = Image.new("RGBA", (W, H), (0, 0, 0, 235))
    d = ImageDraw.Draw(img)
    _text_centered(d, W / 2, H * 0.32, "⚽", font(90), (255, 255, 255))
    d.rounded_rectangle((W / 2 - 200, H * 0.5, W / 2 + 200, H * 0.5 + 80), radius=8, fill=(255, 215, 0))
    _text_centered(d, W / 2, H * 0.5 + 16, ar("ملخص الأهداف"), font(48), (0, 0, 0), shadow=False)
    return img


# ════════════════════════════════════════════════════════════════════════════
#  أدوات FFmpeg
# ════════════════════════════════════════════════════════════════════════════

def run(cmd):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0:
        raise RuntimeError("ffmpeg error:\n" + p.stderr.decode(errors="ignore")[-1500:])
    return p


def probe_duration(path):
    try:
        out = subprocess.check_output([
            FFPROBE, "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", path
        ])
        return float(out.decode().strip())
    except Exception:
        return 0.0


def _norm():
    """تطبيع الفيديو لمقاس الجودة الحالي (VW×VH)."""
    return (f"scale={VW}:{VH}:force_original_aspect_ratio=decrease,"
            f"pad={VW}:{VH}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={FPS},format=yuv420p")


def _scale_ov(label_in, label_out):
    """تكبير الـ overlay (1280×720) لمقاس الفيديو الحالي."""
    return f"[{label_in}]scale={VW}:{VH}[{label_out}]"


def _enc():
    """إعدادات الترميز (libx264 متوافق مع الموبايل + CRF حسب الجودة)."""
    return ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-profile:v", "high", "-level", "4.2", "-crf", str(_CRF), "-an"]


def clip_intro(png, out, dur=4.5):
    run([FFMPEG, "-y", "-loop", "1", "-i", png, "-t", f"{dur}",
         "-vf", f"scale={VW}:{VH},fade=t=in:st=0:d=0.5,fade=t=out:st={dur-0.5}:d=0.5,fps={FPS},format=yuv420p",
         *_enc(), out])


def clip_match(src, start, end, scoreboard_png, out):
    """مقطع ماتش بالنتيجة في الركن."""
    run([FFMPEG, "-y", "-ss", f"{start}", "-to", f"{end}", "-i", src, "-i", scoreboard_png,
         "-filter_complex",
         f"[0:v]{_norm()}[bg];[1:v]scale={VW}:{VH}[o1];[bg][o1]overlay=0:0[v]",
         "-map", "[v]", *_enc(), out])


def clip_replay(src, t, pre, scoreboard_png, goalcard_png, badge_png, out, slow=2.0):
    """إعادة سلو موشن: [t-pre, t] مبطّأة + نتيجة + بطاقة الهدف + شارة REPLAY."""
    start = max(0, t - pre)
    run([FFMPEG, "-y", "-ss", f"{start}", "-to", f"{t}", "-i", src,
         "-i", scoreboard_png, "-i", goalcard_png, "-i", badge_png,
         "-filter_complex",
         f"[0:v]{_norm()},setpts={slow}*PTS[sm];"
         f"[1:v]scale={VW}:{VH}[o1];[2:v]scale={VW}:{VH}[o2];[3:v]scale={VW}:{VH}[o3];"
         f"[sm][o1]overlay=0:0[a];[a][o2]overlay=0:0[b];[b][o3]overlay=0:0[v]",
         "-map", "[v]", *_enc(), out])


def clip_summary_goal(src, t, dur_before, dur_after, scoreboard_png, goalcard_png, out):
    start = max(0, t - dur_before)
    end = t + dur_after
    run([FFMPEG, "-y", "-ss", f"{start}", "-to", f"{end}", "-i", src,
         "-i", scoreboard_png, "-i", goalcard_png,
         "-filter_complex",
         f"[0:v]{_norm()}[bg];[1:v]scale={VW}:{VH}[o1];[2:v]scale={VW}:{VH}[o2];"
         f"[bg][o1]overlay=0:0[a];[a][o2]overlay=0:0[v]",
         "-map", "[v]", *_enc(), out])


def clip_title(png, out, dur=2.5):
    run([FFMPEG, "-y", "-loop", "1", "-i", png, "-t", f"{dur}",
         "-vf", f"scale={VW}:{VH},fps={FPS},format=yuv420p", *_enc(), out])


def concat_clips(clips, out):
    """دمج المقاطع (كلها نفس الكوديك/الأبعاد) — نسخ بدون إعادة ترميز."""
    lst = out + ".txt"
    with open(lst, "w", encoding="utf-8") as f:
        for c in clips:
            f.write(f"file '{os.path.abspath(c)}'\n")
    run([FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", out])
    os.remove(lst)


def grade_filter(effects):
    """يبني سلسلة فلاتر مؤثرات/تدرّج لوني من قائمة الأسماء."""
    if not effects:
        return ""
    fx = set(effects)
    parts = []
    if "cinematic" in fx:
        parts.append("eq=contrast=1.12:saturation=1.12:brightness=0.01")
        parts.append("curves=preset=medium_contrast")
    if "vivid" in fx:
        parts.append("eq=saturation=1.4:contrast=1.06")
    if "warm" in fx:
        parts.append("colorbalance=rm=0.08:gm=0.02:bm=-0.06")
    if "cold" in fx:
        parts.append("colorbalance=rm=-0.06:bm=0.08")
    if "vignette" in fx:
        parts.append("vignette=PI/5")
    if "sharpen" in fx:
        parts.append("unsharp=5:5:0.8:5:5:0.0")
    if "grain" in fx:
        parts.append("noise=alls=8:allf=t")
    return ",".join(parts)


def add_music_and_finalize(video_in, music_path, out, grade=""):
    """يضيف الموسيقى (loop) + مؤثرات لونية ويصدّر النسخة النهائية المتوافقة مع الموبايل."""
    vf = ["-vf", grade] if grade else []
    enc = ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-crf", str(_CRF)]
    if music_path and os.path.exists(music_path):
        run([FFMPEG, "-y", "-i", video_in, "-stream_loop", "-1", "-i", music_path,
             "-map", "0:v", "-map", "1:a", "-shortest", *vf, *enc,
             "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out])
    else:
        run([FFMPEG, "-y", "-i", video_in, *vf, *enc, "-movflags", "+faststart", out])


# ── تنزيل أصول ─────────────────────────────────────────────────────────────────
def download(url, dest):
    if not url:
        return None
    try:
        r = requests.get(url, stream=True, timeout=120)
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(8192):
                f.write(chunk)
        return dest
    except Exception as e:
        print("download failed:", url, e)
        return None


# ════════════════════════════════════════════════════════════════════════════
#  المنسّق الرئيسي — يبني الفيديو النهائي بالكامل
# ════════════════════════════════════════════════════════════════════════════

def render_job(job: dict, progress=lambda s: None) -> str:
    """
    job = {
      video_url, match{team_a{name,color,logo_url}, team_b{...}},
      intro{style,text}, music_url, replays_enabled,
      goals[ {timestamp, team('a'/'b'), scorer_name, scorer_number, scorer_photo_url} ]
    }
    يرجّع مسار ملف الفيديو النهائي.
    """
    work = tempfile.mkdtemp(prefix="baraaem_")
    try:
        set_quality(job.get("quality", "normal"))
        progress("تنزيل الفيديو الخام...")
        src = download(job["video_url"], os.path.join(work, "match.mp4"))
        if not src:
            raise RuntimeError("تعذّر تنزيل الفيديو الخام")
        dur = probe_duration(src)

        m = job.get("match", {})
        ta = m.get("team_a", {}); tb = m.get("team_b", {})
        ta_name = ta.get("name", "الفريق أ"); tb_name = tb.get("name", "الفريق ب")
        ca = hex_color(ta.get("color"), (27, 94, 32))
        cb = hex_color(tb.get("color"), (183, 28, 28))
        logo_a = download(ta.get("logo_url"), os.path.join(work, "la.png"))
        logo_b = download(tb.get("logo_url"), os.path.join(work, "lb.png"))
        music = download(job.get("music_url"), os.path.join(work, "music.mp3"))
        replays = job.get("replays_enabled", True)

        goals = sorted([g for g in job.get("goals", []) if g.get("timestamp") is not None],
                       key=lambda g: g["timestamp"])
        # تنزيل صور اللاعبين
        for i, g in enumerate(goals):
            g["_photo"] = download(g.get("scorer_photo_url"), os.path.join(work, f"sc{i}.png"))

        badge = os.path.join(work, "badge.png")
        render_replay_badge().save(badge)

        clips = []
        idx = 0

        def save_png(im):
            nonlocal idx
            p = os.path.join(work, f"ov{idx}.png"); idx += 1
            im.save(p); return p

        # 1) الدخلة (تدعم صورة خلفية يرفعها المستخدم)
        progress("تجهيز الدخلة...")
        intro_cfg = job.get("intro", {})
        intro_bg = download(intro_cfg.get("image_url"), os.path.join(work, "intro_bg.png"))
        intro_png = save_png(render_intro(
            ar(ta_name), ca, logo_a, ar(tb_name), cb, logo_b,
            intro_cfg.get("text", "براعم"),
            intro_cfg.get("style", 0),
            bg_image_path=intro_bg))
        intro_clip = os.path.join(work, "c_intro.mp4")
        clip_intro(intro_png, intro_clip); clips.append(intro_clip)

        # 2) الماتش + الإعادات في وقتها
        sa = sb = 0
        cursor = 0.0
        cnum = 0
        for g in goals:
            t = float(g["timestamp"])
            # مقطع الماتش حتى الجول (بالنتيجة الحالية)
            if t - cursor > 0.3:
                sb_png = save_png(render_scoreboard(ta_name, ca, tb_name, cb, sa, sb))
                seg = os.path.join(work, f"c_seg{cnum}.mp4"); cnum += 1
                clip_match(src, cursor, t, sb_png, seg); clips.append(seg)

            # تحديث النتيجة بعد الجول
            if g.get("team") == "a":
                sa += 1
            else:
                sb += 1

            # الإعادة (سلو موشن) فوراً بعد الجول
            if replays:
                progress(f"تجهيز إعادة الهدف عند {int(t)}ث...")
                gc = save_png(render_goal_card(
                    g.get("scorer_name"), g.get("scorer_number"), g.get("_photo"),
                    ca if g.get("team") == "a" else cb,
                    ta_name if g.get("team") == "a" else tb_name))
                sb_after = save_png(render_scoreboard(ta_name, ca, tb_name, cb, sa, sb))
                rep = os.path.join(work, f"c_rep{cnum}.mp4"); cnum += 1
                pre = min(10.0, t)  # 10 ثوانٍ قبل الهدف
                clip_replay(src, t, pre, sb_after, gc, badge, rep)
                clips.append(rep)

            cursor = t

        # آخر مقطع ماتش حتى النهاية
        if dur - cursor > 0.3:
            sb_png = save_png(render_scoreboard(ta_name, ca, tb_name, cb, sa, sb))
            seg = os.path.join(work, f"c_seg{cnum}.mp4"); cnum += 1
            clip_match(src, cursor, dur, sb_png, seg); clips.append(seg)

        # 3) ملخص الأهداف في النهاية
        if goals:
            progress("تجهيز ملخص الأهداف...")
            title_png = save_png(render_summary_title())
            title_clip = os.path.join(work, "c_sumtitle.mp4")
            clip_title(title_png, title_clip); clips.append(title_clip)

            ssa = ssb = 0
            for i, g in enumerate(goals):
                t = float(g["timestamp"])
                if g.get("team") == "a":
                    ssa += 1
                else:
                    ssb += 1
                sb_png = save_png(render_scoreboard(ta_name, ca, tb_name, cb, ssa, ssb))
                gc = save_png(render_goal_card(
                    g.get("scorer_name"), g.get("scorer_number"), g.get("_photo"),
                    ca if g.get("team") == "a" else cb,
                    ta_name if g.get("team") == "a" else tb_name))
                sg = os.path.join(work, f"c_sum{i}.mp4")
                clip_summary_goal(src, t, 3.0, 1.5, sb_png, gc, sg)
                clips.append(sg)

        # 4) الدمج + الموسيقى + الإخراج النهائي
        progress("دمج المقاطع...")
        joined = os.path.join(work, "joined.mp4")
        concat_clips(clips, joined)

        progress("إضافة الموسيقى والمؤثرات والإخراج النهائي...")
        out_dir = os.environ.get("OUTPUT_DIR", tempfile.gettempdir())
        os.makedirs(out_dir, exist_ok=True)
        final = os.path.join(out_dir, f"baraaem_final_{os.path.basename(work)}.mp4")
        grade = grade_filter(job.get("effects", []))
        add_music_and_finalize(joined, music, final, grade=grade)
        return final
    finally:
        # نظافة الملفات المؤقتة (نُبقي الناتج النهائي خارج work)
        try:
            shutil.rmtree(work, ignore_errors=True)
        except Exception:
            pass

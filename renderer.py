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
    """يضبط مقاس الفيديو النهائي حسب الجودة المطلوبة.

    ملاحظة: 1440p تحتاج ذاكرة أكبر من الباقة المجانية على Render —
    فبتتحول تلقائياً لـ 1080p إلا لو السيرفر مرقّى (ALLOW_2K=1).
    """
    global VW, VH, _CRF
    allow_2k = os.environ.get("ALLOW_2K") == "1"
    if q in ("high", "1080", "1080p", "fhd"):
        VW, VH, _CRF = 1920, 1080, 20
    elif q in ("max", "1440", "2k"):
        if allow_2k:
            VW, VH, _CRF = 2560, 1440, 20
        else:
            VW, VH, _CRF = 1920, 1080, 19  # أعلى جودة ترميز بدل الدقة الأكبر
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


# أنواع الأحداث: (التسمية العربية، لون الشريط RGB)
_EVENT_STYLES = {
    "substitution": ("تبديل",      (33, 150, 243)),
    "injury":       ("إصابة",      (229, 57, 53)),
    "foul":         ("فاول",       (255, 152, 0)),
    "yellowCard":   ("كارت أصفر",  (253, 216, 53)),
    "redCard":      ("كارت أحمر",  (229, 57, 53)),
    "save":         ("تصدّي",      (38, 198, 218)),
    "chance":       ("فرصة",       (102, 187, 106)),
    "skill":        ("مهارة",      (171, 71, 188)),
    "highlight":    ("لقطة مميزة", (255, 215, 0)),
}


def render_event_banner(ev_type, team_name=None, player_name=None, note=None):
    """شريط حدث سفلي (Lower-Third) بأسلوب البث التلفزيوني — يظهر وقت الحدث."""
    label, color = _EVENT_STYLES.get(ev_type, _EVENT_STYLES["highlight"])
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # سطر التفاصيل (اللاعب / الفريق / الملاحظة)
    detail_parts = [p for p in (player_name, team_name, note) if p]
    detail = " • ".join(detail_parts)

    bh = 86 if detail else 60
    y = H - bh - 36
    x, bw_total = 36, 470

    # شريط جانبي ملوّن + جسم شبه شفاف
    d.rounded_rectangle((x, y, x + bw_total, y + bh), radius=10, fill=(8, 14, 26, 215))
    d.rounded_rectangle((x, y, x + 10, y + bh), radius=5, fill=color + (255,))
    # خط ذهبي رفيع تحت الشريط (لمسة بث)
    d.rectangle((x + 14, y + bh - 4, x + bw_total - 6, y + bh - 2), fill=(255, 215, 0, 200))

    # نوع الحدث
    d.text((x + 26, y + 10), ar(label), font=font(30), fill=color)
    # التفاصيل
    if detail:
        d.text((x + 26, y + 48), ar(detail), font=font(22, bold=False), fill=(255, 255, 255, 235))
    return img


def render_outro(team_a, color_a, logo_a, team_b, color_b, logo_b, score_a, score_b):
    """كارت ختامي: النتيجة النهائية بشكل احترافي (شعارات + نتيجة كبيرة)."""
    img = Image.new("RGBA", (W, H), (0, 0, 0, 255))
    d = ImageDraw.Draw(img)
    # خلفية متدرّجة داكنة (نفس روح دخلة الشمبيونز)
    for i in range(H):
        t = i / H
        r = int(6 + 10 * (1 - t)); g = int(14 + 22 * (1 - t)); b = int(34 + 40 * (1 - t))
        d.line((0, i, W, i), fill=(r, g, b))

    accent = (255, 215, 0)
    _text_centered(d, W / 2, 70, ar("النتيجة النهائية"), font(40), accent)
    d.rectangle((W / 2 - 130, 130, W / 2 + 130, 133), fill=accent + (180,))

    # الشعارات + النتيجة الكبيرة في المنتصف
    logo_size = 150
    gap = 230
    cy = int(H * 0.30)
    la = _circle_photo(logo_a, logo_size, border=color_a, bw=5, fallback_color=color_a)
    lb = _circle_photo(logo_b, logo_size, border=color_b, bw=5, fallback_color=color_b)
    img.paste(la, (int(W / 2 - gap - logo_size), cy), la)
    img.paste(lb, (int(W / 2 + gap), cy), lb)
    d = ImageDraw.Draw(img)

    _text_centered(d, W / 2, cy + 18, f"{score_a} - {score_b}", font(110), (255, 255, 255))

    # أسماء الفرق تحت الشعارات
    _text_centered(d, int(W / 2 - gap - logo_size / 2), cy + logo_size + 16, ar(team_a), font(30), color_a)
    _text_centered(d, int(W / 2 + gap + logo_size / 2), cy + logo_size + 16, ar(team_b), font(30), color_b)

    # الفائز (أو تعادل)
    if score_a != score_b:
        winner = team_a if score_a > score_b else team_b
        _text_centered(d, W / 2, int(H * 0.78), ar(f"الفائز: {winner}"), font(32), accent)
    else:
        _text_centered(d, W / 2, int(H * 0.78), ar("تعادل مثير!"), font(32), accent)

    _text_centered(d, W / 2, H - 50, "BARAAEM", font(20, bold=False), (255, 255, 255, 110), shadow=False)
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
                 half="الشوط الأول", bg_image_path=None, draw_logos=True,
                 coach_name=None, coach_photo_path=None):
    """دخلة كاملة الإطار (صورة مخصّصة أو Champions / Cinematic / Classic).

    draw_logos=False: تُترك أماكن الشعارات فارغة (تُركّب بأنيميشن في ffmpeg).
    """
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
    gap = 170
    cy = int(H * 0.34)
    if draw_logos:
        la = _circle_photo(logo_a, logo_size, border=color_a, bw=4, fallback_color=color_a)
        lb = _circle_photo(logo_b, logo_size, border=color_b, bw=4, fallback_color=color_b)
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

    # المدير الفني (الركن السفلي) — صورة دائرية + الاسم
    if coach_name or coach_photo_path:
        cph = _circle_photo(coach_photo_path, 76, border=accent, bw=3, fallback_color=(40, 50, 70))
        img.paste(cph, (36, H - 130), cph)
        d = ImageDraw.Draw(img)
        d.text((126, H - 122), ar("المدير الفني"), font=font(18, bold=False), fill=(255, 255, 255, 170))
        d.text((126, H - 94), ar(coach_name or ""), font=font(26), fill=(255, 255, 255))
    return img


def render_half_card(half_label):
    """كارت فاصل بين الأشواط — مثل 'الشوط الثاني'."""
    img = Image.new("RGBA", (W, H), (0, 0, 0, 235))
    d = ImageDraw.Draw(img)
    for i in range(H):
        t = i / H
        d.line((0, i, W, i), fill=(int(6 + 10 * (1 - t)), int(14 + 20 * (1 - t)), int(32 + 38 * (1 - t))))
    accent = (255, 215, 0)
    d.rounded_rectangle((W / 2 - 230, H * 0.42, W / 2 + 230, H * 0.42 + 90), radius=10, fill=accent)
    _text_centered(d, W / 2, H * 0.42 + 18, ar(half_label), font(48), (10, 20, 40), shadow=False)
    _text_centered(d, W / 2, H - 44, "BARAAEM", font(18, bold=False), (255, 255, 255, 90), shadow=False)
    return img


# ── كروت اللاعبين أسلوب FIFA (تصميم خاص ببراعم) ────────────────────────────────

# مقاس الكارت الأساسي (يُرسم كبيراً ثم يصغّر للجودة)
_CARD_W, _CARD_H = 260, 380


def _card_shape():
    """شكل الكارت: مستطيل بحواف مشطوفة وقاعدة مدبّبة (روح FUT بتصميم خاص)."""
    w, h = _CARD_W, _CARD_H
    return [(26, 0), (w - 26, 0), (w, 34), (w, h - 70), (w // 2, h), (0, h - 70), (0, 34)]


def _player_silhouette(size, tint=(70, 80, 100)):
    """صورة بديلة (ظل لاعب) لو مفيش صورة حقيقية."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # رأس + أكتاف
    d.ellipse((size * 0.32, size * 0.10, size * 0.68, size * 0.46), fill=tint + (255,))
    d.ellipse((size * 0.12, size * 0.50, size * 0.88, size * 1.15), fill=tint + (255,))
    return img


def render_fut_card(name, number, position, photo_path, team_color,
                    rating=None, logo_path=None):
    """كارت لاعب ذهبي أسلوب FIFA — تقييم + مركز + صورة + اسم."""
    w, h = _CARD_W, _CARD_H
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))

    # جسم الكارت بتدرّج ذهبي
    body = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    bd = ImageDraw.Draw(body)
    bd.polygon(_card_shape(), fill=(255, 255, 255, 255))
    grad = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grad)
    top, bot = (238, 210, 130), (170, 130, 50)
    for i in range(h):
        t = i / h
        gd.line((0, i, w, i), fill=tuple(int(top[c] + (bot[c] - top[c]) * t) for c in range(3)) + (255,))
    img.paste(grad, (0, 0), body)

    d = ImageDraw.Draw(img)
    # حدود خارجية + لمسة بلون الفريق
    d.polygon(_card_shape(), outline=(120, 90, 30, 255), width=4)
    d.line((26, 6, w - 26, 6), fill=team_color + (255,), width=4)

    dark = (62, 44, 12)

    # التقييم (أو الرقم) + المركز — العمود الأيسر زي FIFA
    big = str(rating) if rating else str(number or "")
    d.text((24, 16), big, font=font(56), fill=dark)
    d.text((28, 80), (position or "")[:3].upper(), font=font(26), fill=dark)
    d.line((26, 114, 78, 114), fill=dark + (160,), width=2)
    # شعار الفريق الصغير تحت المركز
    if logo_path or team_color:
        lg = _circle_photo(logo_path, 44, border=dark, bw=2, fallback_color=team_color)
        img.paste(lg, (28, 124), lg)

    # صورة اللاعب
    psize = 150
    if photo_path and os.path.exists(photo_path):
        ph = _circle_photo(photo_path, psize, border=(255, 255, 255), bw=4,
                           fallback_color=(60, 70, 90))
    else:
        ph = _player_silhouette(psize, tint=(96, 78, 40))
    img.paste(ph, (w - psize - 24, 56), ph)

    d = ImageDraw.Draw(img)
    # فاصل ذهبي غامق + الاسم
    d.line((30, 238, w - 30, 238), fill=dark + (200,), width=3)
    nm = (name or "لاعب").strip()
    if len(nm) > 14:
        nm = nm[:13] + "…"
    _text_centered(d, w / 2, 250, ar(nm), font(30), dark, shadow=False)
    # الرقم أسفل الاسم (لو التقييم معروض فوق)
    if rating and number:
        _text_centered(d, w / 2, 294, f"#{number}", font(24), dark + (180,), shadow=False)
    return img


def render_lineup_bg(team_name, color, logo_path, side_label="التشكيلة"):
    """خلفية مشهد التشكيلة: استاد داكن + خطوط ملعب متوهّجة + اسم الفريق."""
    img = Image.new("RGBA", (W, H), (0, 0, 0, 255))
    d = ImageDraw.Draw(img)
    for i in range(H):
        t = i / H
        d.line((0, i, W, i), fill=(int(8 + 8 * (1 - t)), int(22 + 18 * (1 - t)), int(30 + 26 * (1 - t))))

    # خطوط ملعب متوهجة (طبقة ضبابية + خط حاد)
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    line_c = (0, 230, 160, 90)
    px0, px1, py0, py1 = int(W * 0.16), int(W * 0.84), int(H * 0.16), int(H * 0.97)
    gd.rectangle((px0, py0, px1, py1), outline=line_c, width=5)
    gd.line((px0, (py0 + py1) // 2, px1, (py0 + py1) // 2), fill=line_c, width=5)
    cx, cy = W // 2, (py0 + py1) // 2
    gd.ellipse((cx - 70, cy - 70, cx + 70, cy + 70), outline=line_c, width=5)
    glow = glow.filter(ImageFilter.GaussianBlur(5))
    img = Image.alpha_composite(img, glow)
    d = ImageDraw.Draw(img)
    sharp_c = (0, 255, 180, 70)
    d.rectangle((px0, py0, px1, py1), outline=sharp_c, width=2)
    d.line((px0, (py0 + py1) // 2, px1, (py0 + py1) // 2), fill=sharp_c, width=2)
    d.ellipse((cx - 70, cy - 70, cx + 70, cy + 70), outline=sharp_c, width=2)

    # العنوان + الشعار
    accent = (255, 215, 0)
    lg = _circle_photo(logo_path, 64, border=color, bw=3, fallback_color=color)
    img.paste(lg, (36, 24), lg)
    d = ImageDraw.Draw(img)
    d.text((116, 30), ar(f"{side_label}  {team_name}"), font=font(38), fill=accent)
    _text_centered(d, W / 2, H - 30, "BARAAEM", font(16, bold=False), (255, 255, 255, 80), shadow=False)
    return img


def clip_lineup(bg_png, cards, out, dur=None):
    """مشهد التشكيلة: كل كارت يلفّ لفة كاملة وهو نازل على مكانه (حركة توزيع الكروت).

    cards: قائمة (مسار PNG، x، y، ثانية الظهور) بإحداثيات مقاس الفيديو.
    """
    step_hold = 2.2  # ثبات بعد ظهور آخر كارت
    spin = 0.55      # مدة لفّة الكارت
    if dur is None:
        dur = (cards[-1][3] if cards else 0) + spin + step_hold
    cmd = [FFMPEG, "-y", "-loop", "1", "-t", f"{dur}", "-i", bg_png]
    for png, _, _, _ in cards:
        cmd += ["-loop", "1", "-t", f"{dur}", "-i", png]

    parts = [f"[0:v]scale={VW}:{VH},fps={FPS},format=yuv420p[bg]"]
    cur = "bg"
    for i, (_, cx, cy, ts) in enumerate(cards):
        # تقدّم الحركة 0→1 خلال مدة اللفّة
        p = f"min(max(t-{ts:.2f},0)/{spin},1)"
        # لفّة كاملة + ظهور تدريجي (قماش الدوران مربّع ثابت لتفادي الاهتزاز)
        parts.append(
            f"[{i + 1}:v]format=rgba,"
            f"rotate=a='(1-{p})*2*PI':c=none:ow='hypot(iw,ih)':oh='ow',"
            f"fade=t=in:st={ts:.2f}:d=0.30:alpha=1,fps={FPS}[c{i}]")
        # (cx,cy) = مركز الكارت — w,h هنا أبعاد قماش الدوران فمركزه هو مركز الكارت
        parts.append(
            f"[{cur}][c{i}]overlay="
            f"x='{cx}-w/2'"
            f":y='{cy}-h/2-pow(1-{p},2)*140'"
            f":eof_action=repeat[v{i}]")
        cur = f"v{i}"
    parts.append(f"[{cur}]fade=t=in:st=0:d=0.4,fade=t=out:st={dur - 0.5:.2f}:d=0.5,format=yuv420p[v]")
    run(cmd + ["-filter_complex", ";".join(parts), "-map", "[v]", *_enc(), out])


def render_sponsor_card(img_path, title="برعاية"):
    """كارت راعي/إعلان يظهر بعد الدخلة — صورة المستخدم في إطار أنيق."""
    img = Image.new("RGBA", (W, H), (0, 0, 0, 255))
    d = ImageDraw.Draw(img)
    for i in range(H):
        t = i / H
        d.line((0, i, W, i), fill=(int(6 + 8 * (1 - t)), int(12 + 16 * (1 - t)), int(28 + 30 * (1 - t))))

    accent = (255, 215, 0)
    _text_centered(d, W / 2, 48, ar(title), font(38), accent)
    d.rectangle((W / 2 - 90, 104, W / 2 + 90, 107), fill=accent + (180,))

    # الصورة في المنتصف داخل إطار أبيض بحواف دائرية
    try:
        ph = Image.open(img_path).convert("RGBA")
        max_w, max_h = int(W * 0.62), int(H * 0.62)
        scale = min(max_w / ph.width, max_h / ph.height)
        ph = ph.resize((max(1, int(ph.width * scale)), max(1, int(ph.height * scale))))
        px = (W - ph.width) // 2
        py = int(H * 0.52) - ph.height // 2
        # ظل خفيف + إطار
        d.rounded_rectangle((px - 10, py - 10, px + ph.width + 10, py + ph.height + 10),
                            radius=14, fill=(0, 0, 0, 120), outline=(255, 255, 255, 230), width=3)
        img.paste(ph, (px, py), ph)
        d = ImageDraw.Draw(img)
    except Exception as e:
        print("sponsor image failed:", e)

    _text_centered(d, W / 2, H - 48, "BARAAEM", font(18, bold=False), (255, 255, 255, 100), shadow=False)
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
    """إعدادات الترميز (libx264 متوافق مع الموبايل + CRF حسب الجودة).

    -threads 2: تقليل استهلاك الذاكرة على السيرفر محدود الموارد.
    """
    return ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-profile:v", "high", "-level", "4.2", "-crf", str(_CRF),
            "-threads", "2", "-an"]


def clip_intro(png, out, dur=4.5):
    run([FFMPEG, "-y", "-loop", "1", "-i", png, "-t", f"{dur}",
         "-vf", f"scale={VW}:{VH},fade=t=in:st=0:d=0.5,fade=t=out:st={dur-0.5}:d=0.5,fps={FPS},format=yuv420p",
         *_enc(), out])


def clip_intro_animated(bg_png, logo_a_png, logo_b_png, out, dur=4.5):
    """دخلة متحركة: زوم سينمائي بطيء على الخلفية + انزلاق الشعارات من الجوانب."""
    s = VW / float(W)
    ls = int(130 * s)                       # حجم الشعار
    xa = int((W / 2 - 170 - 130) * s)       # موضع شعار الفريق أ
    xb = int((W / 2 + 170) * s)             # موضع شعار الفريق ب
    ya = int(H * 0.34 * s)
    frames = int(dur * FPS)
    slide = 0.9                             # مدة الانزلاق بالثواني (تخفّ تدريجياً)
    ease = f"(1-pow(1-t/{slide},2))"

    graph = (
        # زوم بطيء (Ken Burns) — تكبير 1.4x يكفي للجودة ويوفر ذاكرة كبيرة
        f"[0:v]scale={int(VW * 1.4)}:{int(VH * 1.4)},"
        f"zoompan=z='1+0.08*on/{frames}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
        f"d={frames}:s={VW}x{VH}:fps={FPS}[bg];"
        f"[1:v]scale={ls}:{ls},format=rgba[la];"
        f"[2:v]scale={ls}:{ls},format=rgba[lb];"
        # شعار أ ينزلق من الشمال، شعار ب من اليمين
        f"[bg][la]overlay=x='if(lt(t,{slide}),{-ls}+({xa}+{ls})*{ease},{xa})':y={ya}:eof_action=repeat[s1];"
        f"[s1][lb]overlay=x='if(lt(t,{slide}),{VW}-({VW}-{xb})*{ease},{xb})':y={ya}:eof_action=repeat[s2];"
        f"[s2]fade=t=in:st=0:d=0.5,fade=t=out:st={dur - 0.5}:d=0.5,format=yuv420p[v]"
    )
    run([FFMPEG, "-y",
         "-i", bg_png,
         "-loop", "1", "-t", f"{dur}", "-i", logo_a_png,
         "-loop", "1", "-t", f"{dur}", "-i", logo_b_png,
         "-filter_complex", graph, "-map", "[v]", *_enc(), out])


def _ff_path(p: str) -> str:
    """تهيئة مسار ملف لاستخدامه داخل فلتر ffmpeg (الكولون يتهرّب حتى داخل الاقتباس)."""
    return p.replace("\\", "/").replace(":", "\\:")


def _clock_filter(offset: float, out_path: str) -> str:
    """ساعة ماتش حية (دقيقة كرة قدم بتعدّ، مثل 12') بجانب بار النتيجة.

    نص الساعة يُكتب في ملف جانبي (textfile) لتجنّب مشاكل تهريب الرموز في ffmpeg.
    """
    if not FONT_BOLD:
        return ""
    sx = VW / 1280.0
    sy = VH / 720.0
    x = int((24 + 260 + 10) * sx)   # بعد بار النتيجة مباشرة
    y = int(30 * sy)
    fs = int(28 * sy)
    txt = out_path + ".clock.txt"
    # داخل textfile تُكتب الأقواس بكولون عادي (بدون تهريب)
    with open(txt, "w", encoding="utf-8") as f:
        f.write(f"%{{eif:trunc((t+{offset:.2f})/60)+1:d}}'")
    return (f",drawtext=fontfile='{_ff_path(FONT_BOLD)}':textfile='{_ff_path(txt)}':"
            f"fontsize={fs}:fontcolor=black:x={x}:y={y}:"
            f"box=1:boxcolor=0xFFD700@0.95:boxborderw=8")


def clip_match(src, start, end, scoreboard_png, out, events=None):
    """مقطع ماتش بالنتيجة في الركن + ساعة حية + أشرطة الأحداث في وقتها."""
    events = events or []  # [(png, t0, t1)] بالثواني نسبةً لبداية المقطع
    cmd = [FFMPEG, "-y", "-ss", f"{start}", "-to", f"{end}", "-i", src, "-i", scoreboard_png]
    for png, _, _ in events:
        cmd += ["-i", png]

    parts = [f"[0:v]{_norm()}[bg]", f"[1:v]scale={VW}:{VH}[o1]", "[bg][o1]overlay=0:0[v0]"]
    cur = "v0"
    for i, (_, t0, t1) in enumerate(events):
        parts.append(f"[{i + 2}:v]scale={VW}:{VH}[e{i}]")
        parts.append(f"[{cur}][e{i}]overlay=0:0:enable='between(t,{t0:.2f},{t1:.2f})'[v{i + 1}]")
        cur = f"v{i + 1}"
    # الساعة الحية فوق كل شيء
    graph = ";".join(parts)
    clock = _clock_filter(start, out)
    if clock:
        graph += f";[{cur}]null{clock}[vf]"
        cur = "vf"
    run(cmd + ["-filter_complex", graph, "-map", f"[{cur}]", *_enc(), out])


def clip_replay(src, t, pre, scoreboard_png, goalcard_png, badge_png, out, slow=2.0):
    """إعادة سلو موشن: [t-pre, t] مبطّأة + نتيجة + بطاقة الهدف (بظهور تدريجي) + شارة REPLAY."""
    start = max(0, t - pre)
    dur = (t - start) * slow  # مدة المقطع بعد الإبطاء
    run([FFMPEG, "-y", "-ss", f"{start}", "-to", f"{t}", "-i", src,
         "-i", scoreboard_png,
         "-loop", "1", "-t", f"{dur:.2f}", "-i", goalcard_png,
         "-i", badge_png,
         "-filter_complex",
         f"[0:v]{_norm()},setpts={slow}*PTS[sm];"
         f"[1:v]scale={VW}:{VH}[o1];"
         f"[2:v]scale={VW}:{VH},format=rgba,fade=t=in:st=0:d=0.6:alpha=1,fps={FPS}[o2];"
         f"[3:v]scale={VW}:{VH}[o3];"
         f"[sm][o1]overlay=0:0[a];[a][o2]overlay=0:0:eof_action=repeat[b];[b][o3]overlay=0:0[v]",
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

        # أحداث الماتش (تبديل/كروت/تصدي...) — تُحفر كأشرطة سفلية في وقتها
        events = sorted([e for e in job.get("events", []) if e.get("timestamp") is not None],
                        key=lambda e: e["timestamp"])
        for i, e in enumerate(events):
            team = e.get("team")
            tname = ta_name if team == "a" else (tb_name if team == "b" else None)
            p = os.path.join(work, f"ev{i}.png")
            render_event_banner(e.get("type", "highlight"), team_name=tname,
                                player_name=e.get("player_name"), note=e.get("note")).save(p)
            e["_png"] = p

        def seg_events(seg_start, seg_end):
            """أشرطة الأحداث الواقعة داخل مقطع — بإحداثيات نسبية لبدايته."""
            out_ev = []
            for e in events:
                ts = float(e["timestamp"])
                if seg_start <= ts < seg_end:
                    t0 = ts - seg_start
                    out_ev.append((e["_png"], t0, t0 + 4.5))
            return out_ev

        badge = os.path.join(work, "badge.png")
        render_replay_badge().save(badge)

        clips = []
        idx = 0

        def save_png(im):
            nonlocal idx
            p = os.path.join(work, f"ov{idx}.png"); idx += 1
            im.save(p); return p

        # 1) الدخلة المتحركة (زوم + انزلاق الشعارات؛ تدعم صورة خلفية يرفعها المستخدم)
        progress("تجهيز الدخلة...")
        intro_cfg = job.get("intro", {})
        intro_bg = download(intro_cfg.get("image_url"), os.path.join(work, "intro_bg.png"))
        coach_photo = download(intro_cfg.get("coach_photo_url"), os.path.join(work, "coach.png"))
        intro_png = save_png(render_intro(
            ta_name, ca, logo_a, tb_name, cb, logo_b,
            intro_cfg.get("text", "براعم"),
            intro_cfg.get("style", 0),
            bg_image_path=intro_bg,
            draw_logos=False,
            coach_name=intro_cfg.get("coach_name"),
            coach_photo_path=coach_photo))
        la_png = os.path.join(work, "intro_la.png")
        lb_png = os.path.join(work, "intro_lb.png")
        _circle_photo(logo_a, 130, border=ca, bw=4, fallback_color=ca).save(la_png)
        _circle_photo(logo_b, 130, border=cb, bw=4, fallback_color=cb).save(lb_png)
        intro_clip = os.path.join(work, "c_intro.mp4")
        try:
            clip_intro_animated(intro_png, la_png, lb_png, intro_clip)
        except Exception as e:
            # احتياطي: لو الأنيميشن فشل لأي سبب نرجع للدخلة الثابتة
            print("animated intro failed, falling back:", e)
            intro_png = save_png(render_intro(
                ta_name, ca, logo_a, tb_name, cb, logo_b,
                intro_cfg.get("text", "براعم"),
                intro_cfg.get("style", 0),
                bg_image_path=intro_bg,
                coach_name=intro_cfg.get("coach_name"),
                coach_photo_path=coach_photo))
            clip_intro(intro_png, intro_clip)
        clips.append(intro_clip)

        # 1-ب) كارت الراعي/الإعلان (اختياري — يظهر بعد الدخلة)
        sponsor_img = download(intro_cfg.get("sponsor_image_url"),
                               os.path.join(work, "sponsor.png"))
        if sponsor_img:
            progress("تجهيز كارت الراعي...")
            sp_png = save_png(render_sponsor_card(sponsor_img))
            sp_clip = os.path.join(work, "c_sponsor.mp4")
            clip_intro(sp_png, sp_clip, dur=3.0)
            clips.append(sp_clip)

        # 1-ج) دخلة التشكيلة بكروت اللاعبين (أسلوب FIFA — تصميم براعم)
        for li, lu in enumerate(job.get("lineups", []) or []):
            players = lu.get("players", [])
            if not players:
                continue
            team = lu.get("team", "a")
            t_name = ta_name if team == "a" else tb_name
            t_color = ca if team == "a" else cb
            t_logo = logo_a if team == "a" else logo_b
            progress(f"تجهيز تشكيلة {t_name}...")
            bg = save_png(render_lineup_bg(t_name, t_color, t_logo))

            # حجم الكارت حسب عدد اللاعبين
            ch = int((172 if len(players) <= 7 else 150) * VH / 720.0)
            cw = int(ch * _CARD_W / _CARD_H)
            pts = []
            for pi, p in enumerate(players):
                photo = download(p.get("photo_url"), os.path.join(work, f"lu{li}_{pi}.png"))
                card = render_fut_card(p.get("name"), p.get("number"), p.get("position"),
                                       photo, t_color, rating=p.get("rating"),
                                       logo_path=t_logo).resize((cw, ch))
                cpath = os.path.join(work, f"card{li}_{pi}.png")
                card.save(cpath)
                x = float(p.get("x", 0.5))
                y = float(p.get("y", 0.5))
                if team == "b":          # الفريق ب مخزّن معكوساً في بيانات الويزارد
                    x, y = 1 - x, 1 - y
                pts.append((cpath, x, y))

            # تطبيع مواضع اللاعبين على مساحة الملعب المرسومة
            ys = [p[2] for p in pts]
            y_min, y_max = min(ys), max(ys)

            def map_y(y):
                if y_max - y_min < 1e-6:
                    return 0.58
                return 0.27 + (y - y_min) / (y_max - y_min) * (0.82 - 0.27)

            # ترتيب الظهور: الحارس أولاً ثم الدفاع فالهجوم
            order = sorted(range(len(pts)), key=lambda i: -pts[i][2])
            appear = {idx: 0.6 + k * 0.32 for k, idx in enumerate(order)}
            cards = []
            for i, (cp, x, y) in enumerate(pts):
                # مركز الكارت (clip_lineup يتعامل بالمراكز بسبب قماش الدوران)
                pcx = int((0.16 + x * 0.68) * VW)
                pcy = int(map_y(y) * VH)
                pcx = max(cw // 2, min(VW - cw // 2, pcx))
                pcy = max(ch // 2, min(VH - ch // 2, pcy))
                cards.append((cp, pcx, pcy, appear[i]))
            lc = os.path.join(work, f"c_lineup{li}.mp4")
            clip_lineup(bg, cards, lc)
            clips.append(lc)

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
                clip_match(src, cursor, t, sb_png, seg, events=seg_events(cursor, t))
                clips.append(seg)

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
            clip_match(src, cursor, dur, sb_png, seg, events=seg_events(cursor, dur))
            clips.append(seg)

        # 2-ب) الأشواط الإضافية (تُدمج بالترتيب مع كارت فاصل لكل شوط)
        half_names = ["الثاني", "الثالث", "الرابع", "الخامس"]
        for hi, hurl in enumerate(job.get("extra_video_urls") or []):
            progress(f"تنزيل ودمج الشوط {half_names[min(hi, len(half_names) - 1)]}...")
            hsrc = download(hurl, os.path.join(work, f"half{hi + 2}.mp4"))
            if not hsrc:
                print("extra half download failed:", hurl)
                continue
            hdur = probe_duration(hsrc)
            if hdur <= 0.5:
                continue
            # كارت فاصل "الشوط الثاني/الثالث"
            hc_png = save_png(render_half_card(f"الشوط {half_names[min(hi, len(half_names) - 1)]}"))
            hc_clip = os.path.join(work, f"c_half{hi + 2}.mp4")
            clip_title(hc_png, hc_clip, dur=2.5)
            clips.append(hc_clip)
            # الشوط كامل بالنتيجة الحالية والساعة (تكمل العدّ من حيث انتهى الماتش)
            sb_png = save_png(render_scoreboard(ta_name, ca, tb_name, cb, sa, sb))
            hseg = os.path.join(work, f"c_halfseg{hi + 2}.mp4")
            clip_match(hsrc, 0, hdur, sb_png, hseg)
            clips.append(hseg)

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

        # 4) كارت النتيجة النهائية (ختام احترافي)
        progress("تجهيز كارت النتيجة النهائية...")
        outro_png = save_png(render_outro(ta_name, ca, logo_a, tb_name, cb, logo_b, sa, sb))
        outro_clip = os.path.join(work, "c_outro.mp4")
        clip_intro(outro_png, outro_clip, dur=5.0)
        clips.append(outro_clip)

        # 5) الدمج + الموسيقى + الإخراج النهائي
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

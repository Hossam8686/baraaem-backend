"""
Baraaem Render API (FastAPI)
========================================
يستقبل JSON المباراة من تطبيق فلاتر، يبني الفيديو النهائي بـ FFmpeg،
يرفعه إلى Cloudinary، ويرجّع رابط الفيديو الجاهز.

التشغيل:
    pip install -r requirements.txt
    uvicorn main:app --host 0.0.0.0 --port 8000

متغيرات البيئة المطلوبة:
    CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, CLOUDINARY_API_SECRET
"""

import os
import uuid
import traceback
import threading

from fastapi import FastAPI, BackgroundTasks, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import List, Optional

import cloudinary
import cloudinary.uploader

import renderer

# ── إعداد Cloudinary ──────────────────────────────────────────────────────────
cloudinary.config(
    cloud_name=os.environ.get("CLOUDINARY_CLOUD_NAME", "dgzicjhsa"),
    api_key=os.environ.get("CLOUDINARY_API_KEY", "257123917474363"),
    api_secret=os.environ.get("CLOUDINARY_API_SECRET", ""),  # لازم يتحدّد في البيئة
    secure=True,
)

app = FastAPI(title="Baraaem Render API", version="1.0")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
)

# ── مخزن الوظائف (للإنتاج استخدم Redis/DB) ────────────────────────────────────
JOBS = {}
_lock = threading.Lock()

# قفل المعالجة: فيديو واحد فقط في نفس الوقت — الذاكرة محدودة على الباقة المجانية
_render_slot = threading.Semaphore(1)


# ── نماذج الطلب ───────────────────────────────────────────────────────────────
class TeamModel(BaseModel):
    name: str = ""
    color: str = ""
    logo_url: Optional[str] = None


class MatchModel(BaseModel):
    team_a: TeamModel = TeamModel()
    team_b: TeamModel = TeamModel()


class IntroModel(BaseModel):
    style: int = 0
    text: str = "براعم للتحليل الرياضي"
    image_url: Optional[str] = None         # صورة خلفية للدخلة (اختياري)
    sponsor_image_url: Optional[str] = None  # صورة راعي/إعلان تظهر بعد الدخلة (اختياري)
    coach_name: Optional[str] = None         # اسم المدير الفني (اختياري)
    coach_photo_url: Optional[str] = None    # صورة المدير الفني (اختياري)


class GoalModel(BaseModel):
    timestamp: float                    # ثانية الجول في الفيديو الخام
    team: str = "a"                     # 'a' أو 'b'
    scorer_name: Optional[str] = None
    scorer_number: Optional[str] = None
    scorer_photo_url: Optional[str] = None


class EventModel(BaseModel):
    """حدث ماتش (غير الأهداف) يُحفر كشريط سفلي في وقته بالفيديو."""
    timestamp: float                    # ثانية الحدث في الفيديو الخام
    type: str = "highlight"             # substitution/injury/foul/yellowCard/redCard/save/chance/skill/highlight
    team: Optional[str] = None          # 'a' أو 'b' أو None
    player_name: Optional[str] = None
    note: Optional[str] = None


class LineupPlayerModel(BaseModel):
    """لاعب في دخلة التشكيلة (كارت أسلوب FIFA)."""
    name: str = ""
    number: int = 0
    position: str = ""                  # GK / CB / ST ...
    photo_url: Optional[str] = None
    rating: Optional[int] = None        # التقييم (من التحليل لاحقاً) — لو غايب يظهر الرقم
    x: float = 0.5                      # مكانه على الملعب (نسبة 0..1)
    y: float = 0.5


class LineupModel(BaseModel):
    team: str = "a"                     # 'a' أو 'b'
    players: List[LineupPlayerModel] = []


class RenderRequest(BaseModel):
    video_url: str                      # رابط الفيديو الخام على Cloudinary (الشوط الأول)
    extra_video_urls: List[str] = []    # فيديوهات الأشواط الإضافية (تُدمج بالترتيب)
    match: MatchModel = MatchModel()
    intro: IntroModel = IntroModel()
    music_url: Optional[str] = None
    replays_enabled: bool = True
    goals: List[GoalModel] = []
    events: List[EventModel] = []       # أحداث الماتش (تبديل/كروت/تصدي...)
    lineups: List[LineupModel] = []     # دخلة التشكيلة بكروت اللاعبين (اختياري)
    quality: str = "normal"             # normal(720p) / high(1080p) / max(1440p)
    effects: List[str] = []             # cinematic / vivid / warm / cold / vignette / sharpen / grain


# ── معالجة الوظيفة ────────────────────────────────────────────────────────────
def _set(job_id, **kw):
    with _lock:
        JOBS.setdefault(job_id, {}).update(kw)


def _cloudinary_public_id(url: str):
    """يستخرج الـ public_id من رابط Cloudinary (لحذف الفيديو الخام بعد الانتهاء)."""
    try:
        import re
        path = url.split("/upload/", 1)[1]
        path = re.sub(r"^v\d+/", "", path)          # يشيل بادئة الإصدار v123/
        return os.path.splitext(path)[0]
    except Exception:
        return None


def _cleanup_raw_videos(payload: dict):
    """يحذف الفيديوهات الخام من Cloudinary بعد نجاح الإخراج — توفير المساحة."""
    urls = [payload.get("video_url")] + list(payload.get("extra_video_urls") or [])
    for u in urls:
        if not u:
            continue
        pid = _cloudinary_public_id(u)
        if not pid:
            continue
        try:
            cloudinary.uploader.destroy(pid, resource_type="video", invalidate=True)
            print("cleaned raw video:", pid)
        except Exception as e:
            print("cleanup failed:", pid, e)


def _process(job_id: str, payload: dict):
    _set(job_id, status="processing", progress="في الانتظار — فيه فيديو قبلك في الطابور...",
         url=None, error=None)
    # فيديو واحد في نفس الوقت (حماية الذاكرة المحدودة)
    with _render_slot:
        _set(job_id, progress="بدء المعالجة...")
        try:
            def prog(msg):
                _set(job_id, progress=msg)

            final_path = renderer.render_job(payload, progress=prog)

            prog("رفع الفيديو النهائي...")
            res = cloudinary.uploader.upload_large(
                final_path,
                resource_type="video",
                folder="baraaem_final",
                public_id=f"match_{job_id}",
                overwrite=True,
            )
            try:
                os.remove(final_path)
            except Exception:
                pass

            # تنظيف الفيديوهات الخام (الفيديو النهائي محفوظ خلاص)
            prog("تنظيف الملفات المؤقتة...")
            _cleanup_raw_videos(payload)

            _set(job_id, status="done", progress="اكتمل ✅",
                 url=res.get("secure_url"), duration=res.get("duration"))
        except Exception as e:
            traceback.print_exc()
            _set(job_id, status="error", error=str(e))


# ── المسارات ─────────────────────────────────────────────────────────────────
@app.get("/")
def health():
    return {"ok": True, "service": "Baraaem Render API"}


@app.post("/render")
def render(req: RenderRequest, bg: BackgroundTasks):
    """يبدأ وظيفة إخراج ويرجّع job_id فوراً (المعالجة في الخلفية)."""
    job_id = uuid.uuid4().hex[:12]
    _set(job_id, status="queued", progress="في الانتظار...")
    bg.add_task(_process, job_id, req.model_dump())
    return {"job_id": job_id, "status": "queued"}


@app.get("/jobs/{job_id}")
def job_status(job_id: str):
    """حالة الوظيفة + الرابط عند الاكتمال."""
    with _lock:
        job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    return {"job_id": job_id, **job}


# تشغيل مباشر اختياري
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))

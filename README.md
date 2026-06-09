# Baraaem Render Backend (FastAPI + FFmpeg)

السيرفر اللي بيعمل "الجراحة" التقنية: دخلة + نتيجة مستمرة + إعادة سلو موشن **في منتصف الماتش وقت الجول** + ملخص نهائي، بكوديك مضمون للموبايل (libx264 / yuv420p / faststart).

> الموبايل (Flutter) بقى **ريموت كنترول** بس: يرفع الفيديو الخام + يبعت JSON الأحداث. كل المعالجة الثقيلة هنا.

---

## 1) المتطلبات

- Python 3.10+
- **FFmpeg + FFprobe** مثبّتين على السيرفر (مهم جداً)
- خط Cairo العربي في مجلد `fonts/`:
  - `fonts/Cairo-Bold.ttf`
  - `fonts/Cairo-Regular.ttf`
  - حمّلهم من Google Fonts (Cairo) وحطهم في `backend/fonts/`

```bash
cd backend
pip install -r requirements.txt
```

تثبيت FFmpeg:
- **Ubuntu/Debian:** `sudo apt update && sudo apt install -y ffmpeg`
- **Windows:** حمّل من ffmpeg.org وضيفه للـ PATH
- **Docker:** الصورة `python:3.11-slim` + `apt install ffmpeg`

---

## 2) متغيرات البيئة

```bash
export CLOUDINARY_CLOUD_NAME=dgzicjhsa
export CLOUDINARY_API_KEY=257123917474363
export CLOUDINARY_API_SECRET=ضع_السر_هنا   # السر السري (server-side فقط)
```

> السر السري بتاع Cloudinary **لا يوضع في تطبيق فلاتر أبداً** — هنا بس على السيرفر.

---

## 3) التشغيل

```bash
uvicorn main:app --host 0.0.0.0 --port 8000
```

اختبار سريع:
```bash
curl http://localhost:8000/
# {"ok": true, ...}
```

---

## 4) شكل الطلب (POST /render)

```json
{
  "video_url": "https://res.cloudinary.com/dgzicjhsa/video/upload/baraaem/match.mp4",
  "match": {
    "team_a": {"name": "النادي الأهلي", "color": "#1B5E20", "logo_url": "https://.../a.png"},
    "team_b": {"name": "الزمالك", "color": "#B71C1C", "logo_url": "https://.../b.png"}
  },
  "intro": {"style": 0, "text": "براعم للتحليل الرياضي"},
  "music_url": "https://res.cloudinary.com/dgzicjhsa/video/upload/baraaem_music3/anthem.mp3",
  "replays_enabled": true,
  "goals": [
    {"timestamp": 125.5, "team": "a", "scorer_name": "محمد صلاح", "scorer_number": "10", "scorer_photo_url": "https://.../p1.png"},
    {"timestamp": 300.0, "team": "b", "scorer_name": "أحمد", "scorer_number": "9", "scorer_photo_url": null}
  ]
}
```

الرد:
```json
{"job_id": "ab12cd34ef56", "status": "queued"}
```

ثم استعلم: `GET /jobs/{job_id}`
```json
{"status": "done", "progress": "اكتمل ✅", "url": "https://res.cloudinary.com/.../baraaem_final/match_xxx.mp4"}
```

---

## 5) الربط بتطبيق فلاتر

في فلاتر فيه `lib/core/services/render_api_service.dart` جاهز.

### الخطوات في فلاتر:
1. **رفع الفيديو الخام** لـ Cloudinary (موجود: `CloudinaryService.uploadVideo`) → ناخد `videoUrl`.
2. **رفع صور اللاعبين والشعارات** (`CloudinaryService.uploadImage`) → ناخد روابطها.
3. تجهيز `RenderJob` بالبيانات (الأهداف بتوقيتها + اللاعبين).
4. استدعاء:

```dart
final api = RenderApiService();
final finalUrl = await api.renderAndWait(
  RenderJob(
    videoUrl: rawVideoUrl,
    teamA: RenderTeam(name: 'الأهلي', color: '#1B5E20', logoUrl: logoAUrl),
    teamB: RenderTeam(name: 'الزمالك', color: '#B71C1C', logoUrl: logoBUrl),
    introStyle: 0,
    introText: 'براعم',
    musicUrl: musicUrl,
    replaysEnabled: true,
    goals: [
      RenderGoal(timestamp: 125.5, team: 'a', scorerName: 'صلاح', scorerNumber: '10', scorerPhotoUrl: p1),
    ],
  ),
  onProgress: (msg) => setState(() => progress.value = msg),
);
// finalUrl = رابط الفيديو النهائي → نزّله واحفظه في المعرض
final dir = await getTemporaryDirectory();
final out = '${dir.path}/final.mp4';
await CloudinaryService().downloadToFile(finalUrl, out);
await GalleryService.saveVideo(out);
```

> **يُحذف من فلاتر:** كل كود حرق الـ overlays/الإعادات عبر روابط Cloudinary المعقّدة (`buildTimedOverlaysVideoUrl` ... إلخ). بقى مسؤولية السيرفر.

---

## 6) النشر (اختيارات)

- **Railway / Render.com:** أسهل حاجة. ضيف buildpack أو Dockerfile فيه ffmpeg.
- **Google Cloud Run / VPS:** Docker.

### Dockerfile مقترح
```dockerfile
FROM python:3.11-slim
RUN apt-get update && apt-get install -y ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV PORT=8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
```

---

## ملاحظات
- المعالجة قد تستغرق دقائق لماتش طويل (طبيعي — ده شغل سيرفر).
- للإنتاج: استبدل مخزن الوظائف (in-memory) بـ Redis/RQ أو Celery، وأضف حدود حجم/توثيق.
- الصوت النهائي = الموسيقى المختارة (لو موجودة)؛ صوت الماتش الأصلي مكتوم في الإخراج النهائي.

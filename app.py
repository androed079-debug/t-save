# T-SAVE Web  |  برمجة وتصميم TOOM
import base64, hmac, os, re, secrets, shutil, subprocess, tempfile, threading, time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote, urljoin, urlsplit

import requests
import yt_dlp
from flask import Flask, Response, jsonify, request, send_file

PIN = os.environ.get("PIN", "").strip()          # اختياري: رمز سري للدخول
MAX_MB = int(os.environ.get("MAX_MB", "300"))    # أكبر حجم ملف
KEEP = 30 * 60                                   # الملف ينمسح بعد نص ساعة
ROOT = tempfile.mkdtemp(prefix="tsave_")

HOSTS = ("tiktok.com", "instagram.com", "facebook.com", "fb.watch", "youtube.com",
         "youtu.be", "snapchat.com", "twitter.com", "x.com", "t.co", "pinterest.com",
         "pin.it", "soundcloud.com", "threads.net", "threads.com", "vimeo.com",
         "dailymotion.com", "dai.ly", "reddit.com", "redd.it", "likee.video")
SHORT = re.compile(r"^(pin\.it|t\.co|t\.snapchat\.com|fb\.watch|likee\.video|on\.soundcloud\.com)$"
                   r"|/share/|/s/", re.I)
EXTRACTORS = ["default", "-generic"]

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
jobs, lock = {}, threading.Lock()
pool = ThreadPoolExecutor(max_workers=1)


def allowed(url):
    try:
        p = urlsplit(url)
        host = (p.hostname or "").lower()
        port = p.port
    except ValueError:
        return False
    return (p.scheme in ("http", "https") and port in (None, 80, 443)
            and any(host == h or host.endswith("." + h) for h in HOSTS))


def resolve(url):
    """يفك الروابط المختصرة، وكل خطوة لازم تبقى داخل المواقع المسموحة"""
    p = urlsplit(url)
    if not (SHORT.search(p.hostname or "") or SHORT.search(p.path)):
        return url
    for _ in range(5):
        try:
            r = requests.get(url, allow_redirects=False, timeout=12, stream=True,
                             headers={"User-Agent": "Mozilla/5.0 (Linux; Android 13) Chrome/130 Mobile"})
            loc = r.headers.get("Location") if r.is_redirect else None
            r.close()
        except requests.RequestException:
            break
        if not loc:
            break
        nxt = urljoin(url, loc)
        if not allowed(nxt) or "/login" in urlsplit(nxt).path:
            break
        url = nxt
    return url


def clean_name(s):
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]+', " ", s or "")
    return re.sub(r"\s+", " ", s).strip(" .")[:90].strip(" .")


def explain(e):
    m = str(e).lower()
    if "not a bot" in m or "confirm you" in m or "http error 429" in m:
        return "الموقع حظر السيرفر مؤقتاً. جرّب بعد شوية، ويوتيوب يسويها هواي."
    if "private" in m:
        return "هذا المقطع خاص، ما ينزل."
    if "login" in m or "log in" in m or "cookies" in m or "registered users" in m or "empty media" in m:
        return "هذا المقطع يحتاج تسجيل دخول، لازم يكون عام."
    if "unsupported url" in m or "no suitable extractor" in m:
        return "الرابط مو رابط مقطع. افتح المقطع نفسه وانسخ رابطه."
    if "requested format" in m or "no video" in m:
        return "ما لگيت فيديو بهذا الرابط. جرّب MP3."
    if "unavailable" in m or "removed" in m or "404" in m or "not available" in m:
        return "المقطع محذوف أو مو متوفر."
    return "ما گدرت أنزله. تأكد من الرابط وجرّب مرة ثانية."


class TooBig(Exception):
    pass


def playable(path, kind):
    """يتأكد إن الملف حقيقي وينفتح، مو فارغ"""
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a" if kind == "mp3" else "v",
                            "-show_entries", "stream=codec_name", "-of", "csv=p=0", path],
                           capture_output=True, text=True, timeout=60)
        return r.returncode == 0 and bool(r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def options(job, folder, bad=()):
    limit = MAX_MB * 1024 * 1024

    def hook(d):
        done = d.get("downloaded_bytes") or 0
        if done > limit:
            raise TooBig()
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        if d["status"] == "downloading":
            job["state"] = "downloading"
            if total:
                job["percent"] = min(99, int(done * 100 / total))
        elif d["status"] == "finished":
            job["state"] = "converting"

    o = {
        "outtmpl": os.path.join(folder, "f.%(ext)s"),
        "noplaylist": True, "playlist_items": "1", "quiet": True, "no_warnings": True,
        "noprogress": True, "progress_hooks": [hook], "max_filesize": limit,
        "socket_timeout": 25, "retries": 3, "fragment_retries": 3, "cachedir": False,
        "concurrent_fragment_downloads": 4, "allowed_extractors": EXTRACTORS,
        "match_filter": yt_dlp.utils.match_filter_func("!is_live"),
        "postprocessor_args": {"ffmpeg": ["-threads", "1"]},
    }
    skip = "".join(f"[format_id!='{b}']" for b in bad)
    if job["kind"] == "mp3":
        o.update(format=f"ba{skip}/b{skip}", writethumbnail=True, postprocessors=[
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"},
            {"key": "FFmpegMetadata"},
            {"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"},
            {"key": "EmbedThumbnail"}])
    else:
        o.update(format=f"bv*{skip}+ba{skip}/b*[vcodec!=?none]{skip}", merge_output_format="mp4",
                 format_sort=["vcodec:h264", "res:1080", "acodec:m4a"])
    return o


def clear(folder):
    for f in os.listdir(folder):
        os.remove(os.path.join(folder, f))


def fetch(url, job, folder, bad):
    opts = options(job, folder, bad)
    try:
        with yt_dlp.YoutubeDL(opts) as y:
            info = y.extract_info(url, download=True)
    except yt_dlp.utils.PostProcessingError:
        if job["kind"] != "mp3":
            raise
        # إذا الغلاف سبّب مشكلة، ننزل الصوت بدونه
        clear(folder)
        opts["writethumbnail"] = False
        opts["postprocessors"] = opts["postprocessors"][:2]
        with yt_dlp.YoutubeDL(opts) as y:
            info = y.extract_info(url, download=True)
    if info and info.get("entries"):
        info = next((x for x in info["entries"] if x), None)
    return info


def run(job):
    folder = os.path.join(ROOT, job["id"])
    os.makedirs(folder, exist_ok=True)
    try:
        job["state"] = "reading"
        url = resolve(job["url"])
        path, bad = None, []
        for _ in range(3):                       # إذا نسخة طلعت خربانة نجرب غيرها
            try:
                info = fetch(url, job, folder, bad)
            except Exception:
                if bad:
                    break
                raise
            exts = (".mp3",) if job["kind"] == "mp3" else (".mp4", ".webm", ".mkv", ".mov")
            files = [os.path.join(folder, f) for f in os.listdir(folder) if f.endswith(exts)]
            if not info or not files:
                break
            path = max(files, key=os.path.getsize)
            if playable(path, job["kind"]):
                break
            path = None
            bad += [f.get("format_id") for f in (info.get("requested_formats") or [info]) if f.get("format_id")]
            clear(folder)
        if not path:
            job.update(state="error", error="الموقع دز ملف خربان للسيرفر. جرّب مرة ثانية." if bad else
                       f"ما نزل الملف. يمكن بث مباشر أو أكبر من {MAX_MB} ميگا.")
            return
        name = clean_name(job["name"]) or clean_name(info.get("title")) or "T-SAVE"
        job.update(path=path, filename=name + os.path.splitext(path)[1],
                   size=os.path.getsize(path), percent=100, state="done")
    except Exception as e:
        inner = getattr(e, "exc_info", None)
        big = isinstance(e, TooBig) or (inner and isinstance(inner[1], TooBig))
        app.logger.warning("job failed: %s", str(e)[:300])
        job.update(state="error", error=f"الملف أكبر من {MAX_MB} ميگا." if big else explain(e))
    finally:
        job["ended"] = time.time()
        if job["state"] != "done":
            shutil.rmtree(folder, ignore_errors=True)


def sweep():
    now = time.time()
    with lock:
        old = [k for k, j in jobs.items() if j.get("ended") and now - j["ended"] > KEEP]
        for k in old:
            jobs.pop(k)
    for k in old:
        shutil.rmtree(os.path.join(ROOT, k), ignore_errors=True)


@app.get("/api/ping")
def ping():
    return jsonify(ok=True, app="t-save", pin=bool(PIN))


@app.post("/api/start")
def start():
    sweep()
    if PIN and not hmac.compare_digest(unquote(request.headers.get("X-Pin", "")).encode(), PIN.encode()):
        return jsonify(error="الرمز السري غلط.", pin=True), 401
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="طلب غلط."), 400
    m = re.search(r"https?://[^\s<>\"']+", str(data.get("url") or ""))
    if not m:
        return jsonify(error="الصق رابط المقطع أول."), 400
    if not allowed(m.group(0)):
        return jsonify(error="هذا الموقع مو مدعوم."), 400
    job = dict(id=secrets.token_urlsafe(16), url=m.group(0), name=str(data.get("name") or ""),
               kind="mp3" if data.get("kind") == "mp3" else "video",
               state="queued", percent=0, ended=None)
    with lock:
        if sum(1 for j in jobs.values() if not j["ended"]) >= 5:
            return jsonify(error="السيرفر مشغول، جرّب بعد دقيقة."), 429
        jobs[job["id"]] = job
    pool.submit(run, job)
    return jsonify(id=job["id"])


@app.get("/api/job/<jid>")
def status(jid):
    j = jobs.get(jid)
    if not j:
        return jsonify(state="error", error="انتهت المهلة أو السيرفر أعاد التشغيل. جرّب من جديد."), 404
    return jsonify({k: j.get(k) for k in ("state", "percent", "error", "filename", "size")})


@app.get("/api/file/<jid>")
def getfile(jid):
    j = jobs.get(jid)
    if not j or j["state"] != "done" or not os.path.exists(j["path"]):
        return "الملف انتهت مدته، ارجع ونزّله من جديد.", 404
    return send_file(j["path"], as_attachment=True, download_name=j["filename"])


@app.get("/")
def home():
    return Response(PAGE, mimetype="text/html", headers={"X-TSave": "1", "Cache-Control": "no-cache"})


@app.get("/manifest.webmanifest")
def manifest():
    icons = [{"src": f"/icon-{s}.png", "sizes": f"{s}x{s}", "type": "image/png", "purpose": p}
             for s in (192, 512) for p in ("any", "maskable")]
    r = jsonify(id="/", name="T-SAVE", short_name="T-SAVE", description="تحميل فيديو و MP3 بدون إعلانات",
                lang="ar", dir="rtl", start_url="/", scope="/", display="standalone",
                orientation="portrait", background_color="#0b0b0c", theme_color="#0b0b0c", icons=icons,
                share_target={"action": "/", "method": "GET",
                              "params": {"title": "title", "text": "text", "url": "url"}})
    r.mimetype = "application/manifest+json"
    return r


@app.get("/sw.js")
def sw():
    return Response(SW, mimetype="text/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/icon-<int:size>.png")
def icon(size):
    if size not in ICONS:
        return "", 404
    return Response(base64.b64decode(ICONS[size]), mimetype="image/png",
                    headers={"Cache-Control": "public, max-age=86400"})


PAGE = r'''<!DOCTYPE html>
<html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>T-SAVE</title><meta name="theme-color" content="#0b0b0c">
<link rel="manifest" href="/manifest.webmanifest"><link rel="icon" href="/icon-192.png"><link rel="apple-touch-icon" href="/icon-192.png">
<style>
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
[hidden]{display:none!important}
html{background:#0b0b0c}
body{margin:0;min-height:100dvh;color:#fff;font:17px/1.6 system-ui,"Noto Sans Arabic",sans-serif;
 background:linear-gradient(135deg,#0b0b0c 0 50%,#d3121d 50%) top/100% 250px no-repeat #0b0b0c;display:flex;justify-content:center}
main{width:100%;max-width:480px;padding:calc(28px + env(safe-area-inset-top)) 18px 24px;display:flex;flex-direction:column;gap:16px}
header{display:flex;align-items:center;gap:14px;height:112px}
header img{width:84px;height:84px;border-radius:6px;border:2px solid #fff}
.plate{background:#0b0b0c;padding:6px 14px 8px}
h1{margin:0;font-size:32px;line-height:1.15;letter-spacing:1px;font-weight:900;direction:ltr;text-align:right}
.plate p{margin:0;color:#c9c9ce;font-size:14px}
.card{background:#19191b;border:1px solid #333337;border-radius:10px;padding:16px;display:flex;flex-direction:column;gap:12px}
label{font-size:14px;color:#c9c9ce;margin-bottom:-6px}
input{width:100%;min-height:54px;background:#0b0b0c;border:1px solid #55555c;border-radius:8px;color:#fff;font:inherit;padding:0 14px}
input:focus{outline:2px solid #ff4751;border-color:transparent}
#url{direction:ltr;text-align:left}
::placeholder{color:#8f8f97}#url::placeholder{direction:rtl;text-align:right}
button,.btn{font:inherit;font-weight:700;border:0;border-radius:8px;min-height:54px;cursor:pointer;color:#fff;text-decoration:none;display:flex;align-items:center;justify-content:center;gap:10px}
button:focus-visible,.btn:focus-visible{outline:3px solid #fff;outline-offset:2px}
#paste{background:#333337}
.two{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.two button{min-height:92px;font-size:20px;flex-direction:column;gap:4px}
#video{background:#d3121d}#mp3{background:#fff;color:#0b0b0c}
button:disabled{opacity:.45}
svg{width:28px;height:28px;fill:none;stroke:currentColor;stroke-width:2.2;stroke-linecap:round;stroke-linejoin:round}
#msg{font-weight:700;overflow-wrap:anywhere}
.bar{height:12px;background:#333337;border-radius:3px;overflow:hidden}
.bar i{display:block;height:100%;width:0;background:#d3121d;transition:width .4s}
.bar.wait i{width:35%;animation:go 1.3s linear infinite}
@keyframes go{from{transform:translateX(100%)}to{transform:translateX(-290%)}}
@media(prefers-reduced-motion:reduce){.bar.wait i{animation:none;width:100%;opacity:.5}}
#save{background:#d3121d;font-size:19px}
.err #msg{color:#ff9aa0}
#wake{font-size:14px;color:#c9c9ce;text-align:center;margin:0}
footer{margin-top:auto;padding-top:12px;display:flex;flex-direction:column;gap:10px;align-items:center;color:#c9c9ce;font-size:14px}
footer .two{width:100%}footer .btn{min-height:48px;border:1px solid #55555c;font-size:15px}
</style></head><body><main>
<header><img src="/icon-192.png" alt=""><div class="plate"><h1>T-SAVE</h1><p>فيديو و MP3 بدون إعلانات</p></div></header>
<section class="card">
 <label for="url">رابط المقطع</label>
 <input id="url" type="url" inputmode="url" autocomplete="off" placeholder="الصق الرابط هنا">
 <button id="paste" type="button">لصق الرابط</button>
 <label for="name">اسم الملف (اختياري)</label>
 <input id="name" maxlength="90" autocomplete="off" placeholder="اتركه فارغ حتى يبقى الاسم الأصلي">
 <div class="two">
  <button id="video" type="button"><svg viewBox="0 0 24 24"><rect x="2.5" y="5" width="13" height="14" rx="1.5"/><path d="M15.5 10.5l6-3.5v10l-6-3.5"/></svg>فيديو</button>
  <button id="mp3" type="button"><svg viewBox="0 0 24 24"><path d="M9 18V5l11-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="17" cy="16" r="3"/></svg>MP3</button>
 </div>
</section>
<p id="wake" role="status" hidden>السيرفر دا يصحى، ممكن ياخذ دقيقة...</p>
<section class="card" id="box" hidden>
 <div id="msg" role="status"></div><div class="bar" id="bar"><i></i></div>
 <a class="btn" id="save" hidden>حفظ الملف</a>
</section>
<footer><div class="two"><a class="btn" href="tg://resolve?domain=TOOM_0">قناة توم</a><a class="btn" href="tg://resolve?domain=TOOM_16">حساب توم</a></div>
<div>برمجة وتصميم <bdi>𝑻 𝑶 𝑶 𝑴 ➛⁰</bdi></div></footer>
</main><script>
const $=i=>document.getElementById(i), sleep=t=>new Promise(r=>setTimeout(r,t));
const link=s=>((s||'').match(/https?:\/\/[^\s<>"']+/)||[''])[0];
let store={get(k){try{return localStorage.getItem(k)||''}catch(e){return ''}},set(k,v){try{localStorage.setItem(k,v)}catch(e){}}};
if('serviceWorker' in navigator)navigator.serviceWorker.register('/sw.js').catch(()=>{});
const q=new URLSearchParams(location.search), shared=link(q.get('url'))||link(q.get('text'))||link(q.get('title'));
if(shared){$('url').value=shared;history.replaceState(null,'','/')}
let waking=null;
function wake(){ // ينتظر السيرفر المجاني لحد ما يصحى
  if(waking)return waking;
  const t=setTimeout(()=>$('wake').hidden=false,1500);
  waking=(async()=>{
    for(let i=0;i<50;i++){
      try{const r=await fetch('/api/ping',{cache:'no-store'});if(r.ok&&(await r.json()).ok)return true}catch(e){}
      await sleep(3000);
    }
    return false;
  })().finally(()=>{clearTimeout(t);$('wake').hidden=true;waking=null});
  return waking;
}
wake();
function show(m,{pct=null,wait=false,err=false,save=null}={}){
  $('box').hidden=false;$('box').classList.toggle('err',err);$('msg').textContent=m;
  $('bar').hidden=err||!!save;$('bar').classList.toggle('wait',wait);
  $('bar').firstChild.style.width=wait?'':(pct||0)+'%';
  $('save').hidden=!save;if(save)$('save').href=save;
}
$('paste').onclick=async()=>{
  try{const t=link(await navigator.clipboard.readText());
    if(t)$('url').value=t;else show('ما لگيت رابط بالحافظة. انسخ رابط المقطع أول.',{err:true})}
  catch(e){$('url').focus();show('اضغط ضغطة طويلة على الخانة واختار لصق.',{err:true})}
};
async function go(kind,again){
  const url=link($('url').value);
  if(!url)return show('الصق رابط المقطع أول.',{err:true});
  $('video').disabled=$('mp3').disabled=true;
  let retry=false;
  try{
    show('دا أتصل بالسيرفر...',{wait:true});
    $('box').scrollIntoView({behavior:'smooth',block:'nearest'});
    if(!await wake())return show('السيرفر ما رد. جرّب بعد شوية.',{err:true});
    const r=await fetch('/api/start',{method:'POST',headers:{'Content-Type':'application/json','X-Pin':encodeURIComponent(store.get('pin'))},
      body:JSON.stringify({url,kind,name:$('name').value})});
    const d=await r.json();
    if(d.pin&&!again){const p=prompt('اكتب الرمز السري');if(p){store.set('pin',p.trim());retry=true;return}}
    if(!r.ok)return show(d.error,{err:true});
    for(let fails=0;;){
      await sleep(1200);
      let j;try{j=await(await fetch('/api/job/'+d.id,{cache:'no-store'})).json();fails=0}
      catch(e){if(++fails>15)throw e;continue}
      if(j.state==='error')return show(j.error,{err:true});
      if(j.state==='done'){
        const f='/api/file/'+d.id;
        show('جاهز: '+j.filename+' ('+(j.size/1048576).toFixed(1)+' ميگا)',{save:f});
        $('name').value='';$('save').click();return;
      }
      if(j.state==='downloading')show('دا ينزل... '+j.percent+'%',{pct:j.percent});
      else show({queued:'بالانتظار...',reading:'دا أقره الرابط...',converting:'دا أجهز الملف...'}[j.state],{wait:true});
    }
  }catch(e){show('انقطع الاتصال. جرّب مرة ثانية.',{err:true})}
  finally{$('video').disabled=$('mp3').disabled=false;if(retry)go(kind,true)}
}
$('video').onclick=()=>go('video');$('mp3').onclick=()=>go('mp3');
</script></body></html>
'''

SW = r'''const C='tsave-v1';
self.addEventListener('install',e=>{self.skipWaiting()});
self.addEventListener('activate',e=>{e.waitUntil(clients.claim())});
self.addEventListener('fetch',e=>{
  const u=new URL(e.request.url);
  if(e.request.method!=='GET'||u.origin!==location.origin||u.pathname!=='/')return;
  e.respondWith((async()=>{
    const c=await caches.open(C), hit=await c.match('/');
    const net=fetch(e.request).then(async r=>{
      if(r.ok&&r.headers.get('X-TSave'))await c.put('/',r.clone());
      return r;
    });
    if(hit){e.waitUntil(net.catch(()=>{}));return hit}
    return net;
  })());
});
'''

ICONS = {192: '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', 512: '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'}

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))

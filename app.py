"""내 미디어 허브 서버: 유튜브 영상을 받아 구간을 자르고 브라우저로 돌려준다.

환경 변수
  ACCESS_KEY  필수. 페이지에 넣는 비밀번호. 다른 사람이 서버를 쓰지 못하게 막는다.
  MAX_MINUTES 선택. 한 번에 받을 수 있는 최대 길이(분). 기본 180.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.background import BackgroundTask

ACCESS_KEY = os.environ.get("ACCESS_KEY", "")
MAX_MINUTES = int(os.environ.get("MAX_MINUTES", "180"))
QUALITIES = {"144", "240", "360", "480", "720", "1080", "1440", "2160", "best", "mp3"}
YT_ID = re.compile(r"(?:v=|youtu\.be/|shorts/|embed/|live/)([\w-]{11})")

app = FastAPI(title="media-hub-server")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET"], allow_headers=["*"])


def check_key(key: str) -> None:
    if not ACCESS_KEY:
        raise HTTPException(500, "서버에 ACCESS_KEY가 설정되지 않았어요.")
    if key != ACCESS_KEY:
        raise HTTPException(401, "비밀번호가 맞지 않아요.")


def to_secs(t: str | None) -> float | None:
    if t is None or t.strip() == "":
        return None
    t = t.strip()
    if re.fullmatch(r"\d+", t):
        # 숫자만 적으면 뒤에서부터 두 자리씩 초·분·시: 1500 → 15:00, 13000 → 1:30:00
        total, mul = 0.0, 1
        while t:
            total += int(t[-2:]) * mul
            t, mul = t[:-2], mul * 60
        return total
    if re.fullmatch(r"\d+\.\d+", t):
        return float(t)
    parts = t.split(":")
    if not all(re.fullmatch(r"\d+(\.\d+)?", p) for p in parts) or len(parts) > 3:
        raise HTTPException(400, "시간은 1:05 또는 105처럼 적어 주세요.")
    total = 0.0
    for p in parts:
        total = total * 60 + float(p)
    return total


def fmt(s: float) -> str:
    s = int(s)
    h, m, x = s // 3600, s % 3600 // 60, s % 60
    return f"{h}:{m:02d}:{x:02d}" if h else f"{m}:{x:02d}"


def _ffmpeg() -> str | None:
    """ffmpeg 위치. 서버에 깔린 게 없으면 pip로 받은 imageio-ffmpeg 것을 쓴다 (Docker 없이 동작)."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


FFMPEG = _ffmpeg()


def _deno() -> str | None:
    """유튜브 확인 문제를 푸는 데 쓰는 deno. pip로 받은 것을 찾는다."""
    found = shutil.which("deno") or os.path.join(os.path.dirname(sys.executable), "deno")
    return found if found and os.path.exists(found) else None


DENO = _deno()
PROXY = os.environ.get("YTDLP_PROXY", "").strip()

# 유튜브 확인(PO 토큰)을 대신 만들어 주는 공개 프로그램 bgutil-ytdlp-pot-provider.
# 서버가 켜질 때 한 번 받아서 준비하고, 준비되면 yt-dlp가 알아서 쓴다.
POT_HOME = os.path.join(os.path.expanduser("~"), "bgutil-ytdlp-pot-provider", "server")
POT = {"state": "준비 전"}


def _pot_ready() -> bool:
    return (os.path.isfile(os.path.join(POT_HOME, "src", "generate_once.ts"))
            and os.path.isdir(os.path.join(POT_HOME, "node_modules")))


def _pot_setup() -> None:
    if os.environ.get("POT_DISABLE"):
        POT["state"] = "꺼 둠"
        return
    if _pot_ready():
        POT["state"] = "준비됨"
        return
    if not DENO or not shutil.which("git"):
        POT["state"] = "준비 못 함: deno나 git이 없어요"
        return
    POT["state"] = "준비 중"
    repo = os.path.dirname(POT_HOME)
    try:
        if not os.path.isdir(repo):
            r = subprocess.run(["git", "clone", "--depth", "1", "--branch", "2.0.2",
                                "https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git", repo],
                               capture_output=True, text=True, timeout=300)
            if r.returncode != 0:
                shutil.rmtree(repo, ignore_errors=True)
                subprocess.run(["git", "clone", "--depth", "1",
                                "https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git", repo],
                               capture_output=True, text=True, timeout=300, check=True)
        env = dict(os.environ, DENO_NO_PROMPT="1", DENO_NO_UPDATE_CHECK="1")
        r = subprocess.run([DENO, "install", "--allow-scripts=npm:canvas", "--frozen"], cwd=POT_HOME,
                           capture_output=True, text=True, timeout=900, env=env)
        if r.returncode != 0:
            r = subprocess.run([DENO, "install", "--allow-scripts=npm:canvas"], cwd=POT_HOME,
                               capture_output=True, text=True, timeout=900, env=env)
        POT["state"] = "준비됨" if _pot_ready() else "준비 못 함: " + (r.stderr or r.stdout)[-300:]
    except Exception as e:
        POT["state"] = "준비 못 함: " + str(e)[-300:]


threading.Thread(target=_pot_setup, daemon=True).start()

# 유튜브가 막으면 다른 접속 방식(클라이언트)으로 차례대로 다시 해 본다.
CLIENTS = [None, "tv,web_safari", "mweb", "android_vr,tv_downgraded", "web_embedded"]


def is_blocked(err: str) -> bool:
    e = err.lower()
    return ("sign in to confirm" in e or "not a bot" in e or "http error 403" in e
            or "requested format is not available" in e or "po token" in e)


def run(cmd: list[str], timeout: int, client: str | None = None, job: dict | None = None) -> subprocess.CompletedProcess:
    if cmd and cmd[0] == "yt-dlp":
        extra = ["--force-ipv4"]
        if FFMPEG:
            extra += ["--ffmpeg-location", FFMPEG]
        if DENO:
            extra += ["--js-runtimes", f"deno:{DENO}"]
        if PROXY:
            extra += ["--proxy", PROXY]
        cookies = os.environ.get("COOKIES_FILE")
        if cookies and os.path.exists(cookies):
            extra += ["--cookies", cookies]
        if POT.get("state") == "준비됨":
            extra += ["--extractor-args", f"youtubepot-bgutilscript:server_home={POT_HOME}"]
        if client:
            extra += ["--extractor-args", f"youtube:player_client={client}"]
        cmd = [sys.executable, "-m", "yt_dlp"] + extra + cmd[1:]
    if job is None:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    job["proc"] = p
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        p.communicate()
        raise
    finally:
        job["proc"] = None
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


def run_yt(cmd: list[str], timeout: int, cleanup=None, job: dict | None = None) -> subprocess.CompletedProcess:
    """막히면 클라이언트를 바꿔 가며 다시 시도한다."""
    r = None
    for i, c in enumerate(CLIENTS, 1):
        if job is not None:
            if job.get("state") == "cancel":
                break
            job["msg"] = f"유튜브에서 받는 중이에요 (방식 {i}/{len(CLIENTS)})"
        if cleanup:
            cleanup()
        r = run(cmd, timeout, c, job)
        if r.returncode == 0 or not is_blocked(r.stderr):
            return r
    return r


def friendly(err: str) -> str:
    e = err.lower()
    if is_blocked(err):
        return "유튜브가 이 서버를 로봇으로 보고 막았어요. 여러 방식으로 다시 시도했지만 안 됐어요. 잠시 뒤에 다시 해 보세요." + (
            "" if POT.get("state") == "준비됨" else " (확인 통과 프로그램: " + POT.get("state", "") + ")")
    if "private video" in e:
        return "비공개 영상이라 받을 수 없어요."
    if "age-restricted" in e or "confirm your age" in e or "age restricted" in e:
        return "연령 제한 영상이라 받을 수 없어요."
    if "video unavailable" in e or "this video is not available" in e:
        return "볼 수 없는 영상이에요."
    if "unable to download" in e or "connection" in e or "timed out" in e or "tunnel" in e:
        return "서버가 유튜브에 접속하지 못했어요. 잠시 뒤에 다시 해 보세요."
    return "영상을 받지 못했어요."


PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")


@app.get("/")
def home():
    """같은 주소에서 페이지를 열어야 브라우저가 서버 접속·썸네일·다운로드를 막지 않는다."""
    if os.path.exists(PAGE):
        with open(PAGE, encoding="utf-8") as f:
            html = f.read().replace("<!--MH_SELF-->", "<script>window.MH_SELF=1</script>", 1)
        return HTMLResponse(html)
    return {"ok": True, "service": "media-hub-server", "po_token": POT["state"]}


@app.get("/health")
def health():
    return {"ok": True, "service": "media-hub-server", "po_token": POT["state"]}


def prepare(url, key, quality, start, end):
    check_key(key)
    m = YT_ID.search(url) or (re.fullmatch(r"[\w-]{11}", url) and re.match(r"([\w-]{11})", url))
    if not m:
        raise HTTPException(400, "유튜브 영상 링크를 확인해 주세요.")
    vid = m.group(1)
    if quality not in QUALITIES:
        raise HTTPException(400, "화질 값이 올바르지 않아요.")
    s, e = to_secs(start), to_secs(end)
    if s is not None and e is not None and e <= s:
        raise HTTPException(400, "끝 시간이 시작보다 뒤여야 해요.")
    if s is not None and e is not None and (e - s) > MAX_MINUTES * 60:
        raise HTTPException(400, f"한 번에 {MAX_MINUTES}분까지만 받을 수 있어요.")
    work = tempfile.mkdtemp(prefix="mh_")
    cmd = ["yt-dlp", "--no-playlist", "--no-progress", "--restrict-filenames",
           "-o", os.path.join(work, "%(title).80s.%(ext)s")]
    if quality == "mp3":
        cmd += ["-f", "ba/b", "-x", "--audio-format", "mp3"]
    elif quality == "best":
        cmd += ["-f", "bv*+ba/b", "--merge-output-format", "mp4"]
    else:
        cmd += ["-f", f"bv*[height<={quality}]+ba/b[height<={quality}]/b", "--merge-output-format", "mp4"]
    if s is not None or e is not None:
        a = fmt(s) if s is not None else "0:00"
        b = fmt(e) if e is not None else "inf"
        cmd += ["--download-sections", f"*{a}-{b}", "--force-keyframes-at-cuts"]
    cmd.append(f"https://www.youtube.com/watch?v={vid}")
    return work, cmd, s, e


def execute(work, cmd, s, e, job=None):
    """영상을 받아서 (경로, 파일 이름)을 돌려준다. 실패하면 HTTPException."""
    def clean():
        for f in os.listdir(work):
            try:
                os.remove(os.path.join(work, f))
            except OSError:
                pass
    try:
        r = run_yt(cmd, timeout=1500, cleanup=clean, job=job)
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "너무 오래 걸려서 멈췄어요. 구간을 짧게 하거나 화질을 낮춰 주세요.")
    if job is not None and job.get("state") == "cancel":
        raise HTTPException(499, "받기를 취소했어요.")
    files = [f for f in os.listdir(work) if not f.endswith((".part", ".ytdl"))]
    if r.returncode != 0 or not files:
        if job is not None:
            job["detail"] = (r.stderr or "").strip().splitlines()[-1:] and (r.stderr or "").strip().splitlines()[-1][:300]
        raise HTTPException(502, friendly(r.stderr))
    path = os.path.join(work, max(files, key=lambda f: os.path.getsize(os.path.join(work, f))))
    name = os.path.basename(path)
    if s is not None or e is not None:
        stem, ext = os.path.splitext(name)
        name = f"{stem}_{(fmt(s) if s is not None else '0.00').replace(':', '.')}-{(fmt(e) if e is not None else 'end').replace(':', '.')}{ext}"
    return path, name


@app.get("/download")
def download(url: str, key: str, quality: str = "720", start: str | None = None, end: str | None = None):
    work, cmd, s, e = prepare(url, key, quality, start, end)
    try:
        path, name = execute(work, cmd, s, e)
    except HTTPException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    return FileResponse(path, filename=name, media_type="application/octet-stream",
                        background=BackgroundTask(shutil.rmtree, work, True))


# 오래 걸리는 받기는 작업으로 돌린다: 시작 → 상태 확인 → 파일 받기. 연결이 오래 붙잡혀 끊기는 일을 막는다.
JOBS: dict[str, dict] = {}


def _gc_jobs():
    now = time.time()
    for jid, j in list(JOBS.items()):
        if now - j["t0"] > 3600 and j["state"] != "run":
            shutil.rmtree(j["work"], ignore_errors=True)
            JOBS.pop(jid, None)


@app.get("/job/start")
def job_start(url: str, key: str, quality: str = "720", start: str | None = None, end: str | None = None):
    _gc_jobs()
    if sum(1 for j in JOBS.values() if j["state"] == "run") >= 2:
        raise HTTPException(429, "이미 받고 있는 영상이 있어요. 끝난 뒤에 다시 해 주세요.")
    work, cmd, s, e = prepare(url, key, quality, start, end)
    jid = uuid.uuid4().hex
    job = {"state": "run", "msg": "준비 중이에요", "t0": time.time(), "work": work, "proc": None}
    JOBS[jid] = job

    def go():
        try:
            job["path"], job["name"] = execute(work, cmd, s, e, job)
            if job["state"] != "cancel":
                job["state"], job["msg"] = "done", "다 받았어요"
        except HTTPException as ex:
            if job["state"] != "cancel":
                job["state"], job["msg"] = "err", ex.detail
        except Exception as ex:  # noqa: BLE001
            job["state"], job["msg"] = "err", "서버에서 문제가 생겼어요."
            job["detail"] = str(ex)[:300]
    threading.Thread(target=go, daemon=True).start()
    return {"id": jid}


def _job(jid: str, key: str) -> dict:
    check_key(key)
    j = JOBS.get(jid)
    if not j:
        raise HTTPException(404, "작업을 찾지 못했어요. 서버가 다시 켜졌을 수 있어요. 다시 받아 주세요.")
    return j


@app.get("/job/{jid}")
def job_status(jid: str, key: str):
    j = _job(jid, key)
    return {"state": j["state"], "msg": j["msg"], "sec": int(time.time() - j["t0"]),
            "detail": j.get("detail") or "", "po_token": POT.get("state")}


@app.get("/job/{jid}/file")
def job_file(jid: str, key: str):
    j = _job(jid, key)
    if j["state"] != "done":
        raise HTTPException(409, "아직 준비되지 않았어요.")
    return FileResponse(j["path"], filename=j["name"], media_type="application/octet-stream")


@app.get("/job/{jid}/cancel")
def job_cancel(jid: str, key: str):
    j = _job(jid, key)
    if j["state"] == "run":
        j["state"], j["msg"] = "cancel", "받기를 취소했어요."
        p = j.get("proc")
        if p:
            try:
                p.kill()
            except Exception:  # noqa: BLE001
                pass
    return {"ok": True}


CID_PATTERNS = [re.compile(x) for x in (
    r'"externalId"\s*:\s*"(UC[\w-]{22})"',
    r'<meta itemprop="(?:identifier|channelId)" content="(UC[\w-]{22})"',
    r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]{22})"',
    r'"videoDetails".{0,4000}?"channelId"\s*:\s*"(UC[\w-]{22})"',
    r'"channelId"\s*:\s*"(UC[\w-]{22})"',
)]
CNAME = re.compile(r'"(?:ownerChannelName|author)"\s*:\s*"([^"]{1,100})"')


def page_cid(url: str) -> tuple[str, str]:
    """유튜브 페이지 글에서 채널 ID와 이름을 찾는다. 영상 받기와 달리 막힐 일이 적다."""
    try:
        html = get_text(url)
    except Exception:
        return "", ""
    cid = next((m.group(1) for p in CID_PATTERNS if (m := p.search(html))), "")
    n = CNAME.search(html)
    return cid, (n.group(1) if n else "")


@app.get("/resolve")
def resolve(url: str, key: str):
    """유튜브 @아이디 주소나 영상 주소를 UC로 시작하는 채널 ID로 바꾼다."""
    check_key(key)
    m = re.search(r"(UC[\w-]{22})", url)
    if m:
        return {"channel_id": m.group(1)}
    v = YT_ID.search(url)
    if v:
        watch = f"https://www.youtube.com/watch?v={v.group(1)}"
        cid, name = page_cid(watch)
        if not cid:
            try:
                o = json.loads(get_text("https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(watch)))
                name = o.get("author_name", "")
                cid, _ = page_cid(o.get("author_url", ""))
            except Exception:
                pass
        if not cid:
            r = run_yt(["yt-dlp", "--skip-download", "--no-playlist", "--print", "%(channel_id)s\t%(channel)s", watch], timeout=60)
            line = (r.stdout.strip().splitlines() or [""])[0].split("\t")
            if re.fullmatch(r"UC[\w-]{22}", line[0]):
                cid, name = line[0], (line[1] if len(line) > 1 else name)
        if not cid:
            raise HTTPException(404, "영상의 채널을 찾지 못했어요.")
        return {"channel_id": cid, "name": name}
    if not re.match(r"^(https?://)?(www\.|m\.)?youtube\.com/", url) and not url.startswith("@"):
        raise HTTPException(400, "유튜브 채널 링크만 바꿀 수 있어요.")
    target = url if not url.startswith("@") else f"https://www.youtube.com/{url}"
    target = target.split("?")[0].split("#")[0]
    if not target.startswith("http"):
        target = "https://" + target
    target = re.sub(r"/(videos|featured|shorts|streams|about)/?$", "", target).rstrip("/")
    cid, _ = page_cid(target)
    if not cid:
        r = run_yt(["yt-dlp", "--flat-playlist", "--playlist-items", "1", "--print", "channel_id", target + "/videos"], timeout=60)
        cid = (r.stdout.strip().splitlines() or [""])[0]
    if not re.fullmatch(r"UC[\w-]{22}", cid):
        raise HTTPException(404, "채널을 찾지 못했어요. 채널 주소를 다시 확인해 주세요.")
    return {"channel_id": cid}


UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
      "Accept-Language": "ko-KR,ko;q=0.9", "Cookie": "CONSENT=YES+1; SOCS=CAI"}
OG_IMAGE = re.compile(r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]+content=["\']([^"\']+)', re.I)
OG_IMAGE2 = re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\']', re.I)


def get_text(url: str, limit: int = 1_500_000) -> str:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=12) as f:
        return f.read(limit).decode("utf-8", "replace")


@app.get("/avatar")
def avatar(url: str, key: str):
    """채널·계정 링크의 프로필 사진 주소를 찾아 준다. 못 찾으면 image가 빈 값."""
    import json
    check_key(key)
    if not re.match(r"^https?://", url):
        url = "https://" + url
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(400, "링크를 확인해 주세요.")
    host = parsed.hostname.lower()
    for p in ("www.", "m."):
        if host.startswith(p):
            host = host[len(p):]
    seg = [s for s in parsed.path.split("/") if s]
    image = ""
    try:
        if host == "chzzk.naver.com" and seg:
            j = json.loads(get_text(f"https://api.chzzk.naver.com/service/v1/channels/{urllib.parse.quote(seg[-1])}", 500_000))
            image = (j.get("content") or {}).get("channelImageUrl") or ""
        elif re.search(r"(sooplive\.co\.kr|afreecatv\.com)$", host) and seg:
            uid = re.sub(r"[^\w]", "", seg[0])
            if uid:
                image = f"https://stimg.sooplive.co.kr/LOGO/{uid[:2]}/{uid}/{uid}.jpg"
        else:
            if host == "youtube.com":
                m = re.search(r"/channel/(UC[\w-]{22})", parsed.path)
                page = f"https://www.youtube.com/channel/{m.group(1)}" if m else url.split("?")[0]
            else:
                page = url
            html = get_text(page)
            m = OG_IMAGE.search(html) or OG_IMAGE2.search(html)
            if m:
                image = m.group(1).replace("&amp;", "&")
    except Exception:
        image = ""
    if image and not image.startswith("https://"):
        image = ""
    return {"image": image}


@app.get("/feed")
def feed(channel_id: str, key: str):
    """유튜브 채널의 최신 영상 15개를 돌려준다."""
    check_key(key)
    if not re.fullmatch(r"UC[\w-]{22}", channel_id):
        raise HTTPException(400, "채널 ID가 올바르지 않아요.")
    rss = "https://www.youtube.com/feeds/videos.xml?channel_id=" + urllib.parse.quote(channel_id)
    root = None
    for _ in range(2):
        try:
            root = ET.fromstring(get_text(rss).encode())
            break
        except Exception:
            continue
    if root is None:
        raise HTTPException(502, "유튜브가 최신 영상 목록을 주지 않았어요. 잠시 뒤 새로고침해 보세요.")
    ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
    items = []
    for en in root.findall("a:entry", ns):
        items.append({
            "id": en.findtext("yt:videoId", "", ns),
            "title": en.findtext("a:title", "", ns),
            "published": en.findtext("a:published", "", ns),
        })
    return JSONResponse({"channel": root.findtext("a:title", "", ns), "items": items})


def _x_items_from_json(obj) -> list[dict]:
    """fxtwitter 응답에서 글 목록을 찾는다(구조가 조금 바뀌어도 되게 넓게 찾음)."""
    out = []

    def walk(o):
        if isinstance(o, dict):
            tid = str(o.get("id") or o.get("id_str") or "")
            text = o.get("text") or o.get("full_text") or o.get("raw_text") or ""
            if isinstance(text, dict):
                text = text.get("text", "")
            if re.fullmatch(r"\d{6,25}", tid) and isinstance(text, str) and ("created_at" in o or "created_timestamp" in o):
                ts = o.get("created_timestamp")
                when = (__import__("datetime").datetime.utcfromtimestamp(ts).isoformat() + "Z") if isinstance(ts, (int, float)) else o.get("created_at", "")
                img = ""
                media = o.get("media") or {}
                for k in ("photos", "all", "videos"):
                    for m in (media.get(k) or []) if isinstance(media, dict) else []:
                        img = m.get("thumbnail_url") or m.get("url") or ""
                        if img:
                            break
                    if img:
                        break
                out.append({"id": tid, "text": re.sub(r"\s*https://t\.co/\w+$", "", text), "time": when, "img": img})
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(obj)
    return out


def _x_fx(user: str) -> list[dict]:
    try:
        return _x_items_from_json(json.loads(get_text(f"https://api.fxtwitter.com/2/profile/{user}/statuses")))
    except Exception:
        return []


def _x_rss(user: str) -> list[dict]:
    try:
        root = ET.fromstring(get_text(f"https://fxtwitter.com/{user}/feed.xml").encode())
    except Exception:
        return []
    items = []
    for it in root.iter("item"):
        link = it.findtext("link") or ""
        m = re.search(r"/status/(\d+)", link)
        if not m:
            continue
        desc = it.findtext("description") or ""
        img = re.search(r'<img[^>]+src="([^"]+)"', desc)
        text = re.sub(r"<[^>]+>", " ", it.findtext("title") or desc).strip()
        items.append({"id": m.group(1), "text": re.sub(r"\s+", " ", text)[:280], "time": it.findtext("pubDate") or "",
                      "img": img.group(1) if img else ""})
    return items


def _x_syndication(user: str) -> list[dict]:
    try:
        html = get_text("https://syndication.twitter.com/srv/timeline-profile/screen-name/" + user)
        m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.S)
        return _x_items_from_json(json.loads(m.group(1))) if m else []
    except Exception:
        return []


X_CACHE: dict[str, list] = {}


@app.get("/xfeed")
def xfeed(user: str, key: str):
    """X(트위터) 계정의 최근 글을 로그인 없이 가져온다. 여러 길을 차례로 시도한다."""
    check_key(key)
    if not re.fullmatch(r"\w{1,15}", user):
        raise HTTPException(400, "X 아이디가 올바르지 않아요.")
    for _ in range(2):
        for way in (_x_fx, _x_rss, _x_syndication):
            items = way(user)
            if items:
                X_CACHE[user.lower()] = items[:20]
                return JSONResponse({"items": items[:20]})
    if user.lower() in X_CACHE:
        return JSONResponse({"items": X_CACHE[user.lower()], "stale": True})
    raise HTTPException(502, "X가 지금은 글을 안 보여 줘요. 원본에서 봐 주세요.")

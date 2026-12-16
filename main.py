import os, json, time, psutil, asyncio, subprocess, logging, random, requests, traceback, sys, threading, re
from datetime import datetime, timezone
from fastapi import FastAPI, HTTPException, Request, Form
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from concurrent.futures import ThreadPoolExecutor
import yt_dlp

# ============================================================
# Config (env)
# ============================================================
APP_PASSWORD = os.getenv('APP_PASSWORD', 'admin123')
API_KEY = os.getenv('API_KEY', 'default_key_123')
PROXY_URL = os.getenv('PROXY_URL')
STITCH_API_KEY = os.getenv('STITCH_API_KEY', '')
DATA_DIR = os.getenv('DATA_DIR', '/data')
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except PermissionError:
    DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
    os.makedirs(DATA_DIR, exist_ok=True)

API_ENABLED_FILE = os.path.join(DATA_DIR, 'api_enabled.json')

app = FastAPI()

def _serve_page(filename):
    path = os.path.join("static", filename)
    with open(path, "r") as f:
        html = f.read()
    html = html.replace("STITCH_API_KEY_PLACEHOLDER", STITCH_API_KEY)
    html = html.replace(
        '<meta name="stitch-api-key" content="STITCH_API_KEY_PLACEHOLDER"/>',
        '<script>window.STITCH_API_KEY="' + STITCH_API_KEY + '";</script>\n<meta name="stitch-api-key" content="' + STITCH_API_KEY + '"/>'
    )
    return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})

executor = ThreadPoolExecutor(max_workers=10)

# ffmpeg checado UMA VEZ no boot: o /test-health e chamado pelo healthcheck do
# Docker a cada 5s e nao pode spawnar um processo (bloqueante) por chamada.
try:
    _FFMPEG_OK = subprocess.run(
        ['ffmpeg', '-version'], capture_output=True, timeout=10).returncode == 0
except Exception:
    _FFMPEG_OK = False

# ============================================================
# Proxy pool (port do SmartProxyPool do OFM — quarentena com cooldown,
# health check neutro, rotacao round-robin). Ver proxy_pool.py.
# ============================================================
from proxy_pool import SmartProxyPool, is_content_error, classify_error

# Deadlines (incidente 14/dez): o cliente OpenShorts tem deadline total de
# 1800s incluindo os retries dele. Uma requisicao aqui precisa concluir ou
# FALHAR com motivo bem antes disso — nunca pendurar >6 min em proxies
# publicos lentos nem responder 200 com corpo vazio.
DOWNLOAD_DEADLINE_S = float(os.getenv('YTDLP_DOWNLOAD_DEADLINE_S', '540'))
FIRST_BYTE_TIMEOUT_S = float(os.getenv('YTDLP_FIRST_BYTE_TIMEOUT_S', '60'))
STALL_TIMEOUT_S = float(os.getenv('YTDLP_STALL_TIMEOUT_S', '90'))
FRP_RETRIES = int(os.getenv('YTDLP_FRP_RETRIES', '3'))
MAX_PUBLIC_ATTEMPTS = int(os.getenv('YTDLP_MAX_PUBLIC_ATTEMPTS', '3'))
INFO_DEADLINE_S = float(os.getenv('YTDLP_INFO_DEADLINE_S', '120'))
INFO_ATTEMPT_TIMEOUT_S = float(os.getenv('YTDLP_INFO_ATTEMPT_TIMEOUT_S', '40'))

proxy_pool = SmartProxyPool(DATA_DIR)
proxy_pool.start_background()


# ============================================================
# Data manager: history (cap 100) + metrics + 30d stats
# ============================================================
HISTORY_CAP = 100
STATS_DAYS = 30
STATS_INTERVAL = 300  # 5 min between snapshots

class DataManager:
    def __init__(self):
        self.history_file = os.path.join(DATA_DIR, 'history.json')
        self.stats_file = os.path.join(DATA_DIR, 'stats30d.json')
        self.init_files()

    def init_files(self):
        for f, default in [(self.history_file, []), (self.stats_file, {"points": []})]:
            try:
                if not os.path.exists(f):
                    with open(f, 'w') as wf: json.dump(default, wf)
            except Exception: pass

    def add_download(self, entry):
        try:
            with open(self.history_file, 'r+') as f:
                data = json.load(f)
                if not isinstance(data, list): data = []
                data.insert(0, entry)
                if len(data) > HISTORY_CAP: data = data[:HISTORY_CAP]
                f.seek(0); json.dump(data, f); f.truncate()
        except Exception: pass

    def get_history(self):
        try:
            with open(self.history_file, 'r') as f: return json.load(f)
        except: return []

    def record_stats(self):
        try:
            cpu = psutil.cpu_percent(interval=0.5)
            mem = psutil.virtual_memory()
            net = psutil.net_io_counters()
            disk = psutil.disk_usage(DATA_DIR)
            point = {
                "ts": time.time(),
                "cpu": round(cpu, 1),
                "ram_pct": round(mem.percent, 1),
                "ram_used_mb": round(mem.used / (1024*1024), 0),
                "ram_total_mb": round(mem.total / (1024*1024), 0),
                "disk_used_gb": round(disk.used / (1024**3), 1),
                "disk_total_gb": round(disk.total / (1024**3), 1),
                "disk_pct": round(disk.percent, 1),
                "net_recv_mbps": round(net.bytes_recv / (1024*1024), 2),
                "net_sent_mbps": round(net.bytes_sent / (1024*1024), 2),
            }
            with open(self.stats_file, 'r+') as f:
                data = json.load(f)
                if not isinstance(data, dict): data = {"points": []}
                pts = data.get("points", [])
                pts.append(point)
                cutoff = time.time() - (STATS_DAYS * 86400)
                pts = [p for p in pts if p["ts"] >= cutoff]
                data["points"] = pts
                f.seek(0); json.dump(data, f, separators=(',', ':')); f.truncate()
        except Exception: pass

    def get_stats(self):
        try:
            with open(self.stats_file, 'r') as f:
                data = json.load(f)
            pts = data.get("points", [])
            daily = {}
            for p in pts:
                d = datetime.fromtimestamp(p["ts"], tz=timezone.utc).strftime("%Y-%m-%d")
                daily.setdefault(d, []).append(p)
            daily_agg = []
            for d, arr in sorted(daily.items()):
                daily_agg.append({
                    "date": d,
                    "cpu_avg": round(sum(x["cpu"] for x in arr)/len(arr), 1),
                    "ram_avg_pct": round(sum(x["ram_pct"] for x in arr)/len(arr), 1),
                    "net_recv_gb": round(sum(x["net_recv_mbps"] for x in arr) * STATS_INTERVAL / (1024**2), 3),
                    "net_sent_gb": round(sum(x["net_sent_mbps"] for x in arr) * STATS_INTERVAL / (1024**2), 3),
                })
            return {"points": pts[-300:], "daily": daily_agg,
                    "current": pts[-1] if pts else None, "count": len(pts)}
        except Exception:
            return {"points": [], "daily": [], "current": None, "count": 0}

data_manager = DataManager()

def _stats_collector():
    while True:
        data_manager.record_stats()
        time.sleep(STATS_INTERVAL)

import threading
threading.Thread(target=_stats_collector, daemon=True).start()

# ============================================================
# Auth helpers
# ============================================================
def is_authenticated(request: Request):
    # Check cookie first (web UI)
    if request.cookies.get('auth_session') == 'authenticated':
        return True
    # Check Authorization header (API access)
    auth_header = request.headers.get('Authorization', '')
    if auth_header.startswith('Bearer '):
        token = auth_header[7:]  # Remove 'Bearer '
        if token == API_KEY:
            return True
    return False

def api_token_enabled():
    try:
        with open(API_ENABLED_FILE) as f:
            return json.load(f).get('enabled', True)
    except Exception:
        return True

def set_api_token(enabled: bool):
    with open(API_ENABLED_FILE, 'w') as f:
        json.dump({"enabled": enabled}, f)

def _detect_platform(url):
    u = (url or '').lower()
    for name in ['youtube', 'youtu.be', 'tiktok', 'instagram', 'twitter', 'x.com',
                 'facebook', 'vimeo', 'twitch', 'soundcloud']:
        if name in u: return name
    return 'other'

# ============================================================
# Streaming download (passa direto pro usuario, nao salva)
# ============================================================
def _build_cmd(url, fmt, proxy, q=0, outtmpl='out.%(ext)s'):
    # Saída em ARQUIVO (nunca '-o -'): com stdout o yt-dlp pula o
    # pós-processamento (-x/--audio-format e merge), e o "MP3" saía como
    # o contêiner original (m4a) rotulado de mp3 — achado da Frente C.
    cmd = ['yt-dlp', url, '--quiet', '--no-warnings', '--no-playlist', '-o', outtmpl,
           '--retries', '2', '--fragment-retries', '2', '--socket-timeout', '20',
           '--extractor-args', 'youtube:player_client=android,mweb,web']
    if proxy:
        cmd += ['--proxy', proxy]
    if fmt == 'mp4':
        if q and q > 0:
            cmd += ['-f', f'bestvideo[height<={q}][ext=mp4]+bestaudio[ext=m4a]/best[height<={q}]']
        else:
            cmd += ['-f', 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best']
        cmd += ['--merge-output-format', 'mp4']
    else:
        cmd += ['-f', 'bestaudio/best', '-x', '--audio-format', 'mp3']
        if q and q > 0:
            cmd += ['--audio-quality', f'{q}k']
        else:
            cmd += ['--audio-quality', '192k']
    return cmd

class DownloadError(Exception):
    """Falha de download com status HTTP explicito (nunca 200 vazio)."""
    def __init__(self, status, detail):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _run_attempt(url, fmt, q, proxy, deadline_ts):
    """Uma tentativa de download p/ arquivo temporario.

    Retorna (path, size, err_text). Mata o yt-dlp se nao houver primeiro
    byte em FIRST_BYTE_TIMEOUT_S, se o fluxo travar por STALL_TIMEOUT_S ou
    se o deadline total estourar — proxy publico lento nao pode pendurar a
    requisicao (incidente 14/dez: >6 min sem responder).
    """
    import tempfile
    tmp_root = os.path.join(DATA_DIR, 'tmpdl')
    os.makedirs(tmp_root, exist_ok=True)
    workdir = tempfile.mkdtemp(dir=tmp_root)
    err_path = os.path.join(workdir, 'stderr.log')
    expected_ext = 'mp3' if fmt == 'mp3' else 'mp4'
    expected_path = os.path.join(workdir, f'out.{expected_ext}')
    path = expected_path
    size = 0

    def dir_bytes():
        total = 0
        try:
            for name in os.listdir(workdir):
                if name == 'stderr.log':
                    continue
                try:
                    total += os.path.getsize(os.path.join(workdir, name))
                except OSError:
                    pass
        except OSError:
            pass
        return total

    def cleanup_workdir():
        try:
            for name in os.listdir(workdir):
                try:
                    os.unlink(os.path.join(workdir, name))
                except OSError:
                    pass
            os.rmdir(workdir)
        except OSError:
            pass

    try:
        cmd = _build_cmd(url, fmt, proxy, q, outtmpl=os.path.join(workdir, 'out.%(ext)s'))
        with open(err_path, 'wb') as errf:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=errf, bufsize=0)
            started = time.monotonic()
            last_growth = started
            last_size = 0
            while True:
                rc = proc.poll()
                size = dir_bytes()
                now = time.monotonic()
                if size > last_size:
                    last_size = size
                    last_growth = now
                if rc is not None:
                    break
                if now >= deadline_ts:
                    proc.kill()
                    proc.wait()
                    cleanup_workdir()
                    return path, 0, f"deadline total de {DOWNLOAD_DEADLINE_S:.0f}s excedido"
                if size == 0 and now - started > FIRST_BYTE_TIMEOUT_S:
                    proc.kill()
                    proc.wait()
                    cleanup_workdir()
                    return path, 0, f"sem primeiro byte em {FIRST_BYTE_TIMEOUT_S:.0f}s (proxy lento/morto)"
                if size > 0 and now - last_growth > STALL_TIMEOUT_S:
                    proc.kill()
                    proc.wait()
                    cleanup_workdir()
                    return path, 0, f"fluxo travado por {STALL_TIMEOUT_S:.0f}s apos {size} bytes"
                time.sleep(0.5)
        err_text = ""
        try:
            with open(err_path, 'rb') as ef:
                err_text = ef.read().decode('utf-8', errors='ignore')
        except Exception:
            pass
        # Sucesso exige o arquivo FINAL no formato pedido (out.mp3/out.mp4):
        # um .part ou o contêiner original (m4a) nunca é entregue rotulado.
        size = 0
        if os.path.exists(expected_path):
            size = os.path.getsize(expected_path)
        if size > 0:
            # Remove sobras (origem pré-conversão, .part) mantendo o final.
            for name in os.listdir(workdir):
                if name != f'out.{expected_ext}':
                    try:
                        os.unlink(os.path.join(workdir, name))
                    except OSError:
                        pass
            return expected_path, size, err_text
        if not err_text.strip():
            err_text = f"yt-dlp saiu com codigo {proc.returncode} sem produzir out.{expected_ext}"
        cleanup_workdir()
        return path, 0, err_text
    except Exception:
        cleanup_workdir()
        raise


def prepare_download(url, fmt, q=0, meta=None):
    """Executa o plano de tentativas e devolve (path, size) de um arquivo
    REAL (>0 bytes), ou levanta DownloadError com status/motivo explicitos.

    Ordem: residencial com retry proprio -> ate MAX_PUBLIC_ATTEMPTS publicos
    -> direto. Deadline total DOWNLOAD_DEADLINE_S. Erro de conteudo = 404
    fail-fast; bot-check/formato no residencial = retry sem quarentena.
    """
    title = (meta or {}).get('title') if meta else None
    thumb = (meta or {}).get('thumbnail') if meta else None
    start = time.monotonic()
    deadline_ts = start + DOWNLOAD_DEADLINE_S
    plan = proxy_pool.attempt_plan(frp_retries=FRP_RETRIES,
                                   max_public=MAX_PUBLIC_ATTEMPTS)
    errors = []
    frp_attempts = 0
    for attempt_proxy in plan:
        if time.monotonic() >= deadline_ts:
            errors.append("deadline total excedido antes de nova tentativa")
            break
        is_frp = bool(proxy_pool.frp_proxy) and attempt_proxy == proxy_pool.frp_proxy
        if is_frp:
            frp_attempts += 1
            if frp_attempts > 1:
                time.sleep(min(2 * frp_attempts, 6))  # backoff curto entre retries do residencial
        try:
            path, size, err_text = _run_attempt(url, fmt, q, attempt_proxy, deadline_ts)
        except Exception:
            with open(os.path.join(DATA_DIR, 'error.log'), 'a') as lf:
                lf.write(f"{time.time()} - attempt error (proxy={attempt_proxy}): {traceback.format_exc()}\n")
            if attempt_proxy:
                proxy_pool.mark_failure(attempt_proxy, error="connection error")
            errors.append(f"{attempt_proxy}: excecao interna")
            continue
        if size > 0:
            if attempt_proxy:
                proxy_pool.mark_success(attempt_proxy)
            dur = round(time.monotonic() - start, 1)
            data_manager.add_download({
                'url': url, 'format': fmt, 'size': size, 'duration_s': dur,
                'timestamp': time.time(), 'status': 'completed', 'proxy': bool(attempt_proxy),
                'platform': _detect_platform(url), 'title': title, 'thumbnail': thumb,
                'quality': q,
            })
            logging.info(f"[download] ok via {attempt_proxy or 'direto'}: {size} bytes em {dur}s")
            return path, size
        # zero bytes: classifica e decide (nunca devolve 200 vazio)
        try:
            os.unlink(path)
        except OSError:
            pass
        kind = classify_error(err_text)
        label = 'residencial' if is_frp else (attempt_proxy or 'direto')
        errors.append(f"{label}: {err_text.strip()[:160]}")
        logging.warning(f"[download] tentativa {label} falhou ({kind}): {err_text.strip()[:200]}")
        if kind == 'content':
            data_manager.add_download({
                'url': url, 'format': fmt, 'status': 'failed',
                'error': f'conteudo indisponivel: {err_text.strip()[:300]}',
                'timestamp': time.time(), 'duration_s': round(time.monotonic() - start, 1),
                'platform': _detect_platform(url), 'title': title, 'thumbnail': thumb, 'quality': q,
            })
            raise DownloadError(404, f"Video indisponivel: {err_text.strip()[:300]}")
        if attempt_proxy:
            proxy_pool.mark_failure(attempt_proxy, error=err_text)
    dur = round(time.monotonic() - start, 1)
    detail = f"Download falhou apos {dur:.0f}s: " + " | ".join(errors[-4:])
    data_manager.add_download({
        'url': url, 'format': fmt, 'status': 'failed', 'error': detail[:500],
        'timestamp': time.time(), 'duration_s': dur, 'platform': _detect_platform(url),
        'title': title, 'thumbnail': thumb, 'quality': q,
    })
    raise DownloadError(502, detail)


def _cleanup_download(path):
    """Remove o arquivo entregue e o diretório temporário da tentativa."""
    try:
        os.unlink(path)
    except OSError:
        pass
    try:
        os.rmdir(os.path.dirname(path))
    except OSError:
        pass


def stream_download(url, fmt, q=0, meta=None):
    """Compat: gera os bytes do arquivo preparado (levanta DownloadError)."""
    path, _size = prepare_download(url, fmt, q, meta)
    try:
        with open(path, 'rb') as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                yield chunk
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _extract_info_sync(url, proxy, ydl_kwargs, process=True):
    """Extracao sincrona do yt-dlp — SEMPRE via run_in_executor: extract_info
    bloqueia por segundos/minutos e nunca pode rodar no event loop (trava o
    /test-health e derruba o healthcheck do container — incidente 17/nov).

    process=False pula a selecao de formato: em sessao SABR-only a selecao
    falha ("Requested format is not available") mesmo com metadados ok.
    """
    opts = {'proxy': proxy, 'quiet': True, 'no_warnings': True, 'noplaylist': True}
    opts.update(ydl_kwargs)
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False, process=process)

# ============================================================
# Routes
# ============================================================
@app.get('/test-health')
async def health():
    return {"status": "healthy", "ffmpeg": _FFMPEG_OK}

@app.get('/')
async def root(request: Request):
    if not is_authenticated(request):
        return RedirectResponse(url='/login')
    return _serve_page('dashboard.html')

@app.get('/dashboard')
async def dashboard_page(request: Request):
    if not is_authenticated(request):
        return RedirectResponse(url='/login')
    return _serve_page('dashboard.html')

@app.get('/login')
async def login_page():
    return _serve_page('login.html')

@app.post('/login')
async def login(password: str = Form(...)):
    if password == APP_PASSWORD:
        response = JSONResponse(content={"status": "success", "message": "Authenticated"})
        response.set_cookie(key="auth_session", value="authenticated", httponly=True, samesite="lax")
        return response
    raise HTTPException(status_code=401, detail="Senha incorreta")

@app.get('/logout')
async def logout():
    response = RedirectResponse(url='/login')
    response.delete_cookie('auth_session')
    return response

@app.get('/api/me')
async def me(request: Request):
    if is_authenticated(request):
        return {"status": "ok", "authenticated": True}
    raise HTTPException(status_code=401, detail="Not authenticated")

@app.get('/api/download')
async def api_download(request: Request, url: str, fmt: str = 'mp4', q: int = 0, api_key: str = None):
    if not api_token_enabled():
        raise HTTPException(status_code=403, detail="API token desativada nas configuracoes")
    if not api_key:
        api_key = request.headers.get('x-api-key')
    if api_key != API_KEY:
        raise HTTPException(status_code=403, detail="API Key invalida")
    ext = 'mp3' if fmt == 'mp3' else 'mp4'
    loop = asyncio.get_running_loop()
    try:
        path, size = await loop.run_in_executor(executor, prepare_download, url, fmt, q)
    except DownloadError as e:
        # Erro explicito p/ o cliente retryar com motivo — nunca 200 vazio.
        raise HTTPException(status_code=e.status, detail=e.detail)
    from fastapi.responses import FileResponse
    from starlette.background import BackgroundTask
    return FileResponse(path, media_type=("audio/mpeg" if fmt == 'mp3' else "video/mp4"),
        filename=f"media.{ext}",
        headers={"Cache-Control": "no-store", "Content-Length": str(size)},
        background=BackgroundTask(_cleanup_download, path))


def _fetch_meta(url):
    """Busca titulo/thumbnail rapidamente (sem proxy) para o historico."""
    try:
        with yt_dlp.YoutubeDL({'proxy': None, 'quiet': True, 'no_warnings': True,
                               'noplaylist': True, 'format': 'best',
                               'socket_timeout': 10}) as ydl:
            info = ydl.extract_info(url, download=False)
            if info.get('entries'): info = info['entries'][0]
            return {'title': info.get('title'), 'thumbnail': info.get('thumbnail'),
                    'view_count': info.get('view_count'), 'duration': info.get('duration')}
    except Exception:
        return None

@app.get('/stream')
async def stream(request: Request, url: str, fmt: str = 'mp4', q: int = 0):
    if not is_authenticated(request):
        raise HTTPException(status_code=401, detail="Not authenticated")
    ext = 'mp3' if fmt == 'mp3' else 'mp4'
    loop = asyncio.get_running_loop()
    meta = await loop.run_in_executor(executor, _fetch_meta, url)
    _title = (meta or {}).get('title') or ''
    _slug = re.sub(r'[^A-Za-z0-9 _.-]+', '', _title).strip().replace(' ', '_')[:80]
    fn = f"{_slug}.{ext}" if _slug else f"media_{int(time.time())}.{ext}"
    try:
        path, size = await loop.run_in_executor(executor, prepare_download, url, fmt, q, meta)
    except DownloadError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
    from fastapi.responses import FileResponse
    from starlette.background import BackgroundTask
    return FileResponse(path, media_type=("audio/mpeg" if fmt == 'mp3' else "video/mp4"),
        filename=fn,
        headers={"Cache-Control": "no-store", "Content-Length": str(size)},
        background=BackgroundTask(_cleanup_download, path))
@app.get('/api/history')
async def get_history(request: Request):
    if not is_authenticated(request): raise HTTPException(status_code=401)
    return JSONResponse(content=data_manager.get_history())

@app.get('/api/stats')
async def get_stats(request: Request):
    if not is_authenticated(request): raise HTTPException(status_code=401)
    return JSONResponse(content=data_manager.get_stats())

@app.get('/api/proxies')
async def get_proxies(request: Request):
    if not is_authenticated(request): raise HTTPException(status_code=401)
    return JSONResponse(content={
        "frp_fallback_configured": bool(proxy_pool.frp_proxy),
        "active": proxy_pool.active_snapshot(),
        "active_count": len(proxy_pool.active_snapshot()),
        "quarantined": proxy_pool.quarantined_snapshot(),
        "total": len(proxy_pool.all_proxies),
        "stats": proxy_pool.stats,
        "detailed": (
            [{"proxy": p, "status": "operational", "latency": proxy_pool.latency_ms.get(p, 0)}
             for p in proxy_pool.active_snapshot()]
            + [{"proxy": p, "status": "blocked", "latency": 0}
               for p in proxy_pool.quarantined_snapshot()]
        )[:300],
    })

@app.get('/api/info')
async def get_info(url: str):
    # Plano com retry proprio do residencial + deadline total: extract_info
    # sem timeout ja pendurou /api/info por 120s+ (14/dez).
    plan = proxy_pool.attempt_plan(frp_retries=2, max_public=MAX_PUBLIC_ATTEMPTS)
    last_err = None
    loop = asyncio.get_running_loop()
    deadline = time.monotonic() + INFO_DEADLINE_S
    for attempt_idx, px in enumerate(plan):
        remaining = deadline - time.monotonic()
        if remaining <= 2:
            break
        # Sem 'format': info so precisa de metadados + lista de formatos.
        # Com format='best', o client android devolve "Requested format is
        # not available" (so formatos SABR) e a extracao inteira falha —
        # foi o erro das tentativas do residencial em 14/dez. A ordem dos
        # player_clients rotaciona a cada retry p/ variar a resposta.
        clients = (['android', 'mweb', 'web'] if attempt_idx % 2 == 0
                   else ['mweb', 'web', 'android'])
        info_opts = {'socket_timeout': 10, 'retries': 1,
                     'extractor_args': {'youtube': {'player_client': clients}}}
        try:
            try:
                info = await asyncio.wait_for(
                    loop.run_in_executor(
                        executor, _extract_info_sync, url, px, info_opts, True),
                    timeout=min(INFO_ATTEMPT_TIMEOUT_S, remaining))
            except Exception as e1:
                if is_content_error(e1):
                    raise
                # Sessao SABR/formato: metadados sem selecao de formato.
                remaining2 = deadline - time.monotonic()
                if remaining2 <= 2:
                    raise
                info = await asyncio.wait_for(
                    loop.run_in_executor(
                        executor, _extract_info_sync, url, px, info_opts, False),
                    timeout=min(INFO_ATTEMPT_TIMEOUT_S, remaining2))
            if info.get('entries') and str(url).startswith('ytsearch'):
                # Busca: devolve TODOS os candidatos p/ o cliente confirmar
                # ("É essa música?") em vez de colapsar no primeiro.
                entries = []
                for e in info['entries'][:10]:
                    if not isinstance(e, dict):
                        continue
                    entries.append({k: e.get(k) for k in ('id', 'title', 'duration',
                        'thumbnail', 'uploader', 'channel', 'view_count',
                        'webpage_url', 'url') if k in e})
                if px:
                    proxy_pool.mark_success(px)
                return {'platform': 'youtube', 'entries': entries}
            if info.get('entries'): info = info['entries'][0]
            safe = {k: info.get(k) for k in ('id', 'title', 'duration', 'thumbnail',
                     'uploader', 'view_count', 'webpage_url') if k in info}
            safe['platform'] = _detect_platform(url)
            # Lista de qualidades para o usuario escolher
            fmts = []
            seen = set()
            for f in info.get('formats', []):
                if f.get('vcodec') != 'none' and f.get('acodec') != 'none':
                    h = f.get('height')
                    if h and h not in seen:
                        seen.add(h)
                        fmts.append({'height': h, 'note': f.get('format_note', f'{h}p'),
                                     'ext': f.get('ext', 'mp4')})
                elif f.get('vcodec') != 'none' and f.get('acodec') == 'none':
                    h = f.get('height')
                    if h and h not in seen:
                        seen.add(h)
                        fmts.append({'height': h, 'note': f.get('format_note', f'{h}p'),
                                     'ext': f.get('ext', 'mp4'), 'video_only': True})
            fmts.sort(key=lambda x: x['height'], reverse=True)
            safe['formats'] = fmts[:12]
            safe['has_audio'] = any(f.get('acodec') != 'none' for f in info.get('formats', []))
            if px:
                proxy_pool.mark_success(px)
            return safe
        except HTTPException:
            raise
        except Exception as e:
            last_err = e
            err_text = "connection timeout" if isinstance(e, asyncio.TimeoutError) else str(e)
            if is_content_error(e):
                # O video em si esta indisponivel: fail-fast, sem quarantena e
                # sem tentar outros proxies (nenhum proxy revive um video morto).
                raise HTTPException(status_code=404,
                                    detail=f"Video indisponivel: {str(e)[:200]}")
            if px:
                proxy_pool.mark_failure(px, error=err_text)
    raise HTTPException(status_code=502, detail=f"Falha ao obter informacoes: {str(last_err)[:200]}")


@app.get('/api/transcript')
async def get_transcript(url: str):
    plan = proxy_pool.attempt_plan(frp_retries=2, max_public=MAX_PUBLIC_ATTEMPTS)
    loop = asyncio.get_running_loop()
    deadline = time.monotonic() + INFO_DEADLINE_S
    for px in plan:
        remaining = deadline - time.monotonic()
        if remaining <= 2:
            break
        try:
            info = await asyncio.wait_for(
                loop.run_in_executor(
                    executor, _extract_info_sync, url, px,
                    {'writesubtitles': True, 'writeautomaticsub': True, 'skip_download': True,
                     'subtitlesformat': 'json3', 'outtmpl': '/tmp/tr_%(id)s',
                     'socket_timeout': 10, 'retries': 1,
                     'extractor_args': {'youtube': {'player_client': ['android', 'mweb']}}}),
                timeout=min(INFO_ATTEMPT_TIMEOUT_S, remaining))
            subs = info.get('subtitles', {}) or info.get('automatic_captions', {}) or {}
            if not subs:
                return {'available': False, 'message': 'Sem transcricao disponivel'}
            lang = 'pt' if 'pt' in subs else (list(subs.keys())[0] if subs else None)
            if not lang:
                return {'available': False, 'message': 'Sem transcricao disponivel'}
            if px:
                proxy_pool.mark_success(px)
            return {'available': True, 'lang': lang, 'languages': list(subs.keys())}
        except Exception as e:
            if is_content_error(e):
                return {'available': False,
                        'message': f'Video indisponivel: {str(e)[:200]}'}
            if px:
                err_text = "connection timeout" if isinstance(e, asyncio.TimeoutError) else str(e)
                proxy_pool.mark_failure(px, error=err_text)
    return {'available': False, 'message': 'Falha ao verificar transcricao'}

@app.get('/api/config/api')
async def get_api_config(request: Request):
    if not is_authenticated(request): raise HTTPException(status_code=401)
    return {"enabled": api_token_enabled(), "api_key": API_KEY}

@app.post('/api/config/api')
async def post_api_config(request: Request, enabled: bool = Form(...)):
    if not is_authenticated(request): raise HTTPException(status_code=401)
    set_api_token(enabled)
    return {"enabled": enabled}

app.mount("/static", StaticFiles(directory="static"), name="static")

# Page routes (shared layout)
@app.get('/transfers')
async def transfers_page(request: Request):
    if not is_authenticated(request): return RedirectResponse(url='/login')
    return _serve_page('transfers.html')

@app.get('/storage')
async def storage_page(request: Request):
    if not is_authenticated(request): return RedirectResponse(url='/login')
    return _serve_page('storage.html')

@app.get('/system')
async def system_page(request: Request):
    if not is_authenticated(request): return RedirectResponse(url='/login')
    return _serve_page('system.html')

@app.get('/proxies')
async def proxies_page(request: Request):
    if not is_authenticated(request): return RedirectResponse(url='/login')
    return _serve_page('proxies.html')

@app.get('/api')
async def api_page(request: Request):
    if not is_authenticated(request): return RedirectResponse(url='/login')
    return _serve_page('api.html')

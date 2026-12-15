#!/usr/bin/env python3
"""
SmartProxyPool — gerenciador de pool de proxies do yt-dlp-server.

Portado de devkeviny/our-free-model-docker (proxy/proxy_server.py, SmartProxyPool),
que por sua vez evoluiu do antigo ProxyManager/SmartProxyTester deste servidor.
Substitui o par ProxyManager + SmartProxyTester por um unico componente:

- Fontes: as 5 listas agregadoras historicas deste servidor + PROXY_SOURCE_URLS
  extras (txt/json) + PROXY_POOL_URLS fixos.
- Listas buscadas DIRETO do link a cada uso (TTL curto, padrao 60s): nada de
  copia embutida nem cache longo. Cada fetch tem timeout curto (padrao 5s)
  e as listas sao buscadas em paralelo, para uma lista morta nao travar o
  uso. Se TODAS as fontes falharem num refresh, o pool anterior e mantido
  (nunca esvaziar o pool por falha transitoria de rede).
- Residencial primeiro: FRP_PROXY_URL (Tailscale SOCKS) e sempre o
  candidato #1, inclusive quando PROXY_URL (proxy unico fixo) esta setado.
- Health check neutro periodico (alvo configuravel, padrao generate_204 do Google),
  em thread de fundo, com teto de verificacoes por ciclo.
- Quarentena com cooldown: proxy que falha sai por PROXY_COOLDOWN_SECONDS e volta
  sozinho (sem bloqueio semi-permanente).
- Rotacao round-robin entre os ativos (get_candidates), com failover a cargo do
  chamador (stream_download/info/transcript marcam falha via mark_failure).
- PROXY_URL (ou PROXY_SINGLE_URL) definido => atalho: usa so esse proxy.
- Fallback direto (None) por ultimo, salvo PROXY_ALLOW_DIRECT_FALLBACK=false.
- Estado persistido em proxies_active.json (formato OFM) em DATA_DIR.

Adaptacoes em relacao ao original assincrono do OFM: execucao sincrona com
ThreadPoolExecutor (o app e FastAPI + geradores sincronos) e protecao por lock.
Somente biblioteca padrao.
"""

import json
import logging
import os
import random
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger("proxy-pool")

# Fontes agregadoras historicas deste servidor (as mesmas do antigo ProxyManager)
BUILTIN_SOURCES = [
    ("proxifly_br", "https://raw.githubusercontent.com/proxifly/free-proxy-list/refs/heads/main/proxies/countries/BR/data.json", "json"),
    ("zaeem_socks5", "https://raw.githubusercontent.com/Zaeem20/FREE_PROXIES_LIST/refs/heads/master/socks5.txt", "socks5"),
    ("zaeem_https", "https://raw.githubusercontent.com/Zaeem20/FREE_PROXIES_LIST/refs/heads/master/https.txt", "http"),
    ("hproxy_br", "https://raw.githubusercontent.com/hproxy-com/free-proxy-list/refs/heads/main/by-country/BR.txt", "http"),
    ("databay_br", "https://raw.githubusercontent.com/databay-labs/free-proxy-list/refs/heads/master/by-country/br/http.txt", "http"),
    ("proxifly_global", "https://raw.githubusercontent.com/proxifly/free-proxy-list/refs/heads/main/proxies/all/data.json", "json"),
]

CHECK_INTERVAL = int(os.getenv("PROXY_CHECK_INTERVAL", "300"))
CHECK_TIMEOUT = int(os.getenv("PROXY_CHECK_TIMEOUT", "8"))
COOLDOWN_SECONDS = int(os.getenv("PROXY_COOLDOWN_SECONDS", "300"))
# Timeout curto por lista: lista morta nao pode travar o uso (antes: 15s
# sequencial por lista, ate 90s travando o boot/refresh).
LIST_FETCH_TIMEOUT = int(os.getenv("PROXY_LIST_FETCH_TIMEOUT", "5"))
# TTL curto das listas: get_candidates() re-busca as listas DIRETO do link
# quando o ultimo refresh e mais velho que isso (padrao 60s). As listas sao
# de terceiros e mudam em minutos: nada de copia embutida ou cache longo.
LIST_TTL_SECONDS = int(os.getenv("PROXY_LIST_TTL_SECONDS", "60"))
HEALTH_TARGET = os.getenv("PROXY_HEALTH_TARGET", "http://www.gstatic.com/generate_204")
HEALTH_MAX_CHECKS = int(os.getenv("PROXY_HEALTH_MAX_CHECKS", "150"))
ALLOW_DIRECT_FALLBACK = os.getenv("PROXY_ALLOW_DIRECT_FALLBACK", "true").lower() in ("true", "1", "yes")

# Erros de CONTEUDO do yt-dlp (substrings, minusculas): o VIDEO em si esta
# indisponivel — live encerrada sem VOD pronto, video privado/removido, conta
# encerrada, conteudo so para membros. Nao e culpa do proxy: nao quarantena e
# nao adianta tentar outro proxy (fail-fast). Todo o resto (reset, timeout,
# refused, tunnel, bot-check) e falha de proxy/rede: quarantena + proximo.
# Incidente 17/nov: "This live event has ended" quarantinou o residencial
# (tailscale) e cada proxy publico tentado em seguida, esvaziando o pool por
# um video que nenhum proxy podia baixar.
CONTENT_ERROR_PATTERNS = (
    "this live event has ended",
    "this live event will begin",  # live futura: ainda nao ha VOD
    "video unavailable",
    "video is unavailable",  # yt-dlp p/ ID inexistente: "This video is unavailable"
    "only available to",  # ex.: "only available to Music Premium members"
    "this video is no longer available",
    "this video is not available",
    "this video has been removed",
    "private video",
    "this video is private",
    "account associated with this video has been terminated",
    "join this channel to get access",  # so para membros
)


def is_content_error(message) -> bool:
    """True se a mensagem indica que o VIDEO esta indisponivel (nao o proxy)."""
    text = (str(message) if message is not None else "").lower()
    return any(p in text for p in CONTENT_ERROR_PATTERNS)


# Erros TRANSITORIOS do YouTube/yt-dlp: bot-check, formato indisponivel num
# player_client, 403/429 momentaneo, falha de extracao. O proxy residencial
# NAO pode ser quarentenado por isso — o IP esta bom, a resposta do YouTube e
# que variou; a conduta certa e RETRY no mesmo residencial (outro
# player_client/formato costuma passar). Incidente 14/dez: o pool quarentenou
# socks5h://tailscale:1080 (request_failed, 300s) e queimou o deadline do
# cliente em dezenas de proxies publicos lentos, embora o residencial
# respondesse extract_info em ~10s no teste direto.
TRANSIENT_ERROR_PATTERNS = (
    "sign in to confirm",
    "not a bot",
    "confirm you",
    "requested format is not available",
    "no video formats found",
    "failed to extract any player response",
    "unable to extract",
    "http error 403",
    "http error 429",
    "too many requests",
    "try again later",
    "player response",
    "incomplete data received",
    "drm protected",  # client tv devolve DRM p/ video normal: variar client
)

# Falhas REAIS de conexao do proxy: so estas contam para quarentenar o
# residencial, e mesmo assim apenas apos repeticao (FRP_FAILURE_THRESHOLD).
CONNECTION_ERROR_PATTERNS = (
    "unable to connect to proxy",
    "tunnel connection failed",
    "connection refused",
    "connection reset",
    "connection aborted",
    "failed to establish a new connection",
    "timed out",
    "timeout",
    "proxy error",
    "socks",
    "name or service not known",
    "temporary failure in name resolution",
    "network is unreachable",
    "no route to host",
)

# Quantas falhas de conexao CONSECUTIVAS quarentenam o residencial.
FRP_FAILURE_THRESHOLD = int(os.getenv("FRP_FAILURE_THRESHOLD", "3"))


def classify_error(message) -> str:
    """Classifica um erro do yt-dlp: 'content' | 'transient' | 'connection' | 'other'.

    - content: o video esta indisponivel (fail-fast, nenhum proxy revive).
    - transient: bot-check/formato/403/429 momentaneo (retry no mesmo proxy,
      nunca quarantena o residencial).
    - connection: o proxy nao conectou (conta para quarentena; o residencial
      so cai apos FRP_FAILURE_THRESHOLD falhas consecutivas).
    - other: desconhecido (quarentena p/ publicos; residencial nao cai).
    """
    text = (str(message) if message is not None else "").lower()
    if any(p in text for p in CONTENT_ERROR_PATTERNS):
        return "content"
    if any(p in text for p in TRANSIENT_ERROR_PATTERNS):
        return "transient"
    if any(p in text for p in CONNECTION_ERROR_PATTERNS):
        return "connection"
    return "other"


class SmartProxyPool:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.active_file = os.path.join(data_dir, "proxies_active.json")
        self.single_proxy = (os.getenv("PROXY_URL") or os.getenv("PROXY_SINGLE_URL") or "").strip() or None
        # Fallback dedicado (ex.: tunel FRP p/ o celular): tentado depois dos
        # candidatos do pool e antes da conexao direta. URL completa na env,
        # ex.: socks5h://user:pass@host:11001
        self.frp_proxy = (os.getenv("FRP_PROXY_URL") or "").strip() or None

        self.all_proxies = []
        self.active_proxies = []
        self.quarantine_until = {}  # proxy -> timestamp (OFM)
        self.stats = {
            "requests_total": 0,
            "requests_proxied": 0,
            "requests_fallback": 0,
            "requests_frp": 0,
            "failovers": 0,
            "quarantines": 0,
            "health_cycles": 0,
        }
        self.current_index = 0
        self.frp_consecutive_failures = 0  # falhas de CONEXAO seguidas do residencial
        self.latency_ms = {}
        self._lock = threading.RLock()
        self._running = False
        self._thread = None
        self._last_refresh_ts = 0.0  # monotonic: ultimo refresh das listas
        self._load_state()
        self.refresh_sources()

    # ------------------------------------------------------------- fontes
    def _fetch_builtin_source(self, name, url, ptype):
        """Busca UMA lista agregadora com timeout curto; retorna set (vazio
        em falha — uma lista morta nao derruba as demais)."""
        found = set()
        try:
            resp = urllib.request.urlopen(
                urllib.request.Request(url, headers={"User-Agent": "yt-dlp-server-proxy-pool/1.0"}),
                timeout=LIST_FETCH_TIMEOUT)
            raw = resp.read().decode("utf-8", errors="ignore")
            if ptype == "json":
                for item in json.loads(raw):
                    if isinstance(item, dict) and item.get("proxy"):
                        found.add(item["proxy"])
            else:
                scheme = "socks5" if ptype == "socks5" else "http"
                for line in raw.splitlines():
                    line = line.strip()
                    if line and re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}:\d+$", line):
                        found.add(f"{scheme}://{line}")
            logger.info(f"[ProxyPool] fonte {name}: ok ({len(found)} proxies)")
        except Exception as e:
            logger.warning(f"[ProxyPool] fonte {name} falhou: {e}")
        return found

    def refresh_sources(self):
        """(Re)carrega as listas agregadoras + fontes extras do ambiente,
        buscando cada lista DIRETO do link, em paralelo, com timeout curto.

        Guarda anti-esvaziamento: se TODAS as fontes falharem (rede fora,
        GitHub fora), o pool anterior e mantido — nunca zerar os proxies
        por uma falha transitoria.
        """
        proxies = set()

        raw_fixed = os.getenv("PROXY_POOL_URLS", "")
        for p in re.split(r"[,\s]+", raw_fixed):
            p = p.strip()
            if p:
                proxies.add(p)

        # Paralelo: uma lista lenta/morta nao serializa o refresh.
        with ThreadPoolExecutor(max_workers=len(BUILTIN_SOURCES)) as ex:
            futs = [ex.submit(self._fetch_builtin_source, n, u, t)
                    for n, u, t in BUILTIN_SOURCES]
            for f in futs:
                proxies.update(f.result())

        extra = os.getenv("PROXY_SOURCE_URLS", "")
        for url in [u.strip() for u in extra.split(",") if u.strip()]:
            proxies.update(self._fetch_remote_source(url))

        with self._lock:
            if not proxies and self.all_proxies:
                logger.warning("[ProxyPool] refresh sem nenhuma fonte ok: mantendo pool anterior "
                               f"({len(self.all_proxies)} proxies).")
            else:
                self.all_proxies = sorted(proxies)
                # Ativo = somente quem ja passou no health check (semantica do antigo
                # SmartProxyTester). Nao-testados ficam no pool bruto ate serem validados.
                self.active_proxies = [p for p in self.active_proxies if p in proxies]
            self._last_refresh_ts = time.monotonic()
        logger.info(f"[ProxyPool] {len(self.all_proxies)} proxies carregados ({len(self.active_proxies)} ativos).")
        self.save_state()

    def _refresh_if_stale(self):
        """Re-busca as listas ao vivo quando o ultimo refresh passou do TTL
        curto. Chamado a cada uso (get_candidates): a lista vista por um
        download nunca e mais velha que LIST_TTL_SECONDS."""
        if time.monotonic() - self._last_refresh_ts >= LIST_TTL_SECONDS:
            with self._lock:
                if time.monotonic() - self._last_refresh_ts >= LIST_TTL_SECONDS:
                    self.refresh_sources()

    def _fetch_remote_source(self, url: str):
        """Busca uma lista remota (txt ou json) — mesmo parser do OFM."""
        discovered = set()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "egress-proxy-fetcher/1.0"})
            with urllib.request.urlopen(req, timeout=LIST_FETCH_TIMEOUT) as resp:
                raw = resp.read().decode("utf-8", errors="ignore").strip()
                if raw.startswith("[") or raw.startswith("{"):
                    data = json.loads(raw)
                    items = data if isinstance(data, list) else data.get("proxies", [])
                    for item in items:
                        if isinstance(item, dict) and item.get("proxy"):
                            p = item["proxy"].strip()
                            if not p.startswith("http://") and not p.startswith("socks5://"):
                                p = f"http://{p}"
                            discovered.add(p)
                        elif isinstance(item, str) and item.strip():
                            p = item.strip()
                            if not p.startswith("http://") and not p.startswith("socks5://"):
                                p = f"http://{p}"
                            discovered.add(p)
                else:
                    for line in raw.splitlines():
                        line = line.strip()
                        if not line or line.startswith("#"):
                            continue
                        m = re.search(r"((?:https?|socks5)://)?([0-9]{1,3}(?:\.[0-9]{1,3}){3}:[0-9]{2,5})", line)
                        if m:
                            scheme = m.group(1) or "http://"
                            discovered.add(f"{scheme}{m.group(2)}")
        except Exception as e:
            logger.warning(f"[ProxyPool] fonte extra {url} falhou: {e}")
        return discovered

    # ------------------------------------------------------------- estado
    def _load_state(self):
        """Restaura ativos/quarentena do proxies_active.json (formato OFM ou legado)."""
        try:
            if os.path.exists(self.active_file):
                with open(self.active_file) as f:
                    data = json.load(f)
                if isinstance(data, list):
                    self.active_proxies = list(data)
                elif isinstance(data, dict):
                    self.active_proxies = list(data.get("active_proxies") or data.get("working_proxies") or [])
                    q = data.get("quarantine_until") or {}
                    if isinstance(q, dict):
                        self.quarantine_until = {k: float(v) for k, v in q.items()}
        except Exception:
            pass

    def save_state(self):
        try:
            with self._lock:
                payload = {
                    "updated_at": time.time(),
                    "total": len(self.all_proxies),
                    "active_count": len(self.active_proxies),
                    "active_proxies": list(self.active_proxies),
                    "quarantined_count": len(self.quarantine_until),
                    "quarantine_until": dict(self.quarantine_until),
                }
            with open(self.active_file, "w") as f:
                json.dump(payload, f, indent=2)
        except Exception as e:
            logger.warning(f"[ProxyPool] falha ao salvar estado: {e}")

    def active_snapshot(self):
        with self._lock:
            return list(self.active_proxies)

    def quarantined_snapshot(self):
        with self._lock:
            return sorted(self.quarantine_until.keys())

    # ------------------------------------------------------------- quarentena (OFM)
    def quarantine(self, proxy: str, reason: str = "error"):
        if not proxy:
            return
        with self._lock:
            self.quarantine_until[proxy] = time.time() + COOLDOWN_SECONDS
            self.stats["quarantines"] += 1
            if proxy in self.active_proxies:
                self.active_proxies.remove(proxy)
        logger.warning(f"[ProxyPool] Quarentena: '{proxy}' por {COOLDOWN_SECONDS}s ({reason}).")
        self.save_state()

    # Compat: o restante do app chamava evict_proxy()
    def mark_failure(self, proxy: str, reason: str = "request_failed", error=None):
        """Registra falha de um proxy. Retorna True se quarentenou.

        Regras (incidente 14/dez):
        - erro de CONTEUDO nunca quarantena (o video e que esta morto);
        - o RESIDENCIAL (FRP) so e quarentenado por falhas REAIS de conexao
          repetidas (FRP_FAILURE_THRESHOLD consecutivas) — bot-check, formato
          indisponivel e 403/429 transitorios geram retry no mesmo
          residencial, nunca quarentena;
        - proxies publicos quarentenam na primeira falha nao-conteudo.
        """
        if not proxy:
            return False
        kind = classify_error(error) if error is not None else "connection"
        if kind == "content":
            logger.info(f"[ProxyPool] erro de conteudo via '{proxy}': sem quarentena.")
            return False
        if self.frp_proxy and proxy == self.frp_proxy:
            if kind != "connection":
                logger.info(f"[ProxyPool] falha {kind} no residencial: retry sem quarentena.")
                return False
            with self._lock:
                self.frp_consecutive_failures += 1
                n = self.frp_consecutive_failures
            if n < FRP_FAILURE_THRESHOLD:
                logger.warning(f"[ProxyPool] residencial: falha de conexao {n}/"
                               f"{FRP_FAILURE_THRESHOLD} (ainda sem quarentena).")
                return False
            self.quarantine(proxy, reason=f"frp_connection_x{n}")
            return True
        self.quarantine(proxy, reason=reason)
        return True

    def mark_success(self, proxy: str):
        """Sucesso zera o contador de falhas do residencial e limpa quarentena."""
        if not proxy:
            return
        with self._lock:
            if self.frp_proxy and proxy == self.frp_proxy:
                self.frp_consecutive_failures = 0
            self.quarantine_until.pop(proxy, None)

    def _revive_expired(self):
        now = time.time()
        with self._lock:
            expired = [p for p, t in self.quarantine_until.items() if now >= t]
            for p in expired:
                del self.quarantine_until[p]
                if p in self.all_proxies and p not in self.active_proxies:
                    self.active_proxies.append(p)
                    logger.info(f"[ProxyPool] '{p}' saiu da quarentena e voltou ao pool.")

    # ------------------------------------------------------------- selecao (OFM: round-robin)
    def get_candidates(self, limit: int = 5):
        """Candidatos em ordem: FRP (residencial, PRIMARIO) -> pool publico em
        round-robin -> direto (None) por ultimo.

        As listas sao re-buscadas DIRETO do link quando o ultimo refresh
        passou do TTL curto (LIST_TTL_SECONDS, padrao 60s): cada uso ve
        listas frescas, sem copia embutida nem cache longo.

        PROXY_URL (proxy unico fixo) continua valendo, mas o residencial
        passa na frente dele quando configurado.
        """
        # Listas ao vivo a cada uso (limitado pelo TTL curto).
        self._refresh_if_stale()
        # O residencial so sai da frente se earned quarentena por falhas
        # REAIS de conexao repetidas (mark_failure); nesse caso tentar de
        # novo so queimaria o deadline do cliente.
        self._revive_expired()
        frp_available = bool(self.frp_proxy) and self.frp_proxy not in self.quarantine_until
        if self.single_proxy:
            ordered = []
            if frp_available:
                ordered.append(self.frp_proxy)
            if self.single_proxy != self.frp_proxy:
                ordered.append(self.single_proxy)
            if ALLOW_DIRECT_FALLBACK and None not in ordered:
                ordered.append(None)
            return ordered
        self._revive_expired()
        with self._lock:
            self.stats["requests_total"] += 1
            actives = [p for p in self.active_proxies if p not in self.quarantine_until]
            candidates = []
            if actives:
                start = self.current_index % len(actives)
                ordered = actives[start:] + actives[:start]
                candidates = ordered[:limit]
                self.current_index = (start + max(1, len(candidates))) % len(actives)
            if len(candidates) < limit:
                rest = [p for p in self.all_proxies
                        if p not in self.quarantine_until and p not in candidates]
                if rest:
                    random.shuffle(rest)
                    candidates.extend(rest[: limit - len(candidates)])
            if candidates:
                self.stats["requests_proxied"] += 1
            else:
                self.stats["requests_fallback"] += 1
        # FRP PRIMARIO (decisao do usuario, 22/out): o celular entrega em
        # segundos; com o FRP por ultimo, o download queimava o timeout do
        # cliente tentando proxies publicos mortos do pool.
        ordered = []
        if frp_available:
            ordered.append(self.frp_proxy)
            self.stats["requests_frp"] += 1
        ordered.extend(c for c in candidates if c != self.frp_proxy)
        if ALLOW_DIRECT_FALLBACK and None not in ordered:
            ordered.append(None)
        return ordered

    def attempt_plan(self, frp_retries: int = 3, max_public: int = 3):
        """Plano de tentativas de UMA requisicao, em ordem:

        residencial repetido `frp_retries` vezes (retry proprio antes de
        qualquer publico) -> ate `max_public` proxies publicos -> direto
        (None) por ultimo. O residencial so fica fora se estiver em
        quarentena legitima (falhas de conexao repetidas).
        """
        candidates = self.get_candidates(limit=max(max_public, 1))
        plan = []
        publics = []
        direct = False
        for c in candidates:
            if c is None:
                direct = True
            elif self.frp_proxy and c == self.frp_proxy:
                plan.extend([c] * max(1, frp_retries))
            else:
                publics.append(c)
        plan.extend(publics[:max_public])
        if direct:
            plan.append(None)
        return plan

    def get_candidate(self):
        """Um unico candidato (round-robin), como no OFM."""
        c = self.get_candidates(limit=1)
        return c[0] if c else None

    # ------------------------------------------------------------- health check (OFM)
    def test_proxy_sync(self, proxy_url: str) -> bool:
        """Testa o proxy contra o alvo neutro de saude."""
        try:
            handler = urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
            opener = urllib.request.build_opener(handler)
            req = urllib.request.Request(HEALTH_TARGET, headers={"User-Agent": "egress-proxy-tester/1.0"})
            with opener.open(req, timeout=CHECK_TIMEOUT) as resp:
                return resp.status in (200, 204)
        except Exception:
            return False

    def run_health_cycle(self):
        """Um ciclo de auditoria (modelo OFM + meta de ativos do antigo tester):
        revalida os ativos atuais, revive quarentenas vencidas e testa o pool
        bruto em lote ate atingir PROXY_TARGET_ACTIVE ativos validados ou o
        teto de verificacoes do ciclo. Falha = quarentena com cooldown."""
        self._revive_expired()
        target = int(os.getenv("PROXY_TARGET_ACTIVE", "15"))
        with self._lock:
            actives = list(self.active_proxies)
            tested = set(actives)
            others = [p for p in self.all_proxies
                      if p not in tested and p not in self.quarantine_until]
        random.shuffle(others)
        if len(actives) >= target:
            to_test = actives  # meta atingida: so revalida os ativos
        else:
            budget = max(HEALTH_MAX_CHECKS, len(actives))
            to_test = list(dict.fromkeys(actives + others))[:budget]
        if not to_test:
            return
        logger.info(f"[ProxyPool] Health cycle: testando {len(to_test)} proxies (meta: {target} ativos)...")
        def _timed(p):
            t0 = time.monotonic()
            ok = self.test_proxy_sync(p)
            return ok, int((time.monotonic() - t0) * 1000)

        results = {}
        with ThreadPoolExecutor(max_workers=15) as ex:
            fut = {ex.submit(_timed, p): p for p in to_test}
            for f, p in fut.items():
                try:
                    ok, ms = f.result()
                    results[p] = ok
                    if ok:
                        self.latency_ms[p] = ms
                    else:
                        self.latency_ms.pop(p, None)
                except Exception:
                    results[p] = False
        with self._lock:
            for p, ok in results.items():
                if ok:
                    self.quarantine_until.pop(p, None)
                    if p in self.all_proxies and p not in self.active_proxies:
                        self.active_proxies.append(p)
                else:
                    if p in self.active_proxies:
                        self.active_proxies.remove(p)
                    self.quarantine_until[p] = time.time() + COOLDOWN_SECONDS
                    self.stats["quarantines"] += 1
            # Se a meta foi atingida cedo, ativos excedentes alem da meta sao
            # mantidos (sao validados); o ciclo seguinte apenas revalida.
            self.stats["health_cycles"] += 1
            active_count = len(self.active_proxies)
        self.save_state()
        logger.info(f"[ProxyPool] Health cycle ok: {active_count} ativos validados de {len(self.all_proxies)}.")

    # ------------------------------------------------------------- fundo
    def start_background(self):
        if self._running:
            return
        self._running = True

        def loop():
            time.sleep(5)
            while self._running:
                try:
                    self.refresh_sources()
                    self.run_health_cycle()
                except Exception as e:
                    logger.warning(f"[ProxyPool] erro no ciclo de fundo: {e}")
                time.sleep(CHECK_INTERVAL)

        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()
        logger.info(f"[ProxyPool] Thread de fundo iniciada (intervalo {CHECK_INTERVAL}s).")

    def stop_background(self):
        self._running = False

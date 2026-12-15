#!/usr/bin/env python3
"""Testes da Parte 1 — fork yt-dlp-server.

Prova (sem rede; urlopen mockado):
  1. pin do yt-dlp em requirements.txt == 2026.12.12 (ultima estavel).
  2. residencial (FRP_PROXY_URL) sempre primeiro, inclusive com PROXY_URL setado.
  3. listas buscadas DIRETO do link a cada uso (TTL curto): sem fetch dentro
     do TTL, com fetch apos o TTL expirar.
  4. timeout curto por lista (LIST_FETCH_TIMEOUT, padrao 5s).
  5. .txt (um proxy por linha) e .json tratados.
  6. refresh com todas as fontes mortas NAO esvazia o pool.

Rodar: python3 -m unittest test_proxy_pool -v
"""
import json
import os
import re
import tempfile
import unittest
import urllib.request
from unittest import mock

import proxy_pool
from proxy_pool import SmartProxyPool, BUILTIN_SOURCES, is_content_error, classify_error

FRP = "socks5h://tailscale:1080"

FIXTURES = {
    "proxifly/free-proxy-list": json.dumps([
        {"proxy": "http://1.2.3.4:8080"},
        {"proxy": "socks5://2.3.4.5:1080"},
    ]).encode(),
    "Zaeem20/FREE_PROXIES_LIST/refs/heads/master/socks5.txt":
        b"1.2.3.4:1080\n5.6.7.8:1080\n# comentario\n\nnao-e-proxy\n",
    "Zaeem20/FREE_PROXIES_LIST/refs/heads/master/https.txt":
        b"9.9.9.9:3128\n",
    "hproxy-com/free-proxy-list": b"10.0.0.1:80\n",
    "databay-labs/free-proxy-list": b"10.0.0.2:80\n",
    "proxifly/free-proxy-list/refs/heads/main/proxies/all/data.json":
        json.dumps([{"proxy": "http://11.22.33.44:8080"}]).encode(),
}


def fixture_for(url):
    # a chave global e mais especifica: testar antes da chave BR (substring)
    for key in ("proxifly/free-proxy-list/refs/heads/main/proxies/all/data.json",
                "proxifly/free-proxy-list",
                "Zaeem20/FREE_PROXIES_LIST/refs/heads/master/socks5.txt",
                "Zaeem20/FREE_PROXIES_LIST/refs/heads/master/https.txt",
                "hproxy-com/free-proxy-list",
                "databay-labs/free-proxy-list"):
        if key in url:
            return FIXTURES[key]
    raise AssertionError(f"sem fixture para {url}")


class FakeResponse:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeUrlopen:
    """Registra (url, timeout) de cada chamada; falha nas URLs de `dead`."""

    def __init__(self, dead=()):
        self.calls = []
        self.dead = set(dead)

    def __call__(self, request, timeout=None):
        url = request.full_url if hasattr(request, "full_url") else str(request)
        self.calls.append((url, timeout))
        if any(d in url for d in self.dead):
            raise urllib.error.URLError("lista morta (fixture)")
        return FakeResponse(fixture_for(url))


BASE_ENV = {
    "FRP_PROXY_URL": FRP,
    "PROXY_URL": "",
    "PROXY_SINGLE_URL": "",
    "PROXY_POOL_URLS": "",
    "PROXY_SOURCE_URLS": "",
}


class PoolTestCase(unittest.TestCase):
    def make_pool(self, fake, env_extra=None):
        env = dict(BASE_ENV)
        env.update(env_extra or {})
        patcher_env = mock.patch.dict(os.environ, env, clear=False)
        patcher_env.start()
        self.addCleanup(patcher_env.stop)
        patcher_url = mock.patch.object(urllib.request, "urlopen", fake)
        patcher_url.start()
        self.addCleanup(patcher_url.stop)
        tmp = tempfile.mkdtemp()
        return SmartProxyPool(tmp)

    def test_pin_yt_dlp(self):
        req = os.path.join(os.path.dirname(os.path.abspath(__file__)), "requirements.txt")
        with open(req) as f:
            lines = [l.strip() for l in f]
        self.assertIn("yt-dlp==2026.12.12", lines,
                      "pin do yt-dlp deve ser a ultima estavel (2026.10.26)")

    def test_residencial_primeiro(self):
        fake = FakeUrlopen()
        pool = self.make_pool(fake)
        pool.active_proxies = ["http://1.2.3.4:8080", "http://9.9.9.9:3128"]
        cands = pool.get_candidates(limit=5)
        self.assertEqual(cands[0], FRP)
        self.assertEqual(cands[-1], None)  # direto por ultimo
        self.assertIn("http://1.2.3.4:8080", cands)

    def test_residencial_primeiro_com_proxy_unico(self):
        fake = FakeUrlopen()
        pool = self.make_pool(fake, {"PROXY_URL": "http://9.9.9.9:9999"})
        cands = pool.get_candidates(limit=5)
        self.assertEqual(cands[0], FRP)
        self.assertEqual(cands[1], "http://9.9.9.9:9999")

    def test_listas_buscadas_ao_vivo_com_ttl_curto(self):
        fake = FakeUrlopen()
        pool = self.make_pool(fake)
        n_builtin = len(BUILTIN_SOURCES)
        self.assertEqual(len(fake.calls), n_builtin)  # refresh do __init__
        pool.get_candidates(limit=5)
        self.assertEqual(len(fake.calls), n_builtin,
                         "dentro do TTL nao pode re-buscar as listas")
        # TTL expirado -> proximo uso re-busca DIRETO do link
        import time as _time
        pool._last_refresh_ts = _time.monotonic() - proxy_pool.LIST_TTL_SECONDS - 1
        pool.get_candidates(limit=5)
        self.assertEqual(len(fake.calls), 2 * n_builtin)
        urls = [u for u, _ in fake.calls]
        for _, url, _ in BUILTIN_SOURCES:
            self.assertIn(url, urls)

    def test_timeout_curto_por_lista(self):
        fake = FakeUrlopen()
        self.make_pool(fake)
        self.assertTrue(fake.calls)
        for url, timeout in fake.calls:
            self.assertEqual(timeout, proxy_pool.LIST_FETCH_TIMEOUT,
                             f"fetch de {url} sem timeout curto")
        self.assertLessEqual(proxy_pool.LIST_FETCH_TIMEOUT, 5)

    def test_txt_e_json_tratados(self):
        fake = FakeUrlopen()
        pool = self.make_pool(fake)
        allp = set(pool.all_proxies)
        # .json (proxifly): campo "proxy" preservado
        self.assertIn("http://1.2.3.4:8080", allp)
        self.assertIn("socks5://2.3.4.5:1080", allp)
        self.assertIn("http://11.22.33.44:8080", allp)
        # .txt (zaeem/hproxy/databay): ip:port vira scheme://ip:port
        self.assertIn("socks5://1.2.3.4:1080", allp)
        self.assertIn("socks5://5.6.7.8:1080", allp)
        self.assertIn("http://9.9.9.9:3128", allp)
        self.assertIn("http://10.0.0.1:80", allp)
        self.assertIn("http://10.0.0.2:80", allp)

    def test_fetch_remote_txt_e_json(self):
        fake = FakeUrlopen()
        pool = self.make_pool(fake)
        # .txt remoto via _fetch_remote_source (linhas com e sem scheme)
        with mock.patch.object(urllib.request, "urlopen",
                               return_value=FakeResponse(b"http://7.7.7.7:8080\n8.8.8.8:3128\n# c\n")):
            got = pool._fetch_remote_source("https://exemplo.test/lista.txt")
        self.assertEqual(got, {"http://7.7.7.7:8080", "http://8.8.8.8:3128"})
        # .json remoto: {"proxies": [...]} e lista de strings
        body = json.dumps({"proxies": [{"proxy": "socks5://3.3.3.3:1080"}, "4.4.4.4:8080"]}).encode()
        with mock.patch.object(urllib.request, "urlopen",
                               return_value=FakeResponse(body)):
            got = pool._fetch_remote_source("https://exemplo.test/lista.json")
        self.assertEqual(got, {"socks5://3.3.3.3:1080", "http://4.4.4.4:8080"})

    def test_refresh_totalmente_morto_nao_esvazia_pool(self):
        fake = FakeUrlopen()
        pool = self.make_pool(fake)
        antes = set(pool.all_proxies)
        self.assertTrue(antes)
        # todas as listas morrem no proximo refresh
        dead = FakeUrlopen(dead=("githubusercontent.com",))
        with mock.patch.object(urllib.request, "urlopen", dead):
            import time as _time
            pool._last_refresh_ts = _time.monotonic() - proxy_pool.LIST_TTL_SECONDS - 1
            pool.get_candidates(limit=5)
        self.assertEqual(set(pool.all_proxies), antes,
                         "refresh falho nao pode zerar o pool")


class ContentErrorTestCase(unittest.TestCase):
    """is_content_error: erro do VIDEO (fail-fast, sem quarantena) vs erro de proxy/rede.

    Regressao de 17/nov: 'This live event has ended' quarantinou o proxy
    residencial (tailscale) e cada proxy publico tentado em seguida — o video
    e que estava indisponivel (live recem-encerrada, VOD ainda nao processado),
    nenhum proxy tinha culpa.
    """

    def test_live_ended_e_conteudo(self):
        self.assertTrue(is_content_error(
            "[youtube] 9B3bTXLHgQE: This live event has ended."))

    def test_video_indisponivel_e_conteudo(self):
        for msg in (
            "Video unavailable",
            "ERROR: [youtube] AAAAAAAAAAA: This video is unavailable",
            "ERROR: This video is no longer available",
            "This video is not available",
            "Private video",
            "This video is private",
            "This video has been removed",
            "The account associated with this video has been terminated",
            "Join this channel to get access to members-only content",
            "This video is only available to Music Premium members",
        ):
            with self.subTest(msg=msg):
                self.assertTrue(is_content_error(msg))

    def test_erro_de_proxy_nao_e_conteudo(self):
        for msg in (
            "Unable to download API page: ('Connection aborted.', "
            "ConnectionResetError(104, 'Connection reset by peer'))",
            "Unable to connect to proxy: Tunnel connection failed: 500 Internal Server Error",
            "Failed to establish a new connection: [Errno 111] Connection refused",
            "Connection to www.youtube.com timed out. (connect timeout=10.0)",
            "Sign in to confirm you're not a bot",
        ):
            with self.subTest(msg=msg[:40]):
                self.assertFalse(is_content_error(msg))

    def test_vazio_e_none_nao_sao_conteudo(self):
        self.assertFalse(is_content_error(""))
        self.assertFalse(is_content_error(None))


class FrpQuarantineTestCase(PoolTestCase):
    """Regressao 14/dez: o pool quarentenou o residencial (tailscale) por
    falha transitoria e queimou o deadline do cliente em proxies publicos
    lentos, embora o residencial respondesse em ~10s. O residencial so pode
    cair por falhas REAIS de conexao repetidas."""

    BOTCHECK = "Sign in to confirm you're not a bot"
    FORMAT_ERR = "ERROR: [youtube] gWML1_r4oYk: Requested format is not available"
    CONN_ERR = "Unable to connect to proxy: Tunnel connection failed: 500"
    CONTENT_ERR = "ERROR: [youtube] x: This video is unavailable"

    def test_classify_error(self):
        self.assertEqual(classify_error(self.BOTCHECK), "transient")
        self.assertEqual(classify_error(self.FORMAT_ERR), "transient")
        self.assertEqual(classify_error(self.CONN_ERR), "connection")
        self.assertEqual(classify_error(self.CONTENT_ERR), "content")
        self.assertEqual(classify_error("algo estranho"), "other")

    def test_frp_nao_quarentena_por_botcheck_nem_formato(self):
        pool = self.make_pool(FakeUrlopen())
        for err in (self.BOTCHECK, self.FORMAT_ERR, self.CONTENT_ERR):
            self.assertFalse(pool.mark_failure(FRP, error=err))
            self.assertNotIn(FRP, pool.quarantine_until)
        # e continua sendo o candidato #1
        self.assertEqual(pool.get_candidates(limit=3)[0], FRP)

    def test_frp_quarentena_so_apos_falhas_de_conexao_repetidas(self):
        pool = self.make_pool(FakeUrlopen())
        self.assertFalse(pool.mark_failure(FRP, error=self.CONN_ERR))
        self.assertFalse(pool.mark_failure(FRP, error=self.CONN_ERR))
        self.assertNotIn(FRP, pool.quarantine_until)
        self.assertTrue(pool.mark_failure(FRP, error=self.CONN_ERR))
        self.assertIn(FRP, pool.quarantine_until)
        # quarentenado legitimamente: sai da frente (nao queima deadline)
        self.assertNotIn(FRP, pool.get_candidates(limit=3))

    def test_frp_sucesso_zera_contador(self):
        pool = self.make_pool(FakeUrlopen())
        pool.mark_failure(FRP, error=self.CONN_ERR)
        pool.mark_failure(FRP, error=self.CONN_ERR)
        pool.mark_success(FRP)
        self.assertEqual(pool.frp_consecutive_failures, 0)
        self.assertFalse(pool.mark_failure(FRP, error=self.CONN_ERR))
        self.assertNotIn(FRP, pool.quarantine_until)

    def test_publico_quarentena_na_primeira_falha(self):
        pool = self.make_pool(FakeUrlopen())
        pub = "http://1.2.3.4:8080"
        self.assertTrue(pool.mark_failure(pub, error=self.BOTCHECK))
        self.assertIn(pub, pool.quarantine_until)

    def test_dockerfile_tem_runtime_js_e_ejs(self):
        # Regressao 14/dez: sem runtime JS o yt-dlp nao resolve o
        # n-challenge, os formatos vem sem URL (SABR) e todo download
        # falha com "Requested format is not available".
        base = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(base, "Dockerfile")) as f:
            dockerfile = f.read()
        self.assertIn("deno.land/install.sh", dockerfile)
        with open(os.path.join(base, "requirements.txt")) as f:
            req = f.read()
        self.assertIn("yt-dlp-ejs", req)
        self.assertEqual(classify_error("This video is DRM protected"), "transient")

    def test_info_sem_format_best(self):
        # Regressao 14/dez: /api/info com format='best' + client android
        # devolve "Requested format is not available" e derruba a extracao
        # mesmo com o residencial saudavel. Info nao pode selecionar formato.
        main_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py")
        with open(main_py) as f:
            src = f.read()
        info_section = src.split("async def get_info")[1].split("@app.get")[0]
        self.assertNotIn("'format': 'best'", info_section)
        self.assertNotIn('"format": "best"', info_section)

    def test_attempt_plan_residencial_com_retry_antes_dos_publicos(self):
        pool = self.make_pool(FakeUrlopen())
        pool.active_proxies = ["http://1.2.3.4:8080", "http://9.9.9.9:3128",
                               "http://10.0.0.1:80", "http://10.0.0.2:80"]
        plan = pool.attempt_plan(frp_retries=3, max_public=2)
        self.assertEqual(plan[:3], [FRP, FRP, FRP])
        publics = [p for p in plan if p not in (FRP, None)]
        self.assertEqual(len(publics), 2)
        self.assertEqual(plan[-1], None)  # direto por ultimo


if __name__ == "__main__":
    unittest.main()


#!/usr/bin/env python3
"""Contrato tela↔backend do yt-dlp-server (Frente C).

Prova (sem rede): toda rota chamada pelas telas existe no backend, o modal
de conversão existe nas duas páginas, e o fluxo usa blob+progresso em vez
do POST /download JSON que não existia (causa do "não aparece modal").

Rodar: python3 -m unittest test_ui_contract -v
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MAIN = (ROOT / "main.py").read_text(encoding="utf-8")
ROUTES = set(re.findall(r"@app\.(?:get|post)\('([^']+)'", MAIN))


def _fetch_paths(html: str) -> set[str]:
    paths = set()
    for m in re.finditer(r"fetch\(\s*[`'\"]([^`'\"]+)", html):
        raw = m.group(1)
        path = raw.split("?")[0].split("${")[0]
        if path.startswith("/"):
            paths.add(path)
    for m in re.finditer(r"['\"](/stream\?[^'\"]*)['\"]", html):
        paths.add("/stream")
    return paths


class UiContractTest(unittest.TestCase):
    def test_telas_so_chamam_rotas_existentes(self):
        for page in ("static/dashboard.html", "static/index.html"):
            html = (ROOT / page).read_text(encoding="utf-8")
            for path in _fetch_paths(html):
                self.assertIn(path, ROUTES, f"{page} chama rota inexistente: {path}")

    def test_rotas_mortas_removidas(self):
        for page in ("static/dashboard.html", "static/index.html"):
            html = (ROOT / page).read_text(encoding="utf-8")
            self.assertNotIn("/api/stats/history", html)
            self.assertNotIn("/api/stats/network", html)
            self.assertNotIn("`/download?", html)

    def test_modal_de_conversao_nas_duas_telas(self):
        for page in ("static/dashboard.html", "static/index.html"):
            html = (ROOT / page).read_text(encoding="utf-8")
            for marker in ('id="dl-modal"', 'id="m-thumb"', 'id="m-quality"',
                           'id="m-download-btn"', 'id="m-save-btn"',
                           "getReader()", "createObjectURL", "modalSaveAgain"):
                self.assertIn(marker, html, f"{page} sem {marker}")

    def test_info_expoe_plataforma_e_busca_multipla(self):
        self.assertIn("safe['platform'] = _detect_platform(url)", MAIN)
        self.assertIn("'entries': entries", MAIN)

    def test_mp3_qualidade_padrao_com_k(self):
        self.assertIn("'--audio-quality', '192k'", MAIN)

    def test_download_escreve_arquivo_nao_stdout(self):
        # Com '-o -' o yt-dlp pula -x/--audio-format e o "MP3" sai como
        # m4a rotulado (achado da Frente C em produção).
        self.assertNotIn("'-o', '-'", MAIN)
        self.assertIn("out.%(ext)s", MAIN)
        self.assertIn("expected_ext", MAIN)
        self.assertIn("f'{q}k'", MAIN)


if __name__ == "__main__":
    unittest.main()

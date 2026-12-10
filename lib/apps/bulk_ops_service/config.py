"""Configuração: credenciais do .env da raiz e liberações próprias deste serviço."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

AQUI = Path(__file__).resolve().parent
RAIZ = AQUI.parents[1]  # pasta "microserviço top"


def _ler_env(caminho: Path) -> dict[str, str]:
    vals: dict[str, str] = {}
    if not caminho.exists():
        return vals
    for linha in caminho.read_text(encoding="utf-8").splitlines():
        linha = linha.strip()
        if not linha or linha.startswith("#") or "=" not in linha:
            continue
        k, v = linha.split("=", 1)
        vals[k.strip()] = v.strip().strip('"').strip("'")
    return vals


@dataclass
class Config:
    client_id: str
    secret: str
    base_url: str
    qps: int = 5
    homes_escrita: set[str] = field(default_factory=lambda: {"265054363"})
    escrita_todas: bool = False
    escrita_excluir: str = ""
    max_chamadas_lote: int = 3000
    redis_url: str = ""  # vazio = JSON em dados/; preenchido = Upstash/Redis compartilhado (PC + Vercel)
    pasta_dados: Path = AQUI / "dados"
    base_lojas_origem: Path = RAIZ / "mvp_sof" / "base_lojas.json"
    estado_feriados: Path = RAIZ / "mvp_sof" / "estado.json"  # só leitura

    def pode_escrever(self, home_id: str, nome_loja: str = "") -> bool:
        hid = str(home_id)
        if hid in self.homes_escrita:
            return True
        if self.escrita_todas:
            return not (self.escrita_excluir and re.search(self.escrita_excluir, nome_loja or "", re.I))
        return False


def carregar() -> Config:
    env = {**_ler_env(RAIZ / ".env"), **_ler_env(AQUI / "liberacoes.env"), **os.environ}
    homes = {h.strip() for h in env.get("SOF_LOTE_HOMES_ESCRITA", "265054363").split(",") if h.strip()}
    cfg = Config(
        client_id=env.get("TUYA_CLIENT_ID", ""),
        secret=env.get("TUYA_CLIENT_SECRET", ""),
        base_url=env.get("TUYA_BASE_URL", "https://openapi.tuyaus.com"),
        qps=int(env.get("SOF_LOTE_QPS", "5")),
        homes_escrita=homes,
        escrita_todas=env.get("SOF_LOTE_ESCRITA_TODAS", "").strip().lower() in ("1", "sim", "true"),
        escrita_excluir=env.get("SOF_LOTE_ESCRITA_EXCLUIR", "").strip(),
        max_chamadas_lote=int(env.get("SOF_LOTE_MAX_CHAMADAS", "3000")),
        redis_url=(env.get("SOF_LOTE_REDIS_URL") or env.get("REDIS_URL") or env.get("KV_URL") or "").strip(),
    )
    if env.get("SOF_LOTE_DADOS"):
        cfg.pasta_dados = Path(env["SOF_LOTE_DADOS"])
    return cfg

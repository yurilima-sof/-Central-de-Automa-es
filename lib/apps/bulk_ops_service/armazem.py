"""Persistência. Duas implementações com a mesma interface:

  * Armazem       -> JSON em dados/ (desenvolvimento e testes; trava só dentro do processo)
  * ArmazemRedis  -> Upstash/Redis (PC e Vercel compartilham estado; trava por loja vale entre os dois)

criar_armazem(cfg) escolhe: com REDIS_URL/KV_URL configurado usa Redis, senão JSON.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import threading
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any, Callable

_trava = threading.Lock()


class _Base:
    def ler(self, nome: str, padrao: Any) -> Any: ...
    def gravar(self, nome: str, valor: Any) -> None: ...
    def atualizar(self, nome: str, padrao: Any, fn: Callable[[Any], Any]) -> Any: ...

    def historico_add(self, registro: dict) -> None:
        registro = {"quando": datetime.now(ZoneInfo(os.getenv("SOF_FUSO", "America/Recife"))).replace(tzinfo=None).isoformat(timespec="seconds"), **registro}

        def fn(h):
            h.insert(0, registro)
            return h[:500]
        self.atualizar("historico", [], fn)

    def contar_chamadas(self, n: int) -> None:
        if not n:
            return
        mes = datetime.now(ZoneInfo(os.getenv("SOF_FUSO", "America/Recife"))).replace(tzinfo=None).strftime("%Y-%m")

        def fn(c):
            c[mes] = c.get(mes, 0) + n
            return c
        self.atualizar("chamadas", {}, fn)


class Armazem(_Base):
    """JSON em disco, gravação atômica."""

    tipo = "json"

    def __init__(self, pasta: Path) -> None:
        self.pasta = Path(pasta)
        self.pasta.mkdir(parents=True, exist_ok=True)
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def _caminho(self, nome: str) -> Path:
        return self.pasta / f"{nome}.json"

    def ler(self, nome: str, padrao: Any) -> Any:
        p = self._caminho(nome)
        if not p.exists():
            return padrao
        with _trava:
            return json.loads(p.read_text(encoding="utf-8"))

    def gravar(self, nome: str, valor: Any) -> None:
        with _trava:
            self._gravar(nome, valor)

    def _gravar(self, nome: str, valor: Any) -> None:
        p = self._caminho(nome)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(valor, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, p)

    def atualizar(self, nome: str, padrao: Any, fn) -> Any:
        p = self._caminho(nome)
        with _trava:
            valor = json.loads(p.read_text(encoding="utf-8")) if p.exists() else padrao
            valor = fn(valor)
            self._gravar(nome, valor)
            return valor

    @asynccontextmanager
    async def trava(self, nome: str, ttl_s: int = 120):
        async with self._locks[nome]:
            yield


class ArmazemRedis(_Base):
    """Upstash/Redis pelo protocolo Redis (rediss://). Cada assunto é uma chave JSON com prefixo."""

    tipo = "redis"
    _LIBERA = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"

    def __init__(self, url: str, prefixo: str = "sofauto:") -> None:
        import redis  # import tardio: só quem usa Redis precisa do pacote
        self.r = redis.Redis.from_url(url, decode_responses=True, socket_timeout=10)
        self.url = url
        self.p = prefixo

    def ler(self, nome: str, padrao: Any) -> Any:
        v = self.r.get(self.p + nome)
        return padrao if v is None else json.loads(v)

    def gravar(self, nome: str, valor: Any) -> None:
        self.r.set(self.p + nome, json.dumps(valor, ensure_ascii=False, separators=(",", ":")))

    def atualizar(self, nome: str, padrao: Any, fn) -> Any:
        """Leitura-modificação-gravação com WATCH/MULTI (repete se outro processo gravou no meio)."""
        chave = self.p + nome
        res: dict = {}

        def tx(pipe):
            v = pipe.get(chave)
            novo = fn(padrao if v is None else json.loads(v))
            pipe.multi()
            pipe.set(chave, json.dumps(novo, ensure_ascii=False, separators=(",", ":")))
            res["v"] = novo
        self.r.transaction(tx, chave)
        return res["v"]

    @asynccontextmanager
    async def trava(self, nome: str, ttl_s: int = 120, espera_s: int = 60):
        """Trava distribuída (SET NX PX). Vale para PC e Vercel ao mesmo tempo."""
        chave, dono = f"{self.p}trava:{nome}", secrets.token_hex(8)
        limite = time.monotonic() + espera_s
        while not self.r.set(chave, dono, nx=True, px=ttl_s * 1000):
            if time.monotonic() > limite:
                raise RuntimeError(f"Outra operação está mexendo em '{nome}' agora. Tente de novo em instantes.")
            await asyncio.sleep(0.5)
        try:
            yield
        finally:
            try:
                self.r.eval(self._LIBERA, 1, chave, dono)
            except Exception:  # noqa: BLE001  sem Lua: confere o dono e apaga; senão expira pelo TTL
                try:
                    if self.r.get(chave) == dono:
                        self.r.delete(chave)
                except Exception:  # noqa: BLE001
                    pass


def url_redis(env: dict | None = None) -> str:
    env = env if env is not None else os.environ
    return (env.get("SOF_LOTE_REDIS_URL") or env.get("REDIS_URL") or env.get("KV_URL") or "").strip()


def criar_armazem(cfg) -> _Base:
    return ArmazemRedis(cfg.redis_url) if cfg.redis_url else Armazem(cfg.pasta_dados)

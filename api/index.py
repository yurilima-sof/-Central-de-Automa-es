"""API da Central de Automações SOF na Vercel. Mesma lógica do sof_lote do PC (lib/apps/bulk_ops_service).

Rotas (vercel.json reescreve /api/<rota> para /api/index?rota=<rota>):
  GET  /api/auth/entrar            -> login Google (só @sof.eco.br)
  GET  /api/auth/retorno           -> volta do Google, cria a sessão
  GET  /api/auth/sair              -> encerra a sessão
  GET  /api/eu                     -> {email, nome, papel} ou 401
  POST /api/ferramenta/<nome>      -> chama a ferramenta (mesmas do MCP), corpo = argumentos JSON
  GET  /api/cron/conferir          -> Cron da Vercel (Authorization: Bearer CRON_SECRET)

Variáveis de ambiente: TUYA_CLIENT_ID, TUYA_CLIENT_SECRET, TUYA_BASE_URL, REDIS_URL/KV_URL (Upstash),
GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, SOF_SESSAO_SEGREDO, CRON_SECRET,
SOF_AUTOMACOES_PAPEIS ("email:papel;email:papel"), SOF_AUTOMACOES_PAPEL_PADRAO (padrão: leitura),
SOF_LOTE_HOMES_ESCRITA / SOF_LOTE_ESCRITA_TODAS / SOF_LOTE_ESCRITA_EXCLUIR.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
import time
import traceback
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

LIB = Path(__file__).resolve().parents[1] / "lib"
sys.path.insert(0, str(LIB))

import httpx  # noqa: E402

from apps.bulk_ops_service.armazem import ArmazemRedis  # noqa: E402
from apps.bulk_ops_service.config import carregar  # noqa: E402
from apps.bulk_ops_service.ferramentas import PAPEIS, Ferramentas  # noqa: E402
from apps.bulk_ops_service.servico import Servico  # noqa: E402
from apps.bulk_ops_service.tuya_gateway import TuyaGateway  # noqa: E402

DOMINIO = "sof.eco.br"
SESSAO_H = 12
COOKIE = "sof_auto"


def _env(k: str, padrao: str = "") -> str:
    return (os.environ.get(k) or padrao).strip()


# ------------------------------------------------------------------ sessão (cookie assinado, sem banco)
def _assinar(dados: dict) -> str:
    corpo = base64.urlsafe_b64encode(json.dumps(dados, separators=(",", ":")).encode()).decode().rstrip("=")
    sig = hmac.new(_env("SOF_SESSAO_SEGREDO").encode(), corpo.encode(), hashlib.sha256).hexdigest()
    return f"{corpo}.{sig}"


def _ler_assinado(valor: str) -> dict | None:
    try:
        corpo, sig = valor.rsplit(".", 1)
        esperado = hmac.new(_env("SOF_SESSAO_SEGREDO").encode(), corpo.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, esperado):
            return None
        d = json.loads(base64.urlsafe_b64decode(corpo + "=" * (-len(corpo) % 4)))
        return d if d.get("exp", 0) > time.time() else None
    except Exception:  # noqa: BLE001
        return None


def _papel(email: str) -> str:
    """O papel é lido a cada requisição: mudar a variável na Vercel vale no próximo deploy, sem novo login."""
    for par in _env("SOF_AUTOMACOES_PAPEIS").split(";"):
        if ":" in par:
            e, p = par.rsplit(":", 1)
            if e.strip().lower() == email.lower() and p.strip() in PAPEIS:
                return p.strip()
    return _env("SOF_AUTOMACOES_PAPEL_PADRAO", "leitura")


def _cookies(h) -> dict:
    out = {}
    for parte in (h.get("Cookie") or "").split(";"):
        if "=" in parte:
            k, v = parte.strip().split("=", 1)
            out[k] = v
    return out


def _cookie(nome: str, valor: str, max_age: int) -> str:
    return f"{nome}={valor}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age={max_age}"


# ------------------------------------------------------------------ serviço (um por requisição)
def _ferramentas(usuario: str, nome: str = "") -> Ferramentas:
    cfg = carregar()
    if not cfg.redis_url:
        raise RuntimeError("Banco não configurado: ligue o Upstash ao projeto (REDIS_URL/KV_URL).")
    svc = Servico(cfg, ArmazemRedis(cfg.redis_url),
                  lambda: TuyaGateway(cfg.client_id, cfg.secret, cfg.base_url, cfg.qps, cfg.redis_url))
    svc.usuario, svc.usuario_nome = usuario, nome or usuario
    return Ferramentas(svc)


class handler(BaseHTTPRequestHandler):  # noqa: N801 (nome exigido pela Vercel)
    def _json(self, status: int, dados, cookies: list[str] | None = None) -> None:
        corpo = json.dumps(dados, ensure_ascii=False, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        for c in cookies or []:
            self.send_header("Set-Cookie", c)
        self.end_headers()
        self.wfile.write(corpo)

    def _redir(self, url: str, cookies: list[str] | None = None) -> None:
        self.send_response(302)
        self.send_header("Location", url)
        self.send_header("Cache-Control", "no-store")
        for c in cookies or []:
            self.send_header("Set-Cookie", c)
        self.end_headers()

    def _rota(self) -> tuple[str, dict]:
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        return q.pop("rota", u.path.removeprefix("/api/")).strip("/"), q

    def _base(self) -> str:
        """Endereço oficial (o único cadastrado no Google). Variável SOF_URL_BASE para trocar de domínio."""
        return _env("SOF_URL_BASE", "https://sof-automacoes.vercel.app").rstrip("/")

    def _host_atual(self) -> str:
        return f"https://{self.headers.get('x-forwarded-host') or self.headers.get('host')}"

    def _cron_ok(self, q: dict) -> bool:
        """Aceita 'Authorization: Bearer <segredo>', 'Authorization: <segredo>' ou 'X-Cron-Secret: <segredo>'
        (Vercel Cron e cron-job.org). Espaços e aspas nas pontas são ignorados."""
        segredo = _env("CRON_SECRET")
        if not segredo:
            return False
        for v in (self.headers.get("Authorization"), self.headers.get("X-Cron-Secret")):
            v = (v or "").strip().strip('"').strip()
            if v.lower().startswith("bearer "):
                v = v[7:].strip()
            if v and hmac.compare_digest(v, segredo):
                return True
        return False

    def _sessao(self) -> dict | None:
        return _ler_assinado(_cookies(self.headers).get(COOKIE, ""))

    # ---------------------------------------------------------------- GET
    def do_GET(self):  # noqa: N802
        rota, q = self._rota()
        try:
            if rota == "auth/entrar":
                if self._host_atual() != self._base():  # login só pelo endereço oficial (cookie e Google)
                    return self._redir(self._base() + "/api/auth/entrar")
                estado = secrets.token_urlsafe(16)
                url = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
                    "client_id": _env("GOOGLE_CLIENT_ID"), "redirect_uri": self._base() + "/api/auth/retorno",
                    "response_type": "code", "scope": "openid email profile", "hd": DOMINIO,
                    "state": estado, "prompt": "select_account"})
                return self._redir(url, [_cookie("sof_estado", estado, 600)])
            if rota == "auth/retorno":
                return self._retorno(q)
            if rota == "auth/sair":
                return self._redir("/", [_cookie(COOKIE, "", 0)])
            if rota == "eu":
                s = self._sessao()
                if not s:
                    return self._json(401, {"erro": "Entre com sua conta Google @sof.eco.br."})
                return self._json(200, {"email": s["e"], "nome": s.get("n"), "papel": _papel(s["e"])})
            if rota == "cron/conferir":
                if not self._cron_ok(q):
                    return self._json(401, {"erro": "não autorizado: confira o CRON_SECRET no header Authorization"})
                return self._json(200, asyncio.run(_ferramentas("cron", "Conferência automática").meio_periodo_conferir()))
            return self._json(404, {"erro": "rota não encontrada"})
        except Exception as ex:  # noqa: BLE001
            traceback.print_exc()
            return self._json(500, {"erro": str(ex)})

    def _retorno(self, q: dict) -> None:
        if not q.get("code") or q.get("state") != _cookies(self.headers).get("sof_estado"):
            return self._redir("/?erro=login")
        tok = httpx.post("https://oauth2.googleapis.com/token", timeout=15, data={
            "code": q["code"], "client_id": _env("GOOGLE_CLIENT_ID"), "client_secret": _env("GOOGLE_CLIENT_SECRET"),
            "redirect_uri": self._base() + "/api/auth/retorno", "grant_type": "authorization_code"}).json()
        info = httpx.get("https://oauth2.googleapis.com/tokeninfo", params={"id_token": tok.get("id_token", "")},
                         timeout=15).json()
        email = (info.get("email") or "").lower()
        ok = (info.get("aud") == _env("GOOGLE_CLIENT_ID") and str(info.get("email_verified")) == "true"
              and email.endswith("@" + DOMINIO) and info.get("hd") == DOMINIO)
        if not ok:
            return self._redir("/?erro=dominio", [_cookie("sof_estado", "", 0)])
        sessao = _assinar({"e": email, "n": info.get("name") or email, "exp": int(time.time()) + SESSAO_H * 3600})
        return self._redir("/", [_cookie(COOKIE, sessao, SESSAO_H * 3600), _cookie("sof_estado", "", 0)])

    # ---------------------------------------------------------------- POST
    def do_POST(self):  # noqa: N802
        rota, _ = self._rota()
        if not rota.startswith("ferramenta/"):
            return self._json(404, {"erro": "rota não encontrada"})
        if self.headers.get("X-SOF") != "1":  # bloqueia formulário de outro site (CSRF)
            return self._json(403, {"erro": "requisição recusada"})
        s = self._sessao()
        if not s:
            return self._json(401, {"erro": "Sessão expirada. Entre de novo."})
        nome = rota.split("/", 1)[1]
        try:
            n = int(self.headers.get("Content-Length") or 0)
            args = json.loads(self.rfile.read(n) or b"{}") if n else {}
            f = _ferramentas(s["e"], s.get("n") or s["e"])
            if not f.permitido(nome, _papel(s["e"]), args):
                return self._json(403, {"erro": "Seu acesso não permite esta ação (papel: "
                                                f"{_papel(s['e'])}). Peça a um admin."})
            return self._json(200, {"ok": True, "resultado": asyncio.run(f.chamar(nome, args))})
        except (ValueError, PermissionError) as ex:
            return self._json(200, {"ok": False, "erro": str(ex)})
        except Exception as ex:  # noqa: BLE001
            traceback.print_exc()
            return self._json(200, {"ok": False, "erro": getattr(ex, "message", None) or str(ex)})

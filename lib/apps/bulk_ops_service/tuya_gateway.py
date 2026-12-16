"""Adaptador (porta de saída) para a Tuya, sobre o cliente de apps.tuya_integration_service.

Só as rotas que este serviço usa. Todas comprovadas em produção pelo sof_tuya:
  * ligar/desligar automação é PUT .../actions/enable|disable (o use case antigo do
    automation_engine_service usa POST; aqui segue o que funciona na conta SOF);
  * cenas são lidas pela v1.1 (traz as ações convertidas, ex.: irIssueVii);
  * gravar cena é PUT com corpo completo (name, background, actions).
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from typing import Any, Protocol

BG = "https://images.tuyaus.com/smart/rule/cover/sport.png"


class Gateway(Protocol):
    chamadas: int

    async def automacoes(self, hid: str) -> list[dict]: ...
    async def cenas(self, hid: str) -> list[dict]: ...
    async def ativar(self, hid: str, aid: str, ligar: bool) -> None: ...
    async def criar_cena(self, hid: str, nome: str, acoes: list[dict]) -> str: ...
    async def gravar_cena(self, hid: str, sid: str, nome: str, acoes: list[dict]) -> None: ...
    async def apagar_cena(self, hid: str, sid: str) -> None: ...
    async def criar_automacao(self, hid: str, corpo: dict) -> str: ...
    async def apagar_automacao(self, hid: str, aid: str) -> None: ...
    async def gravar_automacao(self, hid: str, aid: str, corpo: dict) -> None: ...


class TuyaGateway:
    def __init__(self, client_id: str, secret: str, base_url: str, qps: int = 5, redis_url: str = "") -> None:
        from apps.tuya_integration_service import (
            AsyncRateLimiter,
            AsyncTuyaTokenManager,
            RegionRouter,
            TuyaHttpClient,
        )
        if not client_id or not secret:
            raise RuntimeError("TUYA_CLIENT_ID/TUYA_CLIENT_SECRET ausentes no .env da pasta 'microserviço top'.")
        rds = None
        if redis_url:  # token da Tuya e limite de chamadas compartilhados entre PC e Vercel
            import redis.asyncio as aioredis
            rds = aioredis.from_url(redis_url)
        router = RegionRouter(mock_base_url=base_url)
        tokens = AsyncTuyaTokenManager(client_id, secret, base_url_getter=router.get_base_url, redis_client=rds)
        self._cli = TuyaHttpClient(client_id, secret, tokens, router,
                                   AsyncRateLimiter(qps_limit=qps, redis_client=rds, bucket_key_prefix="sofauto:qps:"))
        self.chamadas = 0

    @staticmethod
    def _passageiro(ex: Exception, metodo: str) -> bool:
        """Erro que costuma sumir ao repetir: 1108 'uri path invalid' intermitente, rede, token.
        Só repete leitura (GET) ou falha antes de enviar o pedido (token), para não gravar duas vezes."""
        msg = str(getattr(ex, "message", ex))
        antes_de_enviar = "fetching token" in msg
        if metodo != "GET" and not antes_de_enviar:
            return False
        return antes_de_enviar or getattr(ex, "code", None) in (1108, 500, 501) or "Network error" in msg

    async def _r(self, metodo: str, caminho: str, corpo: dict | None = None) -> Any:
        for tentativa in range(3):
            self.chamadas += 1
            try:
                dados = await self._cli.request(metodo, caminho, json_body=corpo)
                break
            except Exception as ex:  # noqa: BLE001
                if tentativa < 2 and self._passageiro(ex, metodo):
                    logging.warning("tuya_repetindo %s %s: %s", metodo, caminho, getattr(ex, "message", ex))
                    await asyncio.sleep(0.8 * (tentativa + 1))
                    continue
                self._falhou(ex, metodo, caminho, corpo)
        return dados.get("result")

    @staticmethod
    def _falhou(ex: Exception, metodo: str, caminho: str, corpo: dict | None):
        """Registra o erro da Tuya com o corpo enviado (logs da Vercel e servidor.log) e repassa com a rota."""
        linha = json.dumps({"tuya_erro": getattr(ex, "code", None), "msg": getattr(ex, "message", str(ex)),
                            "metodo": metodo, "caminho": caminho, "corpo": corpo}, ensure_ascii=False)
        print(linha, file=sys.stderr, flush=True)  # stderr: no PC o stdout é o canal do MCP
        logging.warning(linha)
        if not hasattr(ex, "code"):
            raise ex
        msg = getattr(ex, "message", str(ex))
        raise type(ex)(f"{msg} ({metodo} {caminho})", code=getattr(ex, "code", None)) from ex

    async def automacoes(self, hid: str) -> list[dict]:
        return await self._r("GET", f"/v1.0/homes/{hid}/automations") or []

    async def cenas(self, hid: str) -> list[dict]:
        return await self._r("GET", f"/v1.1/homes/{hid}/scenes") or []

    async def ativar(self, hid: str, aid: str, ligar: bool) -> None:
        await self._r("PUT", f"/v1.0/homes/{hid}/automations/{aid}/actions/{'enable' if ligar else 'disable'}")

    async def criar_cena(self, hid: str, nome: str, acoes: list[dict]) -> str:
        return await self._r("POST", f"/v1.0/homes/{hid}/scenes", {"name": nome, "background": BG, "actions": acoes})

    async def gravar_cena(self, hid: str, sid: str, nome: str, acoes: list[dict]) -> None:
        await self._r("PUT", f"/v1.0/homes/{hid}/scenes/{sid}", {"name": nome, "background": BG, "actions": acoes})

    async def apagar_cena(self, hid: str, sid: str) -> None:
        await self._r("DELETE", f"/v1.0/homes/{hid}/scenes/{sid}")

    async def criar_automacao(self, hid: str, corpo: dict) -> str:
        return await self._r("POST", f"/v1.0/homes/{hid}/automations", {"background": BG, **corpo})

    async def apagar_automacao(self, hid: str, aid: str) -> None:
        await self._r("DELETE", f"/v1.0/homes/{hid}/automations/{aid}")

    async def gravar_automacao(self, hid: str, aid: str, corpo: dict) -> None:
        """Regrava a automação inteira (PUT é replace completo: o corpo precisa vir completo)."""
        await self._r("PUT", f"/v1.0/homes/{hid}/automations/{aid}", {"background": BG, **corpo})

"""Camada de ferramentas: a mesma lista de operações para o MCP do PC (sof_lote) e para a API da Vercel.

Cada ferramenta declara o papel mínimo:
  leitura  -> consultar retrato salvo, listas e histórico (0 chamadas à Tuya)
  operador -> ler a Tuya, gerar prévias e executar lotes
  admin    -> igual ao operador (reservado para ajustes futuros)
"""

from __future__ import annotations

from .servico import Servico

PAPEIS = {"leitura": 0, "operador": 1, "admin": 2}


def enxuto(p: dict, max_itens: int = 400) -> dict:
    """Resposta do plano para a tela: contagem por loja e no máximo max_itens itens (o plano completo fica salvo)."""
    por_loja: dict[str, dict] = {}
    for i in p["itens"]:
        r = por_loja.setdefault(i["home_id"], {"home_id": i["home_id"], "loja": i.get("loja"), "n": 0})
        r["n"] += 1
    return {**p, "itens": p["itens"][:max_itens], "total_itens": len(p["itens"]), "por_loja": list(por_loja.values())}


class Ferramentas:
    def __init__(self, svc: Servico) -> None:
        self.svc = svc

    # nome -> papel mínimo
    PAPEL = {
        "status": "leitura", "inventario": "leitura", "loja_detalhe": "leitura", "meio_periodo_listar": "leitura",
        "historico": "leitura",
        "planejar_automacoes": "operador", "planejar_cenas": "operador", "meio_periodo_planejar": "operador",
        "meio_periodo_editar": "operador", "meio_periodo_cancelar": "operador", "desfazer": "operador",
        "executar": "operador", "meio_periodo_conferir": "operador",
    }

    def permitido(self, nome: str, papel: str, args: dict) -> bool:
        minimo = self.PAPEL.get(nome)
        if minimo is None:
            return False
        if nome in ("inventario", "loja_detalhe") and args.get("atualizar"):
            minimo = "operador"  # ler a Tuya gasta cota
        return PAPEIS.get(papel, -1) >= PAPEIS[minimo]

    async def chamar(self, nome: str, args: dict | None = None):
        fn = getattr(self, nome, None)
        if nome not in self.PAPEL or fn is None:
            raise ValueError(f"Ferramenta desconhecida: {nome}")
        return await fn(**(args or {}))

    # ---------------------------------------------------------------- leitura
    async def status(self) -> dict:
        return self.svc.status()

    async def inventario(self, atualizar: bool = False, home_ids: list[str] | None = None) -> dict:
        return await self.svc.inventario(atualizar, home_ids, detalhe=False)

    async def loja_detalhe(self, home_id: str, atualizar: bool = False) -> dict:
        r = await self.svc.inventario(atualizar, [home_id], detalhe=True)
        return r["lojas"][0] if r["lojas"] else {}

    async def meio_periodo_listar(self) -> list[dict]:
        return self.svc.listar_meio_periodo()

    async def historico(self, limite: int = 50) -> dict:
        return {"historico": self.svc.historico(limite), "lotes": self.svc.lotes()}

    # ---------------------------------------------------------------- prévias (não alteram nada)
    async def planejar_automacoes(self, acao: str, selecao: list[dict] | None = None,
                                  filtros: dict | None = None) -> dict:
        """acao: ligar | desligar | trocar_cena | agendar_ligar (filtros.de/para = cena de origem/destino; selecao pode trazer de/para)."""
        if acao == "agendar_ligar":  # filtros: data, hora, lojas (códigos) ou home_ids
            return enxuto(await self.svc.planejar_agendar_ligar(filtros))
        if acao == "trocar_cena":
            p = enxuto(await self.svc.planejar_trocar_cena(selecao, filtros))
            p["itens"] = [{k: v for k, v in i.items() if k not in ("esperado", "nova", "antes")} for i in p["itens"]]
            return p
        return enxuto(self.svc.planejar_automacoes(acao, selecao, filtros))

    async def planejar_cenas(self, perfil: str, home_ids: list[str], temperatura: int | None = None,
                             vento: int | None = None) -> dict:
        return enxuto(await self.svc.planejar_cenas(perfil, temperatura, vento, home_ids))

    async def meio_periodo_planejar(self, data: str = "", corte: str = "", escopo: str = "loja",
                                    alvo: list[str] | None = None, nome: str = "Meio período",
                                    religar: str = "23:50", desligar_no_corte: bool = True,
                                    editar_mp_id: str | None = None, modo: str = "meio_periodo",
                                    data_fim: str = "") -> dict:
        """modo='feriado': dia inteiro de data até data_fim (corte é ignorado)."""
        if editar_mp_id:
            return await self.svc.planejar_editar_meio_periodo(editar_mp_id, data or None, corte or None,
                                                               religar or None, nome or None, desligar_no_corte,
                                                               data_fim or None)
        return await self.svc.planejar_meio_periodo(data, corte, escopo, alvo, nome, religar, desligar_no_corte,
                                                    modo, data_fim)

    async def meio_periodo_editar(self, mp_id: str, data: str | None = None, corte: str | None = None,
                                  religar: str | None = None, nome: str | None = None,
                                  desligar_no_corte: bool | None = None) -> dict:
        return await self.svc.planejar_editar_meio_periodo(mp_id, data, corte, religar, nome, desligar_no_corte)

    async def meio_periodo_cancelar(self, mp_id: str) -> dict:
        return self.svc.planejar_cancelar_meio_periodo(mp_id)

    async def desfazer(self, lote_id: str) -> dict:
        return enxuto(self.svc.planejar_desfazer(lote_id))

    # ---------------------------------------------------------------- escrita
    async def executar(self, plano_id: str, codigo: str) -> dict:
        return await self.svc.executar(plano_id, codigo)

    async def meio_periodo_conferir(self) -> dict:
        return await self.svc.conferir_meio_periodo()

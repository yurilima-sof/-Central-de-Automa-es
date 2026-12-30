"""Casos de uso (camada de aplicação). Todo lote segue: planejar -> confirmar (código) -> executar -> conferir.

Planos não alteram nada na Tuya. Executar exige o código do plano (vale 15 min) e grava antes uma
foto do estado anterior, usada pelo desfazer.
"""

from __future__ import annotations

import asyncio
import os
import time
import json
import re
import secrets
from pathlib import Path
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

from . import dominio as D
from .armazem import Armazem
from .config import Config

VALIDADE_PLANO_MIN = 15
FUSO = os.getenv("SOF_FUSO", "America/Recife")


def agora_local() -> datetime:
    """Hora de Brasília/Recife sem fuso anexado (a Vercel roda em UTC; o PC já está no horário local)."""
    return datetime.now(ZoneInfo(FUSO)).replace(tzinfo=None)
TIPOS = ("acionamento", "desligamento", "vazamento", "sistema")


def _erro(ex: Exception) -> str:
    return getattr(ex, "message", None) or str(ex)


def _sem_lojas(f: dict) -> bool:
    """Filtro com lista de lojas ou UFs presente mas vazia: nenhuma loja, nunca "todas"."""
    return any(k in f and f[k] is not None and len(f[k]) == 0 for k in ("home_ids", "ufs"))


def _agrupar(itens: list[dict]) -> dict[str, list[dict]]:
    g: dict[str, list[dict]] = defaultdict(list)
    for it in itens:
        g[str(it["home_id"])].append(it)
    return g


def _normalizar_acoes(acoes: list[dict]) -> list[dict]:
    """Ações lidas pela v1.1 vêm como irIssueVii; para gravar de volta a API só aceita dpIssue."""
    out = []
    for a in acoes or []:
        p = a.get("executor_property") or {}
        if a.get("action_executor") == "irIssueVii" and "key" not in p and "keyId" not in p:
            out.append({"action_executor": "dpIssue", "entity_id": a["entity_id"], "executor_property": dict(p)})
        else:
            out.append({k: a[k] for k in ("action_executor", "entity_id", "executor_property") if k in a})
    return out


LOJAS_EM_PARALELO = 5  # lojas tratadas ao mesmo tempo
ORCAMENTO_S = 30  # meio período/feriado: lojas que não começam em 30 s ficam para a próxima chamada (limite de 60 s da Vercel)


class Servico:
    def __init__(self, cfg: Config, armazem: Armazem, gateway_factory: Callable[[], Any],
                 agora: Callable[[], datetime] | None = None) -> None:
        self.cfg = cfg
        self.db = armazem
        self._gw_factory = gateway_factory
        self._gw = None
        self.agora = agora or agora_local
        self.usuario = os.getenv("SOF_LOTE_USUARIO", "pc")  # quem opera: e-mail na Vercel; no PC, SOF_LOTE_USUARIO
        self.usuario_nome = os.getenv("SOF_LOTE_USUARIO_NOME", "PC (app Claude)")

    # ------------------------------------------------------------------ infraestrutura
    @property
    def gw(self):
        if self._gw is None:
            self._gw = self._gw_factory()
        return self._gw

    async def _medir(self, coro):
        antes = self.gw.chamadas
        try:
            return await coro
        finally:
            self.db.contar_chamadas(self.gw.chamadas - antes)

    def lojas(self) -> list[dict]:
        lojas = self.db.ler("lojas", None)
        if lojas is None:  # primeira vez: copia só o cadastro (código, nome, UF, cidade, fuso)
            origem = self.cfg.base_lojas_origem
            if not origem.exists():  # na Vercel: cadastro empacotado pelo montar.py
                origem = Path(__file__).with_name("cadastro_lojas.json")
            if not origem.exists():
                raise RuntimeError("Cadastro de lojas vazio no banco. Rode a migração pelo PC (migrar_para_upstash).")
            base = json.loads(origem.read_text(encoding="utf-8"))
            lojas = [{k: l.get(k) for k in ("home_id", "codigo", "nome", "cidade", "uf", "fuso")}
                     for l in (base["lojas"] if isinstance(base, dict) else base)]
            self.db.gravar("lojas", lojas)
        return lojas

    def loja(self, hid: str) -> dict:
        l = next((x for x in self.lojas() if str(x["home_id"]) == str(hid)), None)
        if not l:
            raise ValueError(f"Loja {hid} não está no cadastro.")
        return l

    def _pref(self, loja: dict) -> str:
        return loja.get("codigo") if loja.get("codigo") not in (None, "", "-") else "SOF"

    def _liberada(self, loja: dict) -> bool:
        return self.cfg.pode_escrever(str(loja["home_id"]), loja.get("nome") or "")

    # ------------------------------------------------------------------ inventário
    async def _ler_loja(self, hid: str) -> dict:
        auts, cenas = await self.gw.automacoes(hid), await self.gw.cenas(hid)
        por_id = {c.get("scene_id") or c.get("id"): c for c in cenas}
        return {
            "atualizado_em": self.agora().isoformat(timespec="seconds"), "erro": None,
            "automacoes": [D.resumo_automacao(a, por_id) for a in auts],
            "cenas": [{"id": sid, "nome": (c.get("name") or "").strip(), "perfil": D.perfil_da_cena(c.get("name")),
                       "acs": D.contar_acs(c)} for sid, c in por_id.items()],
        }

    async def inventario(self, atualizar: bool = False, home_ids: list[str] | None = None,
                         detalhe: bool = True) -> dict:
        lojas = self.lojas()
        alvo = [str(l["home_id"]) for l in lojas if not home_ids or str(l["home_id"]) in set(map(str, home_ids))]
        inv = self.db.ler("inventario", {})
        if atualizar:
            sem = asyncio.Semaphore(4)

            async def um(hid):
                async with sem:
                    try:
                        return hid, await self._ler_loja(hid)
                    except Exception as ex:  # noqa: BLE001
                        return hid, {**inv.get(hid, {}), "erro": _erro(ex),
                                     "atualizado_em": self.agora().isoformat(timespec="seconds")}
            res = await self._medir(asyncio.gather(*(um(h) for h in alvo)))
            novos = dict(res)

            def fn(v):
                v.update(novos)
                return v
            inv = self.db.atualizar("inventario", {}, fn)
        mps = self._mps_ativos_por_loja()
        saida = []
        for l in lojas:
            hid = str(l["home_id"])
            if hid not in alvo:
                continue
            v = inv.get(hid) or {}
            auts = v.get("automacoes") or []
            cenas = v.get("cenas") or []
            reg = {**l, "home_id": hid, "liberada": self._liberada(l), "atualizado_em": v.get("atualizado_em"),
                   "erro": v.get("erro"), "meio_periodo": mps.get(hid, []),
                   "perfis": sorted({c["perfil"] for c in cenas if c.get("perfil")}),
                   "contagem": {"total": len(auts), "ativas": sum(a["ativa"] for a in auts),
                                **{t: sum(a["tipo"] == t for a in auts) for t in TIPOS},
                                **{f"{t}_ativas": sum(a["tipo"] == t and a["ativa"] for a in auts) for t in TIPOS}}}
            if detalhe:
                reg.update(automacoes=auts, cenas=cenas)
            saida.append(reg)
        return {"lojas": saida, "atualizado": atualizar}

    # ------------------------------------------------------------------ planos
    def _novo_plano(self, tipo: str, resumo: str, itens: list[dict], chamadas: int, extra: dict | None = None) -> dict:
        if chamadas > self.cfg.max_chamadas_lote:
            raise ValueError(f"Lote estimado em {chamadas} chamadas, acima do limite ({self.cfg.max_chamadas_lote}). "
                             "Divida em partes.")
        agora = self.agora()
        p = {"id": f"P{agora:%Y%m%d%H%M%S}{secrets.token_hex(2)}", "tipo": tipo, "resumo": resumo,
             "codigo": secrets.token_hex(3).upper(), "criado_em": agora.isoformat(timespec="seconds"),
             "expira_em": (agora + timedelta(minutes=VALIDADE_PLANO_MIN)).isoformat(timespec="seconds"),
             "itens": itens, "chamadas_estimadas": chamadas, "executado": False, **(extra or {})}

        def fn(ps):
            limite = (agora - timedelta(days=2)).isoformat()
            ps = {k: v for k, v in ps.items() if v["criado_em"] >= limite}
            ps[p["id"]] = p
            return ps
        self.db.atualizar("planos", {}, fn)
        return p

    def _bloqueio(self, loja: dict) -> str | None:
        return None if self._liberada(loja) else "loja sem liberação de escrita neste serviço"

    # ---- automações
    def planejar_automacoes(self, acao: str, selecao: list[dict] | None = None, filtros: dict | None = None) -> dict:
        if acao not in ("ligar", "desligar"):
            raise ValueError("acao deve ser 'ligar' ou 'desligar'.")
        alvo_ativa = acao == "ligar"
        inv = self.db.ler("inventario", {})
        f = filtros or {}
        if selecao is None and _sem_lojas(f):
            raise ValueError("Nenhuma loja na lista: ajuste a busca ou os filtros de UF.")
        rx = re.compile(f["nome_contem"], re.I) if f.get("nome_contem") else None
        escolhidos = {(str(s["home_id"]), s["automation_id"]) for s in selecao or []}
        itens, ja, bloqueadas = [], 0, {}
        for l in self.lojas():
            hid = str(l["home_id"])
            if f.get("home_ids") and hid not in set(map(str, f["home_ids"])):
                continue
            if f.get("ufs") and (l.get("uf") or "") not in set(f["ufs"]):
                continue
            for a in (inv.get(hid) or {}).get("automacoes") or []:
                if selecao is not None:
                    if (hid, a["id"]) not in escolhidos:
                        continue
                else:
                    if f.get("tipos") and a["tipo"] not in f["tipos"]:
                        continue
                    if rx and not rx.search(a["nome"]):
                        continue
                if a["tipo"] == "sistema":
                    continue  # automações do feriado/meio período não entram em lote
                if a["ativa"] == alvo_ativa:
                    ja += 1
                    continue
                motivo = self._bloqueio(l)
                if motivo:
                    bloqueadas[hid] = {"home_id": hid, "loja": l["nome"], "motivo": motivo}
                    continue
                itens.append({"home_id": hid, "loja": l["nome"], "codigo": l.get("codigo"), "id": a["id"],
                              "nome": a["nome"], "tipo": a["tipo"], "de": a["ativa"], "para": alvo_ativa})
        if not itens:
            raise ValueError("Nada a fazer: nenhuma automação selecionada fora do estado pedido "
                             f"({ja} já estavam {'ligadas' if alvo_ativa else 'desligadas'}).")
        n_lojas = len({i["home_id"] for i in itens})
        return self._novo_plano("automacoes", f"{acao} {len(itens)} automação(ões) em {n_lojas} loja(s)", itens,
                                len(itens) + 2 * n_lojas,
                                {"acao": acao, "ja_no_estado": ja, "bloqueadas": list(bloqueadas.values())})

    # ---- agendar reativação (a própria Tuya reativa na data, como o religar do feriado)
    async def planejar_agendar_ligar(self, filtros: dict | None = None) -> dict:
        """filtros: {data 'AAAA-MM-DD', hora 'HH:MM' (padrão 06:00, hora da loja), lojas [códigos/home_ids]
        ou home_ids, tipos opcional}. Reativa as automações desligadas hoje (menos as do sistema)."""
        f = filtros or {}
        try:
            dia = date.fromisoformat(str(f.get("data") or "").strip())
        except ValueError:
            raise ValueError("Informe a data da reativação (AAAA-MM-DD).") from None
        hora = D.hhmm(D.minutos(f.get("hora") or "06:00"))
        quando = datetime.combine(dia, datetime.min.time()) + timedelta(minutes=D.minutos(hora))
        if quando <= self.agora() + timedelta(minutes=5):
            raise ValueError("A reativação precisa estar pelo menos 5 minutos no futuro.")
        if quando - self.agora() > timedelta(days=60):
            raise ValueError("Agende a reativação para no máximo 60 dias à frente.")
        alvo = [str(x).strip().split(".")[-1] for x in (f.get("lojas") or []) if str(x).strip()]
        if alvo:
            lojas = self._lojas_escopo("loja", alvo)
            faltam = sorted(set(a.lower() for a in alvo) - {str(l["home_id"]).lower() for l in lojas}
                            - {(l.get("codigo") or "").lower() for l in lojas})
            if faltam:
                raise ValueError(f"Loja(s) não encontrada(s): {', '.join(faltam)}.")
        elif f.get("home_ids"):
            ids = set(map(str, f["home_ids"]))
            lojas = [l for l in self.lojas() if str(l["home_id"]) in ids]
        else:
            raise ValueError("Nenhuma loja escolhida para a reativação.")
        mvp, ja = self._feriados_mvp(), self._mps_ativos_por_loja()
        itens, bloqueadas = [], []
        for l in lojas:
            hid = str(l["home_id"])
            motivo = self._bloqueio(l) or self._conflito_dias(l, hid, [dia.isoformat()], mvp, ja)
            if not motivo:
                try:
                    auts, cenas = await self._medir(asyncio.gather(self.gw.automacoes(hid), self.gw.cenas(hid)))
                except Exception as ex:  # noqa: BLE001
                    motivo = f"erro ao ler a Tuya: {_erro(ex)}"
            if motivo:
                bloqueadas.append({"home_id": hid, "loja": l["nome"], "motivo": motivo})
                continue
            por_id = {self._sid(c): c for c in cenas}
            reativar = []
            for a in auts:
                r = D.resumo_automacao(a, por_id)
                if r["ativa"] or r["tipo"] == "sistema" or (f.get("tipos") and r["tipo"] not in f["tipos"]):
                    continue
                reativar.append({"id": r["id"], "nome": r["nome"], "tipo": r["tipo"],
                                 "horarios": [h["time"] for h in r["horarios"]]})
            if not reativar:
                bloqueadas.append({"home_id": hid, "loja": l["nome"], "motivo": "nenhuma automação desligada para reativar"})
                continue
            itens.append({"home_id": hid, "loja": l["nome"], "codigo": l.get("codigo"), "fuso": l.get("fuso"),
                          "reativar": reativar})
        if not itens:
            raise ValueError("Nada a agendar. " + "; ".join(f"{b['loja']}: {b['motivo']}" for b in bloqueadas[:8]))
        n = sum(len(i["reativar"]) for i in itens)
        return self._novo_plano("agendar_ligar", f"reativar {n} automação(ões) em {len(itens)} loja(s) em {dia:%d/%m/%Y} às {hora}",
                                itens, 2 * len(itens), {"data": dia.isoformat(), "hora": hora, "bloqueadas": bloqueadas})

    async def _exec_agendar_ligar(self, p: dict) -> dict:
        dia = date.fromisoformat(p["data"])
        quando = datetime.combine(dia, datetime.min.time()) + timedelta(minutes=D.minutos(p["hora"]))
        if quando <= self.agora() + timedelta(minutes=2):
            raise ValueError("O horário da reativação já passou: gere a prévia de novo.")
        lojas_ok, falhas = {}, []
        for it in p["itens"]:
            hid = it["home_id"]
            l = self.loja(hid)
            if not self._liberada(l):
                falhas.append({"home_id": hid, "loja": it["loja"], "nome": it["loja"], "erro": "loja sem liberação"})
                continue
            pref, fuso = self._pref(l), l.get("fuso") or "America/Recife"
            ids = [a["id"] for a in it["reativar"]]
            criados: list[tuple[str, str]] = []
            async with self.db.trava(f"loja:{hid}"):
                try:
                    cena = await self.gw.criar_cena(hid, f"{pref}.REATIVAR {dia:%d/%m}", D.regras("ruleEnable", ids))
                    criados.append(("cena", cena))
                    auto = await self.gw.criar_automacao(hid, D.automacao_uso_unico(
                        f"{pref}.REATIVAR {dia:%d/%m} {p['hora']}", dia, p["hora"], fuso, cena))
                    criados.append(("auto", auto))
                    lojas_ok[hid] = {"pausadas": ids, "nomes": [a["nome"] for a in it["reativar"]], "loja": it["loja"],
                                     "cena_id": None, "auto_id": None, "cena_fim_id": cena, "auto_fim_id": auto}
                except Exception as ex:  # noqa: BLE001  -> desfaz o que foi criado nesta loja
                    falhas.append({"home_id": hid, "loja": it["loja"], "nome": it["loja"], "erro": _erro(ex)})
                    for tipo, oid in reversed(criados):
                        await self._apagar_quieto(self.gw.apagar_automacao if tipo == "auto" else self.gw.apagar_cena, hid, oid)
        rid = None
        if lojas_ok:
            rid = f"RA{self.agora():%Y%m%d%H%M%S}"
            reg = {"id": rid, "modo": "reativar", "nome": "Reativação", "data": p["data"], "data_fim": p["data"],
                   "corte": p["hora"], "religar": p["hora"], "desativa_as": p["hora"], "desligar_no_corte": False,
                   "escopo": "loja", "alvo": list(lojas_ok), "status": "programado",
                   "criado_em": self.agora().isoformat(timespec="seconds"), "lojas": lojas_ok,
                   "criado_por": self.usuario, "criado_por_nome": self.usuario_nome}
            self.db.atualizar("meio_periodo", [], lambda ms: [reg, *ms][:200])
        lote_id = self._salvar_lote(p, [])
        return {"ok": not falhas, "lote_id": lote_id, "mp_id": rid, "feitos": len(lojas_ok), "pulados": 0, "falhas": falhas}

    # ---- trocar a cena que a automação dispara
    @staticmethod
    def _sid(c: dict | None) -> str | None:
        return (c.get("scene_id") or c.get("id")) if c else None

    def _cena_ref(self, cenas: list[dict], ref: str | None) -> dict | None:
        """ref = id da cena, perfil (T-LOW) ou nome exato da cena."""
        if not ref:
            return None
        for c in cenas:
            if self._sid(c) == ref:
                return c
        r = str(ref).strip().upper()
        cand = [c for c in cenas if (D.perfil_da_cena(c.get("name") or "") or "") == r
                and not D.VENTO_RE.search(c.get("name") or "")]
        return cand[0] if cand else next((c for c in cenas if (c.get("name") or "").strip().upper() == r), None)

    def _pausadas_em_curso(self) -> dict[str, set]:
        """Automações desativadas agora por um meio período/feriado que já começou."""
        out: dict[str, set] = defaultdict(set)
        agora = self.agora()
        for mp in self.db.ler("meio_periodo", []):
            if mp["status"] not in ("programado", "em_andamento") or mp.get("modo") == "reativar":
                continue
            ini = datetime.combine(date.fromisoformat(mp["data"]), datetime.min.time()) + \
                timedelta(minutes=D.minutos(mp["desativa_as"]) - 2)
            if mp["status"] == "em_andamento" or agora >= ini:
                for hid, info in mp["lojas"].items():
                    out[hid] |= set(info.get("pausadas") or [])
        return out

    def _par_mesmo_ambiente(self, c_de: dict, cenas: list[dict], para_perfil: str) -> tuple[dict | None, str | None]:
        """Cena do perfil de destino no mesmo ambiente da cena de origem (T-MEDIUM.SH -> T-LOW.SH)."""
        validas = [c for c in cenas if D.perfil_da_cena(c.get("name") or "")]
        alvos = [c for c in validas if D.perfil_da_cena(c.get("name") or "") == para_perfil]
        if not alvos:
            return None, f"a loja não tem cena {para_perfil}"
        amb = D.ambiente_da_cena(c_de.get("name") or "")
        mesmo = [c for c in alvos if D.ambiente_da_cena(c.get("name") or "") == amb]
        if len(mesmo) == 1:
            return mesmo[0], None
        origem = [c for c in validas if D.perfil_da_cena(c.get("name") or "") == D.perfil_da_cena(c_de.get("name") or "")]
        if len(alvos) == 1 and len(origem) == 1:  # loja com um ambiente só: nomes podem diferir à toa
            return alvos[0], None
        return None, f"não achei {para_perfil} do mesmo ambiente de {(c_de.get('name') or '').strip()}"

    async def planejar_trocar_cena(self, selecao: list[dict] | None = None, filtros: dict | None = None) -> dict:
        """Prévia da troca das cenas disparadas por automações.
        Em massa: filtros {de, para, ufs, home_ids, tipos, nome_contem}. de/para = perfil (T-MEDIUM -> T-LOW):
        cada cena de origem troca pela do mesmo ambiente (T-MEDIUM.SH -> T-LOW.SH). de/para também aceitam nome ou id.
        Pontual: selecao [{home_id, automation_id, trocas: [{de, para}]}] (ou de/para direto, para quem dispara uma cena)."""
        f = filtros or {}
        rx = re.compile(f["nome_contem"], re.I) if f.get("nome_contem") else None
        escolha: dict[str, dict] = defaultdict(dict)
        for x in selecao or []:
            tr = x.get("trocas") or [{"de": x.get("de") or f.get("de"), "para": x.get("para") or f.get("para")}]
            escolha[str(x["home_id"])][x["automation_id"]] = tr
        de_perfil = str(f.get("de") or "").upper() if str(f.get("de") or "").upper() in D.PERFIS else None
        para_perfil = str(f.get("para") or "").upper() if str(f.get("para") or "").upper() in D.PERFIS else None
        if selecao:
            lojas = [self.loja(h) for h in escolha]
        else:
            if not f.get("de") or not f.get("para"):
                raise ValueError("Informe a cena de origem e a de destino.")
            if _sem_lojas(f):
                raise ValueError("Nenhuma loja na lista: ajuste a busca ou os filtros de UF.")
            lojas = [l for l in self.lojas()
                     if (not f.get("home_ids") or str(l["home_id"]) in set(map(str, f["home_ids"])))
                     and (not f.get("ufs") or (l.get("uf") or "") in set(f["ufs"]))]
        pausadas = self._pausadas_em_curso()
        itens, bloqueadas, ignoradas = [], [], []
        for l in lojas:
            hid = str(l["home_id"])
            motivo = self._bloqueio(l)
            if not motivo:
                try:
                    auts, cenas = await self._medir(asyncio.gather(self.gw.automacoes(hid), self.gw.cenas(hid)))
                except Exception as ex:  # noqa: BLE001
                    motivo = f"erro ao ler a Tuya: {_erro(ex)}"
            if motivo:
                bloqueadas.append({"home_id": hid, "loja": l["nome"], "motivo": motivo})
                continue
            por_id = {self._sid(c): c for c in cenas}
            for a in auts:
                aid, nome = a.get("automation_id") or a.get("id"), (a.get("name") or "").strip()
                gatilhos = list(dict.fromkeys(x.get("entity_id") for x in a.get("actions") or []
                                              if x.get("action_executor") == "ruleTrigger"))
                mapa, motivo = {}, None
                if selecao:
                    if aid not in escolha[hid]:
                        continue
                    for t in escolha[hid][aid]:
                        c_de = self._cena_ref(cenas, t.get("de")) if t.get("de") else (
                            por_id.get(gatilhos[0]) if len(gatilhos) == 1 else None)
                        c_para = self._cena_ref(cenas, t.get("para"))
                        if not t.get("de") and len(gatilhos) > 1:
                            motivo = "dispara mais de uma cena: escolha qual trocar"
                            break
                        if c_de is None or self._sid(c_de) not in gatilhos:
                            motivo = "não dispara a cena de origem"
                            break
                        if c_para is None:
                            motivo = "a cena de destino não existe nesta loja"
                            break
                        mapa[self._sid(c_de)] = self._sid(c_para)
                else:
                    if f.get("tipos") and D.classificar(a, por_id) not in f["tipos"]:
                        continue
                    if rx and not rx.search(nome):
                        continue
                    if de_perfil and para_perfil:
                        origem = [g for g in gatilhos if por_id.get(g)
                                  and D.perfil_da_cena(por_id[g].get("name") or "") == de_perfil]
                        if not origem:
                            continue  # não dispara nenhuma cena do perfil de origem
                        for g in origem:
                            c_para, motivo = self._par_mesmo_ambiente(por_id[g], cenas, para_perfil)
                            if motivo:
                                break
                            mapa[g] = self._sid(c_para)
                    else:
                        c_de, c_para = self._cena_ref(cenas, f["de"]), self._cena_ref(cenas, f["para"])
                        if not c_de or self._sid(c_de) not in gatilhos:
                            continue
                        if not c_para:
                            motivo = "a cena de destino não existe nesta loja"
                        else:
                            mapa[self._sid(c_de)] = self._sid(c_para)
                mapa = {d_: p_ for d_, p_ in mapa.items() if d_ != p_}
                if not motivo and aid in pausadas[hid]:
                    motivo = "está pausada por um meio período ou feriado em andamento"
                if not motivo and not mapa:
                    motivo = "já dispara essa cena"
                if not motivo:
                    motivo = D.motivo_nao_trocar(a, mapa, None, por_id)
                if motivo:
                    ignoradas.append({"home_id": hid, "loja": l["nome"], "nome": nome, "motivo": motivo})
                    continue
                trocas = [{"de": d_, "de_nome": (por_id[d_].get("name") or "").strip(),
                           "para": p_, "para_nome": (por_id[p_].get("name") or "").strip()} for d_, p_ in mapa.items()]
                regra = D.regra_de(a)
                itens.append({"home_id": hid, "loja": l["nome"], "codigo": l.get("codigo"), "id": aid, "nome": nome,
                              "tipo": D.classificar(a, por_id), "ativa": bool(a.get("enabled")),
                              "horarios": [h["time"] for h in D.horarios(a)], "trocas": trocas,
                              "de_nome": ", ".join(t["de_nome"] for t in trocas),
                              "para_nome": ", ".join(t["para_nome"] for t in trocas),
                              "esperado": D.assinatura(regra), "nova": D.trocar_cena_na_regra(regra, mapa), "antes": regra})
        if not itens:
            raise ValueError("Nada a trocar. " + "; ".join(
                f"{x['loja']}{', ' + x['nome'] if x.get('nome') else ''}: {x['motivo']}" for x in (ignoradas + bloqueadas)[:8]))
        n_lojas = len({i["home_id"] for i in itens})
        rot = f"{de_perfil} por {para_perfil}" if (de_perfil and para_perfil and not selecao) else "a cena"
        return self._novo_plano("trocar_cena", f"trocar {rot} em {len(itens)} automação(ões) de {n_lojas} loja(s)", itens,
                                len(itens) + 2 * n_lojas, {"bloqueadas": bloqueadas, "ignoradas": ignoradas})

    # ---- cenas padrão
    async def planejar_cenas(self, perfil: str, temperatura: int | None, vento: int | None,
                             home_ids: list[str]) -> dict:
        perfil = perfil.upper()
        if perfil not in D.PERFIS:
            raise ValueError(f"Perfil deve ser um de {D.PERFIS}.")
        if temperatura is None and vento is None:
            raise ValueError("Informe temperatura e/ou vento.")
        itens, ignoradas, bloqueadas = [], [], []
        for hid in map(str, home_ids):
            l = self.loja(hid)
            motivo = self._bloqueio(l)
            if motivo:
                bloqueadas.append({"home_id": hid, "loja": l["nome"], "motivo": motivo})
                continue
            cenas = await self._medir(self.gw.cenas(hid))
            por_id = {c.get("scene_id") or c.get("id"): c for c in cenas}
            achou = False
            for sid, c in por_id.items():
                if D.perfil_da_cena(c.get("name")) != perfil:
                    continue
                achou = True
                r = D.reescrever_cena(c, por_id, temperatura, vento)
                base = {"home_id": hid, "loja": l["nome"], "codigo": l.get("codigo"), "id": sid,
                        "nome": c.get("name"), "acs": D.contar_acs(c)}
                if not r["editavel"]:
                    ignoradas.append({**base, "motivo": r["motivo"]})
                elif not r["mudancas"]:
                    ignoradas.append({**base, "motivo": "já está com esses valores"
                                      + (f" ({'; '.join(r['avisos'])})" if r["avisos"] else "")})
                else:
                    itens.append({**base, "mudancas": r["mudancas"], "avisos": r["avisos"],
                                  "grava_vento": bool(r["vento_cena"])})
            if not achou:
                ignoradas.append({"home_id": hid, "loja": l["nome"], "motivo": f"sem cena {perfil}"})
        if not itens:
            raise ValueError("Nenhuma cena para alterar. " + "; ".join(f"{i['loja']}: {i['motivo']}"
                                                                        for i in (ignoradas + bloqueadas)[:8]))
        n_lojas = len({i["home_id"] for i in itens})
        chamadas = sum(1 + i["grava_vento"] for i in itens) + 2 * n_lojas
        alvo = " ".join(x for x in [f"{temperatura}°C" if temperatura is not None else "",
                                    f"vento {vento}" if vento is not None else ""] if x)
        return self._novo_plano("cenas", f"{perfil} → {alvo} em {len(itens)} cena(s) de {n_lojas} loja(s)", itens,
                                chamadas, {"perfil": perfil, "temperatura": temperatura, "vento": vento,
                                           "ignoradas": ignoradas, "bloqueadas": bloqueadas})

    # ---- desfazer
    def planejar_desfazer(self, lote_id: str) -> dict:
        lote = self.db.ler("lotes", {}).get(lote_id)
        if not lote:
            raise ValueError("Lote não encontrado.")
        if lote.get("desfeito"):
            raise ValueError("Este lote já foi desfeito.")
        if lote["tipo"] == "automacoes":
            itens = [{**f, "para": f["de"]} for f in lote["foto"] if f.get("alterado")]
            tipo = "desfazer_automacoes"
        elif lote["tipo"] == "cenas":
            itens = [f for f in lote["foto"] if f.get("alterado")]
            tipo = "desfazer_cenas"
        elif lote["tipo"] == "trocar_cena":
            itens = [{**f, "esperado": f["assinatura_depois"], "nova": f["antes"],
                      "trocas": [{"de": t["para"], "de_nome": t["para_nome"], "para": t["de"], "para_nome": t["de_nome"]}
                                 for t in f.get("trocas") or []],
                      "de_nome": f["para_nome"], "para_nome": f["de_nome"]}
                     for f in lote["foto"] if f.get("alterado")]
            tipo = "desfazer_trocar_cena"
        else:
            raise ValueError("Meio Período se desfaz pelo cancelar.")
        if not itens:
            raise ValueError("Nada para desfazer neste lote.")
        return self._novo_plano(tipo, f"desfazer {lote['resumo']}", itens,
                                len(itens) + len({i['home_id'] for i in itens}), {"lote_origem": lote_id})

    # ------------------------------------------------------------------ Meio Período
    def _feriados_mvp(self) -> dict:
        """Calendário de feriados do mvp_sof (só leitura). No PC lê o arquivo e guarda uma cópia no banco;
        na Vercel, onde o arquivo não existe, usa essa cópia."""
        try:
            e = json.loads(self.cfg.estado_feriados.read_text(encoding="utf-8"))
            copia = {"feriados": e.get("feriados", []),
                     "feriado_lojas": {h: {"desativadas": v.get("desativadas") or []}
                                       for h, v in (e.get("feriado_lojas") or {}).items()},
                     "copiado_em": self.agora().isoformat(timespec="seconds")}
            if copia != {**self.db.ler("feriados_mvp", {}), "copiado_em": copia["copiado_em"]}:
                self.db.gravar("feriados_mvp", copia)
            return copia
        except FileNotFoundError:
            return self.db.ler("feriados_mvp", {})
        except Exception:  # noqa: BLE001
            return self.db.ler("feriados_mvp", {})

    @staticmethod
    def _feriado_vale(f: dict, l: dict) -> bool:
        esc, alvo = f.get("escopo"), (f.get("alvo") or "").strip().lower()
        if esc == "nacional":
            return True
        if esc == "uf":
            return alvo == (l.get("uf") or "").lower()
        if esc == "cidade":
            return alvo == (l.get("cidade") or "").lower()
        return alvo == str(l["home_id"]).lower()

    def _lojas_escopo(self, escopo: str, alvo: str | list | None) -> list[dict]:
        alvos = {str(x).strip().lower() for x in (alvo if isinstance(alvo, list) else [alvo] if alvo else [])}
        f = {"todas": lambda l: True,
             "uf": lambda l: (l.get("uf") or "").lower() in alvos,
             "cidade": lambda l: (l.get("cidade") or "").lower() in alvos,
             "loja": lambda l: str(l["home_id"]).lower() in alvos or (l.get("codigo") or "").lower() in alvos}
        if escopo not in f:
            raise ValueError("escopo deve ser todas, uf, cidade ou loja.")
        return [l for l in self.lojas() if f[escopo](l)]

    def _mps_ativos_por_loja(self) -> dict[str, list]:
        out: dict[str, list] = defaultdict(list)
        for mp in self.db.ler("meio_periodo", []):
            if mp["status"] in ("programado", "em_andamento"):
                for hid, info in mp["lojas"].items():
                    out[hid].append({"id": mp["id"], "data": mp["data"], "data_fim": mp.get("data_fim") or mp["data"],
                                     "modo": mp.get("modo", "meio_periodo"), "corte": mp["corte"],
                                     "religar": mp["religar"], "nome": mp["nome"], "pausadas": len(info["pausadas"])})
        return out

    @staticmethod
    def _dias_mp(m: dict) -> set[str]:
        ini = date.fromisoformat(m["data"])
        return {d.isoformat() for d in D.dias_entre(ini, date.fromisoformat(m.get("data_fim") or m["data"]))}

    @staticmethod
    def _rotulo_mp(m: dict) -> str:
        return {"feriado": "feriado", "reativar": "reativação agendada"}.get(m.get("modo"), "meio período")

    def _conflito_dias(self, l: dict, hid: str, dias: list[str], mvp: dict, ja: dict, ignorar: str | None = None) -> str | None:
        """Motivo de bloqueio por calendário: feriado do outro sistema, loja em feriado lá agora, ou outro programado aqui."""
        for d in dias:
            if any(f.get("data") == d and self._feriado_vale(f, l) for f in mvp.get("feriados", [])):
                return f"{d[8:10]}/{d[5:7]} já é feriado no calendário do outro sistema"
        if self.agora().date().isoformat() in dias and (mvp.get("feriado_lojas", {}).get(hid) or {}).get("desativadas"):
            return "loja está em feriado agora no outro sistema"
        for m in ja.get(hid, []):
            if m["id"] != ignorar and self._dias_mp(m) & set(dias):
                return f"já existe {self._rotulo_mp(m)} ({m['nome']}) nesta loja nesse período"
        return None

    async def planejar_meio_periodo(self, data: str, corte: str, escopo: str = "loja",
                                    alvo: str | list | None = None, nome: str = "Meio período",
                                    religar: str = D.RELIGAR_PADRAO, desligar_no_corte: bool = True,
                                    modo: str = "meio_periodo", data_fim: str = "") -> dict:
        if modo == "feriado":
            return await self._planejar_feriado(data, data_fim or data, escopo, alvo, nome, religar, desligar_no_corte)
        dia = date.fromisoformat(data)
        corte, religar = D.hhmm(D.minutos(corte)), D.hhmm(D.minutos(religar))
        D.validar_meio_periodo(dia, corte, religar, self.agora())
        mvp = self._feriados_mvp()
        ja = self._mps_ativos_por_loja()
        itens, bloqueadas = [], []
        lojas = self._lojas_escopo(escopo, alvo)
        sem = asyncio.Semaphore(LOJAS_EM_PARALELO)

        async def ler(l: dict):
            hid = str(l["home_id"])
            motivo = self._bloqueio(l) or self._conflito_dias(l, hid, [data], mvp, ja)
            if motivo:
                return motivo, None
            async with sem:
                try:
                    return None, await self._medir(asyncio.gather(self.gw.automacoes(hid), self.gw.cenas(hid)))
                except Exception as ex:  # noqa: BLE001
                    return f"erro ao ler a Tuya: {_erro(ex)}", None
        lidas = await asyncio.gather(*(ler(l) for l in lojas))
        for l, (motivo, lido) in zip(lojas, lidas):
            hid = str(l["home_id"])
            if motivo:
                bloqueadas.append({"home_id": hid, "loja": l["nome"], "motivo": motivo})
                continue
            auts, cenas = lido
            por_id = {c.get("scene_id") or c.get("id"): c for c in cenas}
            pausar, continuam = [], []
            for a in auts:
                r = D.resumo_automacao(a, por_id)
                vai, porque = D.decidir_meio_periodo(r, dia, corte)
                (pausar if vai else continuam).append({"id": r["id"], "nome": r["nome"], "motivo": porque,
                                                        "horarios": [h["time"] for h in r["horarios"]]})
            off = D.cena_desligar(cenas) if desligar_no_corte else None
            if desligar_no_corte and not off:
                bloqueadas.append({"home_id": hid, "loja": l["nome"], "motivo": "loja sem cena de desligar (T-OFF/OFF)"})
                continue
            if not pausar and not off:
                bloqueadas.append({"home_id": hid, "loja": l["nome"], "motivo": "nenhum acionamento depois do corte"})
                continue
            itens.append({"home_id": hid, "loja": l["nome"], "codigo": l.get("codigo"), "fuso": l.get("fuso"),
                          "pausar": pausar, "continuam": continuam,
                          "cena_off": {"id": off.get("scene_id") or off.get("id"), "nome": off.get("name")} if off else None})
        if not itens:
            raise ValueError("Nenhuma loja a programar. " + "; ".join(f"{b['loja']}: {b['motivo']}" for b in bloqueadas[:8]))
        chamadas = sum(4 if i["pausar"] else 2 for i in itens)
        return self._novo_plano(
            "meio_periodo", f"{nome}: {dia:%d/%m} corte {corte}, religa {religar} em {len(itens)} loja(s)", itens,
            chamadas, {"data": data, "corte": corte, "religar": religar, "nome": nome, "escopo": escopo,
                       "alvo": alvo, "desativa_as": D.horario_desativar(corte), "bloqueadas": bloqueadas,
                       "desligar_no_corte": desligar_no_corte})

    async def _planejar_feriado(self, data: str, data_fim: str, escopo: str, alvo, nome: str, religar: str,
                                desligar: bool) -> dict:
        ini, fim = date.fromisoformat(data), date.fromisoformat(data_fim)
        religar = D.hhmm(D.minutos(religar))
        nome = (nome or "").strip() or "Feriado"
        pausa = D.validar_feriado(ini, fim, religar, self.agora())
        dias = [d.isoformat() for d in D.dias_entre(ini, fim)]
        mvp, ja = self._feriados_mvp(), self._mps_ativos_por_loja()
        itens, bloqueadas = [], []
        lojas = self._lojas_escopo(escopo, alvo)
        sem = asyncio.Semaphore(LOJAS_EM_PARALELO)

        async def ler(l: dict):
            hid = str(l["home_id"])
            motivo = self._bloqueio(l) or self._conflito_dias(l, hid, dias, mvp, ja)
            if motivo:
                return motivo, None
            async with sem:
                try:
                    return None, await self._analisar_loja_mp(hid, ini, None, desligar, dias=D.dias_entre(ini, fim))
                except Exception as ex:  # noqa: BLE001
                    return f"erro ao ler a Tuya: {_erro(ex)}", None
        lidas = await asyncio.gather(*(ler(l) for l in lojas))
        for l, (motivo, an) in zip(lojas, lidas):
            hid = str(l["home_id"])
            if not motivo and desligar and not an["cena_off"]:
                motivo = "loja sem cena de desligar (T-OFF/OFF)"
            if not motivo and not an["pausar"] and not an["cena_off"]:
                motivo = "nenhum acionamento nos dias do feriado"
            if motivo:
                bloqueadas.append({"home_id": hid, "loja": l["nome"], "motivo": motivo})
                continue
            itens.append({"home_id": hid, "loja": l["nome"], "codigo": l.get("codigo"), "fuso": l.get("fuso"), **an})
        if not itens:
            raise ValueError("Nenhuma loja a programar. " + "; ".join(f"{b['loja']}: {b['motivo']}" for b in bloqueadas[:8]))
        periodo = f"{ini:%d/%m}" + (f" a {fim:%d/%m}" if fim != ini else "")
        return self._novo_plano(
            "meio_periodo", f"Feriado {nome}: {periodo}, pausa {pausa}, religa {religar} em {len(itens)} loja(s)", itens,
            sum(4 if i["pausar"] else 2 for i in itens),
            {"modo": "feriado", "data": data, "data_fim": data_fim, "corte": "00:00", "religar": religar, "nome": nome,
             "escopo": escopo, "alvo": alvo, "desativa_as": pausa, "bloqueadas": bloqueadas, "desligar_no_corte": desligar})

    async def _analisar_loja_mp(self, hid: str, dia: date, corte: str | None, desligar_no_corte: bool,
                                dias: list[date] | None = None) -> dict:
        auts, cenas = await self._medir(asyncio.gather(self.gw.automacoes(hid), self.gw.cenas(hid)))
        por_id = {c.get("scene_id") or c.get("id"): c for c in cenas}
        pausar, continuam = [], []
        for a in auts:
            r = D.resumo_automacao(a, por_id)
            vai, porque = D.decidir_feriado(r, dias) if dias else D.decidir_meio_periodo(r, dia, corte)
            (pausar if vai else continuam).append({"id": r["id"], "nome": r["nome"], "motivo": porque,
                                                    "horarios": [h["time"] for h in r["horarios"]]})
        off = D.cena_desligar(cenas) if desligar_no_corte else None
        return {"pausar": pausar, "continuam": continuam,
                "cena_off": {"id": off.get("scene_id") or off.get("id"), "nome": off.get("name")} if off else None}

    def _mp(self, mp_id: str) -> dict:
        mp = next((m for m in self.db.ler("meio_periodo", []) if m["id"] == mp_id), None)
        if not mp:
            raise ValueError("Meio período não encontrado.")
        return mp

    async def planejar_editar_meio_periodo(self, mp_id: str, data: str | None = None, corte: str | None = None,
                                           religar: str | None = None, nome: str | None = None,
                                           desligar_no_corte: bool | None = None, data_fim: str | None = None) -> dict:
        """Muda dia, corte, horário de religar, nome ou o disparo de desligar de um meio período ainda não iniciado.
        As lojas continuam as mesmas (para mudar lojas: cancelar e programar de novo)."""
        mp = self._mp(mp_id)
        if mp.get("modo") == "reativar":
            raise ValueError("Reativação agendada não se edita: cancele e agende de novo.")
        if mp["status"] != "programado":
            raise ValueError(f"Só dá para editar um {self._rotulo_mp(mp)} programado.")
        if mp.get("modo") == "feriado":
            return await self._planejar_editar_feriado(mp, data, data_fim, religar, nome, desligar_no_corte)
        inicio = datetime.combine(date.fromisoformat(mp["data"]), datetime.min.time()) + \
            timedelta(minutes=D.minutos(mp["desativa_as"]))
        if self.agora() >= inicio - timedelta(minutes=2):
            raise ValueError("Este meio período já começou (ou começa em menos de 2 min). Use cancelar.")
        data = data or mp["data"]
        dia = date.fromisoformat(data)
        corte = D.hhmm(D.minutos(corte or mp["corte"]))
        religar = D.hhmm(D.minutos(religar or mp["religar"]))
        nome = (nome or mp["nome"]).strip()
        desl = mp.get("desligar_no_corte", True) if desligar_no_corte is None else desligar_no_corte
        D.validar_meio_periodo(dia, corte, religar, self.agora())
        mvp = self._feriados_mvp()
        outros = {hid: [m for m in v if m["id"] != mp_id] for hid, v in self._mps_ativos_por_loja().items()}
        itens, bloqueadas = [], []
        for hid, info in mp["lojas"].items():
            l = self.loja(hid)
            motivo = self._bloqueio(l)
            if not motivo and data != mp["data"] and any(
                    f.get("data") == data and self._feriado_vale(f, l) for f in mvp.get("feriados", [])):
                motivo = "o novo dia já é feriado completo no calendário de feriados"
            if not motivo:
                motivo = next((f"já existe {self._rotulo_mp(m)} ({m['nome']}) nesta loja nesse dia"
                               for m in outros.get(hid, []) if data in self._dias_mp(m)), None)
            if motivo:
                bloqueadas.append({"home_id": hid, "loja": l["nome"], "motivo": motivo})
                continue
            try:
                an = await self._analisar_loja_mp(hid, dia, corte, desl)
            except Exception as ex:  # noqa: BLE001
                bloqueadas.append({"home_id": hid, "loja": l["nome"], "motivo": f"erro ao ler a Tuya: {_erro(ex)}"})
                continue
            if desl and not an["cena_off"]:
                bloqueadas.append({"home_id": hid, "loja": l["nome"], "motivo": "loja sem cena de desligar (T-OFF/OFF)"})
                continue
            itens.append({"home_id": hid, "loja": l["nome"], "codigo": l.get("codigo"), "fuso": l.get("fuso"), **an})
        if bloqueadas:
            raise ValueError("Não dá para editar em todas as lojas. " + "; ".join(
                f"{b['loja']}: {b['motivo']}" for b in bloqueadas[:8]) + ". Cancele e programe de novo.")
        mudou = [x for x, a, b in (("dia", data, mp["data"]), ("corte", corte, mp["corte"]),
                                   ("religar", religar, mp["religar"]), ("nome", nome, mp["nome"])) if a != b]
        return self._novo_plano(
            "editar_meio_periodo", f"editar {mp['nome']} ({', '.join(mudou) or 'reaplicar'}): {dia:%d/%m} corte {corte}, "
            f"religa {religar} em {len(itens)} loja(s)", itens, sum(6 for _ in itens),
            {"mp_id": mp_id, "data": data, "corte": corte, "religar": religar, "nome": nome,
             "desativa_as": D.horario_desativar(corte), "desligar_no_corte": desl, "bloqueadas": []})

    async def _planejar_editar_feriado(self, mp: dict, data, data_fim, religar, nome, desligar) -> dict:
        inicio = datetime.combine(date.fromisoformat(mp["data"]), datetime.min.time()) + \
            timedelta(minutes=D.minutos(mp["desativa_as"]))
        if self.agora() >= inicio - timedelta(minutes=2):
            raise ValueError("Este feriado já começou (ou começa em menos de 2 min). Use cancelar.")
        data = data or mp["data"]
        data_fim = data_fim or (mp.get("data_fim") if data == mp["data"] else None) or data
        ini, fim = date.fromisoformat(data), date.fromisoformat(data_fim)
        religar = D.hhmm(D.minutos(religar or mp["religar"]))
        nome = (nome or mp["nome"]).strip()
        desl = mp.get("desligar_no_corte", True) if desligar is None else desligar
        pausa = D.validar_feriado(ini, fim, religar, self.agora())
        dias = [d.isoformat() for d in D.dias_entre(ini, fim)]
        mvp, ja = self._feriados_mvp(), self._mps_ativos_por_loja()
        itens, bloqueadas = [], []
        for hid in mp["lojas"]:
            l = self.loja(hid)
            motivo = self._bloqueio(l) or self._conflito_dias(l, hid, dias, mvp, ja, ignorar=mp["id"])
            if not motivo:
                try:
                    an = await self._analisar_loja_mp(hid, ini, None, desl, dias=D.dias_entre(ini, fim))
                except Exception as ex:  # noqa: BLE001
                    motivo = f"erro ao ler a Tuya: {_erro(ex)}"
            if not motivo and desl and not an["cena_off"]:
                motivo = "loja sem cena de desligar (T-OFF/OFF)"
            if motivo:
                bloqueadas.append({"home_id": hid, "loja": l["nome"], "motivo": motivo})
                continue
            itens.append({"home_id": hid, "loja": l["nome"], "codigo": l.get("codigo"), "fuso": l.get("fuso"), **an})
        if bloqueadas:
            raise ValueError("Não dá para editar em todas as lojas. " + "; ".join(
                f"{b['loja']}: {b['motivo']}" for b in bloqueadas[:8]) + ". Cancele e programe de novo.")
        periodo = f"{ini:%d/%m}" + (f" a {fim:%d/%m}" if fim != ini else "")
        return self._novo_plano(
            "editar_meio_periodo", f"editar feriado {nome}: {periodo}, pausa {pausa}, religa {religar} em {len(itens)} loja(s)",
            itens, sum(6 for _ in itens),
            {"mp_id": mp["id"], "modo": "feriado", "data": data, "data_fim": data_fim, "corte": "00:00",
             "religar": religar, "nome": nome, "desativa_as": pausa, "desligar_no_corte": desl, "bloqueadas": []})

    def _mec(self, p: dict, pref: str, tem_ids: bool) -> dict:
        """Nomes, dias e horário das cenas/automações do mecanismo (meio período ou feriado)."""
        ini = date.fromisoformat(p["data"])
        fim = date.fromisoformat(p.get("data_fim") or p["data"])
        if p.get("modo") == "feriado":
            rot = f"{ini:%d/%m}" + (f"-{fim:%d/%m}" if fim != ini else "")
            base, hora = "FERIADO-LOTE", p["desativa_as"]
        else:
            rot, base = f"{ini:%d/%m}", "MEIO-PERIODO"
            hora = D.horario_desativar(p["corte"]) if tem_ids else p["corte"]
        return {"ini": ini, "fim": fim, "hora": hora, "cena": f"{pref}.{base} {rot}", "cena_fim": f"{pref}.{base}-FIM {rot}",
                "auto": f"{pref}.{base} {rot} {hora}", "auto_fim": f"{pref}.{base}-FIM {rot} {p['religar']}"}

    def _validar_exec(self, p: dict) -> None:
        """Revalida na hora de executar. Feriado que começa hoje recalcula o horário da pausa."""
        if p.get("modo") == "feriado":
            p["desativa_as"] = D.validar_feriado(date.fromisoformat(p["data"]), date.fromisoformat(p["data_fim"]),
                                                 p["religar"], self.agora())
        else:
            D.validar_meio_periodo(date.fromisoformat(p["data"]), p["corte"], p["religar"], self.agora())

    def planejar_cancelar_meio_periodo(self, mp_id: str) -> dict:
        mp = next((m for m in self.db.ler("meio_periodo", []) if m["id"] == mp_id), None)
        if not mp or mp["status"] not in ("programado", "em_andamento"):
            raise ValueError("Meio período ou feriado não encontrado, ou já encerrado.")
        itens = [{"home_id": hid, **info} for hid, info in mp["lojas"].items()]
        return self._novo_plano("cancelar_meio_periodo", f"cancelar {self._rotulo_mp(mp)} {mp['nome']} de {mp['data']}", itens,
                                sum(5 + len(i["pausadas"]) for i in itens), {"mp_id": mp_id})

    def listar_meio_periodo(self) -> list[dict]:
        agora = self.agora()
        out = []
        for mp in self.db.ler("meio_periodo", []):
            fim = datetime.combine(date.fromisoformat(mp.get("data_fim") or mp["data"]), datetime.min.time()) + \
                timedelta(minutes=D.minutos(mp["religar"]) + 5)
            out.append({**mp, "precisa_conferir": mp["status"] in ("programado", "em_andamento") and agora >= fim})
        return out

    # ------------------------------------------------------------------ executar
    async def executar(self, plano_id: str, codigo: str) -> dict:
        planos = self.db.ler("planos", {})
        p = planos.get(plano_id)
        if not p:
            raise ValueError("Plano não encontrado.")
        if p["executado"] and not p.get("continua"):
            raise ValueError("Este plano já foi executado.")
        if (codigo or "").strip().upper() != p["codigo"]:
            raise PermissionError("Código de confirmação incorreto.")
        if self.agora().isoformat() > p["expira_em"]:
            raise ValueError("Plano expirado: gere a prévia de novo.")

        def marcar(ps):
            ps[plano_id]["executado"] = True
            return ps
        self.db.atualizar("planos", {}, marcar)
        exec_ = {"automacoes": self._exec_automacoes, "desfazer_automacoes": self._exec_automacoes,
                 "cenas": self._exec_cenas, "desfazer_cenas": self._exec_desfazer_cenas,
                 "meio_periodo": self._exec_meio_periodo, "editar_meio_periodo": self._exec_editar_mp,
                 "agendar_ligar": self._exec_agendar_ligar,
                 "cancelar_meio_periodo": self._exec_cancelar_mp,
                 "trocar_cena": self._exec_trocar_cena, "desfazer_trocar_cena": self._exec_trocar_cena}[p["tipo"]]
        antes = self.gw.chamadas
        try:
            res = await exec_(p)
        finally:
            chamadas = self.gw.chamadas - antes
            self.db.contar_chamadas(chamadas)
        res.update({"plano_id": plano_id, "tipo": p["tipo"], "resumo": p["resumo"], "chamadas": chamadas})
        if res.get("continua"):
            return res
        self.db.historico_add({**{k: res.get(k) for k in ("lote_id", "tipo", "resumo", "ok", "feitos", "pulados",
                                                          "falhas", "chamadas", "abortado")}, **self._quem()})
        return res

    def _salvar_lote(self, p: dict, foto: list[dict]) -> str:
        lote_id = p["id"].replace("P", "L", 1)

        def fn(ls):
            ls[lote_id] = {"id": lote_id, "tipo": p["tipo"], "resumo": p["resumo"], **self._quem(),
                           "quando": self.agora().isoformat(timespec="seconds"), "foto": foto}
            if p.get("lote_origem") and p["lote_origem"] in ls:
                ls[p["lote_origem"]]["desfeito"] = lote_id
            return ls
        self.db.atualizar("lotes", {}, fn)
        return lote_id

    @staticmethod
    def _deve_abortar(falhas: int, feitos: int) -> bool:
        tot = falhas + feitos
        return tot >= 10 and falhas / tot > 0.2

    async def _exec_automacoes(self, p: dict) -> dict:
        foto, falhas, feitos, pulados, abortado = [], [], 0, 0, False
        for hid, itens in _agrupar(p["itens"]).items():
            if abortado:
                falhas += [{"home_id": hid, "nome": i["nome"], "erro": "não executado (lote interrompido)"} for i in itens]
                continue
            l = self.loja(hid)
            if not self._liberada(l):
                falhas += [{"home_id": hid, "nome": i["nome"], "erro": "loja sem liberação"} for i in itens]
                continue
            async with self.db.trava(f"loja:{hid}"):
                try:
                    estado = {(a.get("automation_id") or a.get("id")): bool(a.get("enabled"))
                              for a in await self.gw.automacoes(hid)}
                except Exception as ex:  # noqa: BLE001
                    falhas += [{"home_id": hid, "nome": i["nome"], "erro": _erro(ex)} for i in itens]
                    continue
                mudou = []
                for it in itens:
                    atual = estado.get(it["id"])
                    reg = {"home_id": hid, "loja": it["loja"], "id": it["id"], "nome": it["nome"],
                           "de": atual, "alterado": False}
                    if atual is None:
                        falhas.append({**reg, "erro": "automação não existe mais"})
                        continue
                    if atual == it["para"]:
                        pulados += 1
                        foto.append(reg)
                        continue
                    try:
                        await self.gw.ativar(hid, it["id"], it["para"])
                        reg["alterado"] = True
                        mudou.append(it)
                        feitos += 1
                    except Exception as ex:  # noqa: BLE001
                        falhas.append({**reg, "erro": _erro(ex)})
                    foto.append(reg)
                    if self._deve_abortar(len(falhas), feitos):
                        abortado = True
                        break
                if mudou:  # conferência
                    try:
                        await asyncio.sleep(1)
                        depois = {(a.get("automation_id") or a.get("id")): bool(a.get("enabled"))
                                  for a in await self.gw.automacoes(hid)}
                        for it in mudou:
                            if depois.get(it["id"]) != it["para"]:
                                falhas.append({"home_id": hid, "nome": it["nome"], "erro": "Tuya não confirmou a mudança"})
                    except Exception as ex:  # noqa: BLE001
                        falhas.append({"home_id": hid, "nome": "(conferência)", "erro": _erro(ex)})
                self._atualizar_cache_auts(hid, {it["id"]: it["para"] for it in mudou})
        lote_id = self._salvar_lote(p, foto)
        return {"ok": not falhas, "lote_id": lote_id, "feitos": feitos, "pulados": pulados, "falhas": falhas,
                "abortado": abortado}

    async def _exec_trocar_cena(self, p: dict) -> dict:
        """Por loja: relê, regrava só o que não mudou desde a prévia e confere se cada automação
        continuou ligada/desligada como estava (corrige se a Tuya tiver mudado)."""
        foto, falhas, pulados, feitos = [], [], [], 0
        abortado = False
        for hid, itens in _agrupar(p["itens"]).items():
            if abortado:
                break
            l = self.loja(hid)
            if not self._liberada(l):
                falhas += [{"home_id": hid, "loja": l["nome"], "nome": i["nome"], "erro": "loja sem liberação"} for i in itens]
                continue
            async with self.db.trava(f"loja:{hid}"):
                try:
                    atuais = {(a.get("automation_id") or a.get("id")): a for a in await self.gw.automacoes(hid)}
                except Exception as ex:  # noqa: BLE001
                    falhas += [{"home_id": hid, "loja": l["nome"], "nome": i["nome"], "erro": _erro(ex)} for i in itens]
                    continue
                mudadas = []
                for it in itens:
                    a = atuais.get(it["id"])
                    if a is None:
                        pulados.append({"loja": l["nome"], "nome": it["nome"], "motivo": "a automação não existe mais"})
                        continue
                    if D.assinatura(D.regra_de(a)) != it["esperado"]:
                        pulados.append({"loja": l["nome"], "nome": it["nome"], "motivo": "mudou desde a prévia: gere de novo"})
                        continue
                    try:
                        await self.gw.gravar_automacao(hid, it["id"], D.corpo_automacao(it["nova"]))
                    except Exception as ex:  # noqa: BLE001
                        falhas.append({"home_id": hid, "loja": l["nome"], "nome": it["nome"], "erro": _erro(ex)})
                        if self._deve_abortar(len(falhas), feitos):
                            abortado = True
                            break
                        continue
                    feitos += 1
                    ativa = bool(a.get("enabled"))
                    mudadas.append((it, ativa))
                    foto.append({"home_id": hid, "loja": l["nome"], "id": it["id"], "nome": it["nome"], "alterado": True,
                                 "trocas": it["trocas"], "de_nome": it["de_nome"], "para_nome": it["para_nome"],
                                 "ativa": ativa, "antes": D.regra_de(a), "assinatura_depois": D.assinatura(it["nova"])})
                if mudadas:
                    try:
                        depois = {(a.get("automation_id") or a.get("id")): a for a in await self.gw.automacoes(hid)}
                        for it, ativa in mudadas:
                            d = depois.get(it["id"])
                            if d is not None and bool(d.get("enabled")) != ativa:
                                await self.gw.ativar(hid, it["id"], ativa)
                    except Exception as ex:  # noqa: BLE001
                        falhas.append({"home_id": hid, "loja": l["nome"], "nome": "conferência",
                                       "erro": f"não deu para conferir se continuaram ligadas/desligadas: {_erro(ex)}"})
                    self._atualizar_cache_cenas(hid, {it["id"]: {t["de_nome"]: t["para_nome"] for t in it["trocas"]}
                                                      for it, _ in mudadas})
        lote_id = self._salvar_lote(p, foto)
        falhas += [{"loja": x["loja"], "nome": x["nome"], "erro": f"não trocada: {x['motivo']}"} for x in pulados]
        return {"ok": not falhas, "lote_id": lote_id, "feitos": feitos, "pulados": len(pulados),
                "falhas": falhas, "abortado": abortado}

    def _atualizar_cache_cenas(self, hid: str, trocas: dict[str, tuple]) -> None:
        def fn(inv):
            for a in (inv.get(hid) or {}).get("automacoes") or []:
                if a["id"] in trocas:
                    m = trocas[a["id"]]
                    a["cenas"] = [m.get((c or "").strip(), c) for c in a.get("cenas") or []]
                    a.pop("cenas_ids", None)  # volta na próxima leitura da loja
            return inv
        self.db.atualizar("inventario", {}, fn)

    def _atualizar_cache_auts(self, hid: str, novos: dict[str, bool]) -> None:
        if not novos:
            return

        def fn(inv):
            for a in (inv.get(hid) or {}).get("automacoes") or []:
                if a["id"] in novos:
                    a["ativa"] = novos[a["id"]]
            return inv
        self.db.atualizar("inventario", {}, fn)

    @staticmethod
    def _e_2050(ex: Exception) -> bool:
        return getattr(ex, "code", None) == 2050 or "[2050]" in str(getattr(ex, "message", ex))

    @staticmethod
    def _sem_delays_sobrando(acoes: list[dict]) -> list[dict]:
        """Tira delays no início, no fim e repetidos (a Tuya recusa dois delays seguidos: 2522)."""
        out: list[dict] = []
        for a in acoes:
            if a.get("action_executor") == "delay" and (not out or out[-1].get("action_executor") == "delay"):
                continue
            out.append(a)
        while out and out[-1].get("action_executor") == "delay":
            out.pop()
        return out

    async def _isolar_2050(self, hid: str, cena: dict, novas: list[dict]) -> tuple[list[dict], list[dict], int]:
        """A Tuya recusou a cena inteira (2050: a biblioteca IR de alguma máquina não tem a combinação).
        Testa cada máquina numa cena temporária (DIN-TESTE, nunca disparada, apagada no fim) e devolve
        (ações a gravar, recusadas, total de máquinas). Quem recusou fica com a ação que já tinha na cena."""
        maquinas = [a for a in novas if a.get("action_executor") in ("dpIssue", "irIssueVii") and a.get("entity_id")]
        antigas = {a["entity_id"]: a for a in _normalizar_acoes(cena.get("actions") or [])
                   if a.get("action_executor") in ("dpIssue", "irIssueVii")}
        nomes = {a.get("entity_id"): a.get("entity_name") for a in cena.get("actions") or []}
        neutra = next(({"action_executor": "ruleEnable", "entity_id": a.get("automation_id") or a.get("id"),
                        "executor_property": {}} for a in await self.gw.automacoes(hid) if a.get("enabled")), None)
        if not neutra:
            raise ValueError("loja sem automação ativa para montar a cena de teste")
        tmp = await self.gw.criar_cena(hid, f"DIN-TESTE {(cena.get('name') or '').strip()}", [neutra])
        recusadas = []
        try:
            for a in maquinas:
                try:
                    await self.gw.gravar_cena(hid, tmp, "DIN-TESTE", [a])
                except Exception as ex:  # noqa: BLE001
                    if not self._e_2050(ex):
                        raise
                    recusadas.append({"entity_id": a["entity_id"], "nome": nomes.get(a["entity_id"]) or a["entity_id"],
                                      "pedido": dict(a.get("executor_property") or {}),
                                      "manteve": a["entity_id"] in antigas})
        finally:
            await self._apagar_quieto(self.gw.apagar_cena, hid, tmp)
        fora = {r["entity_id"] for r in recusadas}
        acoes = [antigas[a["entity_id"]] if a.get("entity_id") in fora else a
                 for a in novas if a.get("entity_id") not in fora or a["entity_id"] in antigas]
        return self._sem_delays_sobrando(acoes), recusadas, len(maquinas)

    @staticmethod
    def _txt_pedido(p: dict) -> str:
        partes = [f"{p['T']} °C" if "T" in p else "", f"vento {p['F']}" if "F" in p else ""]
        return " e ".join(x for x in partes if x) or "esse comando"

    async def _exec_cenas(self, p: dict) -> dict:
        foto, falhas, feitos, pulados = [], [], 0, 0
        for hid, itens in _agrupar(p["itens"]).items():
            if not self._liberada(self.loja(hid)):
                falhas += [{"home_id": hid, "nome": i["nome"], "erro": "loja sem liberação"} for i in itens]
                continue
            async with self.db.trava(f"loja:{hid}"):
                try:
                    por_id = {c.get("scene_id") or c.get("id"): c for c in await self.gw.cenas(hid)}
                except Exception as ex:  # noqa: BLE001
                    falhas += [{"home_id": hid, "nome": i["nome"], "erro": _erro(ex)} for i in itens]
                    continue
                gravadas, parciais = [], {}
                for it in itens:
                    c = por_id.get(it["id"])
                    if not c:
                        falhas.append({"home_id": hid, "nome": it["nome"], "erro": "cena não existe mais"})
                        continue
                    r = D.reescrever_cena(c, por_id, p.get("temperatura"), p.get("vento"))
                    if not r["editavel"] or not r["mudancas"]:
                        pulados += 1
                        continue
                    reg = {"home_id": hid, "loja": it["loja"], "id": it["id"], "nome": c.get("name"),
                           "acoes": c.get("actions"), "alterado": False}
                    if r["vento_cena"]:
                        v = por_id.get(r["vento_cena"]["id"]) or {}
                        reg["vento"] = {"id": r["vento_cena"]["id"], "nome": v.get("name"), "acoes": v.get("actions")}
                    try:
                        if r["vento_cena"]:
                            vc = r["vento_cena"]
                            await self.gw.gravar_cena(hid, vc["id"], vc["nome"], vc["acoes"])
                        await self.gw.gravar_cena(hid, it["id"], c.get("name"), r["principal"])
                        reg["alterado"] = True
                        feitos += 1
                        gravadas.append(it["id"])
                    except Exception as ex:  # noqa: BLE001
                        reg["alterado"] = bool(r["vento_cena"])  # a ·vento pode ter sido gravada
                        erro = _erro(ex)
                        if self._e_2050(ex):
                            try:
                                acoes, rec, total = await self._isolar_2050(hid, c, r["principal"])
                                if not rec:
                                    erro = "a Tuya recusou o conjunto (2050), mas cada máquina sozinha aceitou"
                                elif len(rec) == total:
                                    erro = f"nenhuma máquina aceita {self._txt_pedido(rec[0]['pedido'])} (2050)"
                                else:
                                    await self.gw.gravar_cena(hid, it["id"], c.get("name"), acoes)
                                    reg["alterado"] = True
                                    feitos += 1
                                    gravadas.append(it["id"])
                                    parciais[it["id"]] = {x["entity_id"] for x in rec}
                                    erro = (f"{', '.join(x['nome'] for x in rec)} não aceita(m) "
                                            f"{self._txt_pedido(rec[0]['pedido'])} (2050) e ficou(aram) como estava(m); "
                                            f"as outras {total - len(rec)} máquina(s) foram gravadas")
                            except Exception as ex2:  # noqa: BLE001
                                erro = f"{erro}; não deu para isolar a máquina: {_erro(ex2)}"
                        falhas.append({"home_id": hid, "loja": it["loja"], "nome": c.get("name"), "erro": erro})
                    foto.append(reg)
                if gravadas and p.get("temperatura") is not None:  # conferência: a Tuya descarta prop silenciosamente
                    try:
                        depois = {c.get("scene_id") or c.get("id"): c for c in await self.gw.cenas(hid)}
                        alvo = str(p["temperatura"])
                        for sid in gravadas:
                            ts = [(a.get("executor_property") or {}).get("T") for a in depois.get(sid, {}).get("actions") or []
                                  if a.get("entity_id") not in parciais.get(sid, set())]
                            if any(t is not None and str(t) != alvo for t in ts):
                                falhas.append({"home_id": hid, "nome": depois[sid].get("name"),
                                               "erro": "Tuya gravou outro valor de temperatura"})
                    except Exception as ex:  # noqa: BLE001
                        falhas.append({"home_id": hid, "nome": "(conferência)", "erro": _erro(ex)})
        lote_id = self._salvar_lote(p, foto)
        return {"ok": not falhas, "lote_id": lote_id, "feitos": feitos, "pulados": pulados, "falhas": falhas}

    async def _exec_desfazer_cenas(self, p: dict) -> dict:
        foto, falhas, feitos = [], [], 0
        for hid, itens in _agrupar(p["itens"]).items():
            async with self.db.trava(f"loja:{hid}"):
                for it in itens:
                    try:
                        if it.get("vento"):
                            v = it["vento"]
                            await self.gw.gravar_cena(hid, v["id"], v["nome"], _normalizar_acoes(v["acoes"]))
                        await self.gw.gravar_cena(hid, it["id"], it["nome"], _normalizar_acoes(it["acoes"]))
                        feitos += 1
                    except Exception as ex:  # noqa: BLE001
                        falhas.append({"home_id": hid, "nome": it["nome"], "erro": _erro(ex)})
        lote_id = self._salvar_lote(p, foto)
        return {"ok": not falhas, "lote_id": lote_id, "feitos": feitos, "pulados": 0, "falhas": falhas}

    async def _exec_meio_periodo(self, p: dict) -> dict:
        """Cliente grande (ex.: 54 lojas) não cabe em 60 s: faz o que der em ORCAMENTO_S, grava o registro e
        devolve continua=True; a tela chama executar de novo com o mesmo plano até terminar."""
        retomada = bool(p.get("mp_parcial"))
        if not retomada:
            self._validar_exec(p)
        feitas = set(p.get("feitas") or [])
        lojas_ok, falhas, sobra = {}, list(p.get("falhas_parciais") or []), []
        sem = asyncio.Semaphore(LOJAS_EM_PARALELO)
        t0 = time.monotonic()

        async def uma(it: dict) -> None:
          async with sem:
            hid = it["home_id"]
            if time.monotonic() - t0 > ORCAMENTO_S:
                sobra.append(hid)
                return
            l = self.loja(hid)
            if not self._liberada(l):
                falhas.append({"home_id": hid, "nome": it["loja"], "erro": "loja sem liberação"})
                return
            pref, fuso = self._pref(l), l.get("fuso") or "America/Recife"
            ids = [a["id"] for a in it["pausar"]]
            criados: list[tuple[str, str]] = []
            async with self.db.trava(f"loja:{hid}"):
                try:
                    reg = {"pausadas": ids, "nomes": [a["nome"] for a in it["pausar"]], "loja": it["loja"],
                           "cena_id": None, "auto_id": None, "cena_fim_id": None, "auto_fim_id": None}
                    m = self._mec(p, pref, bool(ids))
                    if ids:  # 1) a Tuya já sabe religar ANTES de existir qualquer desativação
                        reg["cena_fim_id"] = await self.gw.criar_cena(hid, m["cena_fim"], D.regras("ruleEnable", ids))
                        criados.append(("cena", reg["cena_fim_id"]))
                        reg["auto_fim_id"] = await self.gw.criar_automacao(hid, D.automacao_uso_unico(
                            m["auto_fim"], m["fim"], p["religar"], fuso, reg["cena_fim_id"]))
                        criados.append(("auto", reg["auto_fim_id"]))
                    off = (it.get("cena_off") or {}).get("id")
                    reg["cena_id"] = await self.gw.criar_cena(hid, m["cena"], D.acoes_corte(ids, off))
                    criados.append(("cena", reg["cena_id"]))
                    reg["auto_id"] = await self.gw.criar_automacao(hid, D.automacao_uso_unico(
                        m["auto"], m["ini"], m["hora"], fuso, reg["cena_id"]))
                    criados.append(("auto", reg["auto_id"]))
                    lojas_ok[hid] = reg
                except Exception as ex:  # noqa: BLE001  -> desfaz o que foi criado nesta loja
                    falhas.append({"home_id": hid, "nome": it["loja"], "erro": _erro(ex)})
                    for tipo, oid in reversed(criados):
                        try:
                            await (self.gw.apagar_automacao(hid, oid) if tipo == "auto" else self.gw.apagar_cena(hid, oid))
                        except Exception:  # noqa: BLE001
                            pass

        await asyncio.gather(*(uma(it) for it in p["itens"] if it["home_id"] not in feitas))
        mp_id = p.get("mp_parcial")
        if lojas_ok and mp_id:
            def junta(ms):
                for m in ms:
                    if m["id"] == mp_id:
                        m["lojas"] = {**m["lojas"], **lojas_ok}
                return ms
            self.db.atualizar("meio_periodo", [], junta)
        elif lojas_ok:
            feriado = p.get("modo") == "feriado"
            mp_id = f"{'FE' if feriado else 'MP'}{self.agora():%Y%m%d%H%M%S}"
            mp = {"id": mp_id, "modo": p.get("modo", "meio_periodo"), "nome": p["nome"], "data": p["data"],
                  "data_fim": p.get("data_fim") or p["data"], "corte": p["corte"], "religar": p["religar"],
                  "desativa_as": p["desativa_as"], "escopo": p["escopo"], "alvo": p["alvo"], "status": "programado",
                  "desligar_no_corte": p.get("desligar_no_corte", True),
                  "criado_em": self.agora().isoformat(timespec="seconds"), "lojas": lojas_ok,
                  "criado_por": self.usuario, "criado_por_nome": self.usuario_nome}
            self.db.atualizar("meio_periodo", [], lambda ms: [mp, *ms][:200])
        feitas |= set(lojas_ok)
        if sobra:
            def guarda(ps):
                ps[p["id"]].update({"continua": True, "mp_parcial": mp_id, "feitas": sorted(feitas),
                                    "falhas_parciais": falhas, "desativa_as": p["desativa_as"]})
                return ps
            self.db.atualizar("planos", {}, guarda)
            return {"ok": True, "continua": True, "mp_id": mp_id, "feitos": len(feitas), "faltam": len(sobra),
                    "total": len(p["itens"]), "pulados": 0, "falhas": falhas}
        if retomada:
            def fecha(ps):
                ps[p["id"]]["continua"] = False
                return ps
            self.db.atualizar("planos", {}, fecha)
        lote_id = self._salvar_lote(p, [])
        return {"ok": not falhas, "lote_id": lote_id, "mp_id": mp_id, "feitos": len(feitas), "pulados": 0,
                "falhas": falhas}

    async def _exec_editar_mp(self, p: dict) -> dict:
        """Regrava as cenas do mecanismo (PUT) e troca as duas automações de uso único pelo novo horário.
        Ordem segura: a religação nova fica pronta antes do novo corte."""
        mp = self._mp(p["mp_id"])
        if mp["status"] != "programado":
            raise ValueError(f"{self._rotulo_mp(mp).capitalize()} não está mais programado.")
        self._validar_exec(p)
        novas, falhas = {}, []
        for it in p["itens"]:
            hid = it["home_id"]
            l = self.loja(hid)
            pref, fuso = self._pref(l), l.get("fuso") or "America/Recife"
            info = dict(mp["lojas"][hid])
            ids = [a["id"] for a in it["pausar"]]
            async with self.db.trava(f"loja:{hid}"):
                try:
                    m = self._mec(p, pref, bool(ids))
                    if ids:
                        if info.get("cena_fim_id"):
                            await self.gw.gravar_cena(hid, info["cena_fim_id"], m["cena_fim"], D.regras("ruleEnable", ids))
                        else:
                            info["cena_fim_id"] = await self.gw.criar_cena(hid, m["cena_fim"], D.regras("ruleEnable", ids))
                        novo_fim = await self.gw.criar_automacao(hid, D.automacao_uso_unico(
                            m["auto_fim"], m["fim"], p["religar"], fuso, info["cena_fim_id"]))
                        if info.get("auto_fim_id"):
                            await self._apagar_quieto(self.gw.apagar_automacao, hid, info["auto_fim_id"])
                        info["auto_fim_id"] = novo_fim
                    else:  # nada a pausar no novo horário: remove a religação
                        for chave, fn in (("auto_fim_id", self.gw.apagar_automacao), ("cena_fim_id", self.gw.apagar_cena)):
                            if info.get(chave):
                                await self._apagar_quieto(fn, hid, info[chave])
                                info[chave] = None
                    off = (it.get("cena_off") or {}).get("id")
                    await self.gw.gravar_cena(hid, info["cena_id"], m["cena"], D.acoes_corte(ids, off))
                    novo = await self.gw.criar_automacao(hid, D.automacao_uso_unico(
                        m["auto"], m["ini"], m["hora"], fuso, info["cena_id"]))
                    await self._apagar_quieto(self.gw.apagar_automacao, hid, info["auto_id"])
                    info["auto_id"] = novo
                    info.update(pausadas=ids, nomes=[a["nome"] for a in it["pausar"]])
                except Exception as ex:  # noqa: BLE001
                    falhas.append({"home_id": hid, "nome": it["loja"], "erro": _erro(ex)})
                novas[hid] = info  # guarda o que existe de fato na Tuya, mesmo em falha parcial

        def fn(ms):
            for m in ms:
                if m["id"] == mp["id"]:
                    m["lojas"].update(novas)
                    m.update({k: p[k] for k in ("data", "corte", "religar", "nome", "desativa_as", "desligar_no_corte")})
                    m["data_fim"] = p.get("data_fim") or p["data"]
                    m["editado_em"] = self.agora().isoformat(timespec="seconds")
                    m["editado_por"], m["editado_por_nome"] = self.usuario, self.usuario_nome
            return ms
        self.db.atualizar("meio_periodo", [], fn)
        lote_id = self._salvar_lote(p, [])
        return {"ok": not falhas, "lote_id": lote_id, "mp_id": mp["id"], "feitos": len(novas) - len(falhas),
                "pulados": 0, "falhas": falhas}

    async def _apagar_quieto(self, fn, hid: str, oid: str) -> None:
        try:
            await fn(hid, oid)
        except Exception:  # noqa: BLE001  (já apagado no app)
            pass

    async def _limpar_mp_loja(self, hid: str, info: dict, reativar: bool) -> list[str]:
        """Reativa o que ficou desativado (se pedido) e apaga cenas/automações do mecanismo. Devolve pendências."""
        pend = []
        if reativar and info["pausadas"]:
            estado = {(a.get("automation_id") or a.get("id")): bool(a.get("enabled"))
                      for a in await self.gw.automacoes(hid)}
            for aid in info["pausadas"]:
                if aid in estado and not estado[aid]:
                    try:
                        await self.gw.ativar(hid, aid, True)
                    except Exception as ex:  # noqa: BLE001
                        pend.append(f"reativar {aid}: {_erro(ex)}")
        if pend:
            return pend  # mantém o mecanismo da Tuya enquanto algo não foi reativado
        for chave, apagar in (("auto_id", self.gw.apagar_automacao), ("auto_fim_id", self.gw.apagar_automacao),
                              ("cena_id", self.gw.apagar_cena), ("cena_fim_id", self.gw.apagar_cena)):
            if info.get(chave):
                try:
                    await apagar(hid, info[chave])
                except Exception:  # noqa: BLE001  (já apagado no app: tudo bem)
                    pass
        return pend

    def _mp_status(self, mp_id: str, status: str, pendencias: dict) -> None:
        def fn(ms):
            for m in ms:
                if m["id"] == mp_id:
                    m["status"] = status
                    m["pendencias"] = pendencias
                    m["encerrado_em"] = self.agora().isoformat(timespec="seconds")
                    m["encerrado_por"], m["encerrado_por_nome"] = self.usuario, self.usuario_nome
            return ms
        self.db.atualizar("meio_periodo", [], fn)

    async def _exec_cancelar_mp(self, p: dict) -> dict:
        mp = next(m for m in self.db.ler("meio_periodo", []) if m["id"] == p["mp_id"])
        desat = datetime.combine(date.fromisoformat(mp["data"]), datetime.min.time()) + \
            timedelta(minutes=D.minutos(mp["desativa_as"]))
        ja_desativou = self.agora() >= desat - timedelta(minutes=1)
        pend, falhas = {}, []
        for hid, info in mp["lojas"].items():
            async with self.db.trava(f"loja:{hid}"):
                try:
                    r = await self._limpar_mp_loja(hid, info, reativar=ja_desativou)
                except Exception as ex:  # noqa: BLE001
                    r = [_erro(ex)]
                if r:
                    pend[hid] = r
                    falhas.append({"home_id": hid, "nome": info["loja"], "erro": "; ".join(r)})
        self._mp_status(mp["id"], "cancelado" if not pend else "em_andamento", pend)
        lote_id = self._salvar_lote(p, [])
        return {"ok": not falhas, "lote_id": lote_id, "feitos": len(mp["lojas"]) - len(pend), "pulados": 0,
                "falhas": falhas}

    async def conferir_meio_periodo(self) -> dict:
        """Para cada meio período cujo horário de religar já passou: confere se a Tuya religou tudo,
        religa o que faltou e apaga as cenas/automações de uso único. Só repara; nunca desativa nada."""
        feitos = []
        for mp in self.listar_meio_periodo():
            if not mp["precisa_conferir"]:
                continue
            pend = {}
            antes = self.gw.chamadas
            for hid, info in mp["lojas"].items():
                async with self.db.trava(f"loja:{hid}"):
                    try:
                        r = await self._limpar_mp_loja(hid, info, reativar=True)
                    except Exception as ex:  # noqa: BLE001
                        r = [_erro(ex)]
                    if r:
                        pend[hid] = r
            self.db.contar_chamadas(self.gw.chamadas - antes)
            self._mp_status(mp["id"], "concluido" if not pend else "em_andamento", pend)
            feitos.append({"id": mp["id"], "nome": mp["nome"], "ok": not pend, "pendencias": pend})
            self.db.historico_add({"tipo": "conferir_meio_periodo", "resumo": f"conferência {mp['nome']} {mp['data']}",
                                   "ok": not pend, "chamadas": self.gw.chamadas - antes, **self._quem()})
        return {"conferidos": feitos}

    # ------------------------------------------------------------------ consulta
    def status(self) -> dict:
        lojas = self.lojas()
        cham = self.db.ler("chamadas", {})
        return {"banco": self.db.tipo, "usuario": self.usuario, "lojas": len(lojas), "liberadas": [l["nome"] for l in lojas if self._liberada(l)],
                "chamadas_mes": cham.get(self.agora().strftime("%Y-%m"), 0),
                "custo_mes_usd": round(cham.get(self.agora().strftime("%Y-%m"), 0) * 3.71 / 1_000_000, 4),
                "max_chamadas_lote": self.cfg.max_chamadas_lote,
                "inventario_em": max((v.get("atualizado_em") or "" for v in self.db.ler("inventario", {}).values()),
                                     default=None)}

    def historico(self, limite: int = 50) -> list[dict]:
        return self.db.ler("historico", [])[:limite]

    def _quem(self) -> dict:
        """Quem fez a alteração: vai para histórico, lotes e meio período."""
        return {"usuario": self.usuario, "usuario_nome": self.usuario_nome}

    def lotes(self, limite: int = 30) -> list[dict]:
        ls = sorted(self.db.ler("lotes", {}).values(), key=lambda x: x["quando"], reverse=True)[:limite]
        return [{k: l.get(k) for k in ("id", "tipo", "resumo", "quando", "desfeito", "usuario", "usuario_nome")} |
                {"alterados": sum(1 for f in l["foto"] if f.get("alterado")),
                 "pode_desfazer": l["tipo"] in ("automacoes", "cenas", "trocar_cena") and not l.get("desfeito")
                 and any(f.get("alterado") for f in l["foto"])} for l in ls]

"""Regras de domínio puras (sem I/O): classificação, Meio Período e reescrita de cenas padrão."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

DESLIG_RE = re.compile(r"T-OFF|\bOFF\b|VARREDURA|FECHAMENTO|DESLIG", re.I)
VAZAMENTO_RE = re.compile(r"VAZAMENTO", re.I)
SISTEMA_RE = re.compile(r"FERIADO|MEIO-PERIODO|REATIVAR|DIN-|AGENDA|·vento", re.I)
VENTO_RE = re.compile(r"·vento|\bvento\b", re.I)
PERFIS = ("T-HIGH", "T-MEDIUM", "T-LOW", "T-FREEZER")
PROPS_AC = {"T", "F", "M", "Power", "PowerOff"}
FOLGA_DESATIVAR_MIN = 2  # desativa 2 min antes do corte: evita corrida com acionamento no mesmo minuto
RELIGAR_PADRAO = "23:50"


def minutos(hhmm: str) -> int:
    h, m = str(hhmm).strip().split(":")
    return int(h) * 60 + int(m)


def hhmm(total: int) -> str:
    total %= 24 * 60
    return f"{total // 60:02d}:{total % 60:02d}"


def idx_loops(d: date) -> int:
    """Posição na máscara loops da Tuya (0 = domingo)."""
    return (d.weekday() + 1) % 7


# ------------------------------------------------------------------ classificação
def horarios(aut: dict) -> list[dict]:
    """Gatilhos de horário: [{time, loops, date}]."""
    out = []
    for c in aut.get("conditions") or []:
        disp = c.get("display") or {}
        if (c.get("entity_type") == 6 or c.get("entity_id") == "timer") and disp.get("time"):
            out.append({"time": disp["time"], "loops": disp.get("loops") or "0000000", "date": disp.get("date")})
    return out


def janelas(aut: dict) -> list[dict]:
    out = []
    for p in aut.get("preconditions") or []:
        if p.get("cond_type") == "timeCheck":
            d = p.get("display") or {}
            out.append({"start": d.get("start", "00:00"), "end": d.get("end", "23:59"),
                        "loops": d.get("loops") or "1111111"})
    return out


def classificar(aut: dict, cenas_por_id: dict[str, dict]) -> str:
    """acionamento | desligamento | vazamento | sistema."""
    nome = aut.get("name") or aut.get("nome") or ""
    acoes = aut.get("actions") or []
    if SISTEMA_RE.search(nome) or (acoes and all(a.get("action_executor") in ("ruleEnable", "ruleDisable")
                                                  for a in acoes)):
        return "sistema"
    if VAZAMENTO_RE.search(nome):
        return "vazamento"
    if DESLIG_RE.search(nome):
        return "desligamento"
    alvos = [cenas_por_id.get(a.get("entity_id")) for a in acoes if a.get("action_executor") == "ruleTrigger"]
    if alvos and all(c and DESLIG_RE.search(c.get("name") or "") for c in alvos):
        return "desligamento"
    if acoes and all(_acao_desliga(a) for a in acoes):
        return "desligamento"
    return "acionamento"


def _acao_desliga(a: dict) -> bool:
    p = a.get("executor_property") or {}
    if a.get("action_executor") in ("dpIssue", "irIssueVii"):
        k = str(p.get("key") or p.get("keyId") or "")
        return "PowerOff" in p or str(p.get("Power", "")) == "0" or k in ("power_off", "PowerOff")
    return a.get("action_executor") == "delay"


def gatilho(aut: dict) -> str:
    if horarios(aut):
        return "horario"
    if any(c.get("entity_type") == 1 for c in aut.get("conditions") or []):
        return "sensor"
    return "outro"


def resumo_automacao(aut: dict, cenas_por_id: dict[str, dict]) -> dict:
    return {
        "id": aut.get("automation_id") or aut.get("id"),
        "nome": (aut.get("name") or "").strip(),
        "ativa": bool(aut.get("enabled")),
        "tipo": classificar(aut, cenas_por_id),
        "gatilho": gatilho(aut),
        "horarios": horarios(aut),
        "janelas": janelas(aut),
        "cenas": [cenas_por_id.get(a.get("entity_id"), {}).get("name") for a in aut.get("actions") or []
                  if a.get("action_executor") == "ruleTrigger"],
        "cenas_ids": [a.get("entity_id") for a in aut.get("actions") or [] if a.get("action_executor") == "ruleTrigger"],
    }


# ------------------------------------------------------------------ Meio Período
def _vale_no_dia(h: dict, dia: date) -> bool:
    """Horário que se repete vale pelos dias da semana (loops): a Tuya grava em display.date o texto "null"
    ou a data de criação, que não restringe nada. Só o de uso único (loops "0000000") vale pela data."""
    loops = str(h.get("loops") or "0000000")
    if len(loops) == 7 and "1" in loops:
        return loops[idx_loops(dia)] == "1"
    data = str(h.get("date") or "").strip()
    return bool(re.fullmatch(r"\d{8}", data)) and data == dia.strftime("%Y%m%d")


def decidir_meio_periodo(a: dict, dia: date, corte: str) -> tuple[bool, str]:
    """a = resumo_automacao(). Diz se o acionamento deve ser pausado a partir do corte e por quê."""
    if a["tipo"] != "acionamento":
        return False, {"desligamento": "desligamento/varredura: continua ativa",
                       "vazamento": "vazamento: continua ativa",
                       "sistema": "automação do sistema: não mexe"}[a["tipo"]]
    if not a["ativa"]:
        return False, "já está desativada: não mexe"
    c = minutos(corte)
    if a["horarios"]:
        do_dia = [h for h in a["horarios"] if _vale_no_dia(h, dia)]
        if not do_dia:
            return False, "não roda neste dia da semana"
        depois = sorted(h["time"] for h in do_dia if minutos(h["time"]) >= c)
        if depois:
            return True, f"horário(s) {', '.join(depois)} depois do corte"
        return False, f"roda antes do corte ({', '.join(sorted(h['time'] for h in do_dia))})"
    js = [j for j in a["janelas"] if len(j["loops"]) == 7 and j["loops"][idx_loops(dia)] == "1"]
    if a["janelas"] and not js:
        return False, "faixa de horário não vale neste dia"
    if not js:
        return True, "acionamento por sensor sem faixa de horário"
    for j in js:
        ini, fim = minutos(j["start"]), minutos(j["end"])
        if fim < ini or fim >= c:  # cruza a meia-noite ou termina depois do corte
            return True, f"faixa {j['start']}–{j['end']} passa do corte"
    return False, "faixa de horário termina antes do corte"


def horario_desativar(corte: str) -> str:
    return hhmm(minutos(corte) - FOLGA_DESATIVAR_MIN)


def validar_meio_periodo(dia: date, corte: str, religar: str, agora: datetime) -> None:
    if minutos(religar) <= minutos(corte):
        raise ValueError("O horário de religar precisa ser depois do corte.")
    if minutos(corte) < FOLGA_DESATIVAR_MIN:
        raise ValueError("Corte muito cedo.")
    quando = datetime.combine(dia, datetime.min.time()) + timedelta(minutes=minutos(corte) - FOLGA_DESATIVAR_MIN)
    if quando <= agora + timedelta(minutes=2):
        raise ValueError(f"O corte precisa ser pelo menos {FOLGA_DESATIVAR_MIN + 2} minutos no futuro.")


# ------------------------------------------------------------------ Feriado (dia inteiro, um ou mais dias)
MAX_DIAS_FERIADO = 7
FOLGA_FERIADO_HOJE_MIN = 3  # feriado que começa hoje: pausa daqui a 3 min


def dias_entre(ini: date, fim: date) -> list[date]:
    return [ini + timedelta(days=i) for i in range((fim - ini).days + 1)]


def decidir_feriado(a: dict, dias: list[date]) -> tuple[bool, str]:
    """Pausa todo acionamento ativo que rodaria em algum dos dias do feriado."""
    if a["tipo"] != "acionamento" or not a["ativa"]:
        return decidir_meio_periodo(a, dias[0], "00:00")
    if a["horarios"]:
        for d in dias:
            do_dia = sorted(h["time"] for h in a["horarios"] if _vale_no_dia(h, d))
            if do_dia:
                return True, f"roda {', '.join(do_dia)} em {d:%d/%m}"
        return False, "não roda nos dias do feriado"
    if not a["janelas"]:
        return True, "acionamento por sensor sem faixa de horário"
    for d in dias:
        if any(len(j["loops"]) == 7 and j["loops"][idx_loops(d)] == "1" for j in a["janelas"]):
            return True, f"faixa de horário vale em {d:%d/%m}"
    return False, "faixa de horário não vale nos dias do feriado"


def validar_feriado(ini: date, fim: date, religar: str, agora: datetime) -> str:
    """Valida e devolve o horário em que a Tuya pausa os acionamentos no primeiro dia."""
    if fim < ini:
        raise ValueError("A data final precisa ser igual ou depois da inicial.")
    if (fim - ini).days + 1 > MAX_DIAS_FERIADO:
        raise ValueError(f"Feriado de no máximo {MAX_DIAS_FERIADO} dias seguidos.")
    if ini < agora.date():
        raise ValueError("A data inicial já passou.")
    if ini > agora.date():
        pausa = "00:00"
    else:
        m = agora.hour * 60 + agora.minute + FOLGA_FERIADO_HOJE_MIN + 1
        if m >= 24 * 60 - 2:
            raise ValueError("Tarde demais para começar hoje: programe a partir de amanhã.")
        pausa = hhmm(m)
    fim_dt = datetime.combine(fim, datetime.min.time()) + timedelta(minutes=minutos(religar))
    inicio_dt = datetime.combine(ini, datetime.min.time()) + timedelta(minutes=minutos(pausa))
    if fim_dt <= inicio_dt + timedelta(minutes=10):
        raise ValueError("O horário de religar precisa ser depois do início do feriado.")
    return pausa


# ------------------------------------------------------------------ Trocar a cena de uma automação
ACOES_REGRAVAVEIS = ("ruleTrigger", "delay", "ruleEnable", "ruleDisable")
CAMPOS_REGRA = ("name", "match_type", "conditions", "preconditions", "actions", "condition_rule", "background")


def regra_de(aut: dict) -> dict:
    """Só os campos que vão no PUT, como a Tuya devolveu (comparação e foto do desfazer)."""
    return {k: aut[k] for k in CAMPOS_REGRA if aut.get(k) not in (None, "", [])}


def assinatura(regra: dict) -> str:
    """Identidade da regra para saber se mudou desde a prévia, ignorando o que a Tuya reformata
    (data de criação dos horários que se repetem, propriedades vazias, fundo)."""
    import json as _json
    conds = []
    for c in regra.get("conditions") or []:
        d = dict(c.get("display") or {})
        if (d.get("loops") or "0000000") != "0000000":
            d.pop("date", None)
        conds.append([c.get("entity_type"), c.get("entity_id"), sorted(d.items())])
    acoes = [[a.get("action_executor"), a.get("entity_id"),
              sorted((a.get("executor_property") or {}).items()) if a.get("action_executor") == "delay" else []]
             for a in regra.get("actions") or []]
    pre = [[p.get("cond_type"), sorted((p.get("display") or {}).items())] for p in regra.get("preconditions") or []]
    return _json.dumps([(regra.get("name") or "").strip(), regra.get("match_type") or 1, conds, acoes, pre],
                       ensure_ascii=False, default=str)


def corpo_automacao(regra: dict) -> dict:
    """Corpo completo do PUT a partir da regra lida. Nada é reinterpretado: horários, dias, fuso,
    período de validade e demais ações seguem exatamente como vieram."""
    acoes = []
    for a in regra.get("actions") or []:
        a = dict(a)
        if a.get("action_executor") in ("ruleTrigger", "ruleEnable", "ruleDisable") and "executor_property" not in a:
            a["executor_property"] = {}
        acoes.append(a)
    corpo = {k: v for k, v in regra.items() if k != "actions"}
    corpo["actions"] = acoes
    corpo.setdefault("match_type", 1)
    return corpo


def trocar_cena_na_regra(regra: dict, de: str | dict, para: str | None = None) -> dict:
    """Troca a(s) cena(s) disparada(s). de pode ser um id (com para) ou um mapa {id_de: id_para}."""
    mapa = de if isinstance(de, dict) else {de: para}
    nova = dict(regra)
    nova["actions"] = [({**a, "entity_id": mapa[a.get("entity_id")]}
                        if a.get("action_executor") == "ruleTrigger" and a.get("entity_id") in mapa else a)
                       for a in regra.get("actions") or []]
    return nova


def motivo_nao_trocar(aut: dict, de, para: str | None, cenas_por_id: dict[str, dict]) -> str | None:
    """Motivo para não trocar (ou None). aut = automação crua da Tuya. de/para: ids, ou de = mapa {id_de: id_para}."""
    if isinstance(de, dict):
        if not de:
            return "nenhuma cena a trocar"
        for d_, p_ in de.items():
            m = motivo_nao_trocar(aut, d_, p_, cenas_por_id)
            if m and not m.startswith("a troca transformaria"):
                return m
        antes = classificar(aut, cenas_por_id)
        depois = classificar({**aut, "actions": trocar_cena_na_regra(aut, de)["actions"]}, cenas_por_id)
        return f"a troca transformaria {antes} em {depois}" if antes != depois else None
    if classificar(aut, cenas_por_id) == "sistema":
        return "automação do sistema (feriado/meio período): não mexe"
    acoes = aut.get("actions") or []
    if any(a.get("action_executor") not in ACOES_REGRAVAVEIS for a in acoes):
        return "tem ação direta em máquina: troque pelo app da Tuya"
    if not de or not any(a.get("action_executor") == "ruleTrigger" and a.get("entity_id") == de for a in acoes):
        return "não dispara a cena de origem"
    if not para or para not in cenas_por_id:
        return "a cena de destino não existe nesta loja"
    if de == para:
        return "já dispara essa cena"
    if SISTEMA_RE.search(cenas_por_id[para].get("name") or ""):
        return "a cena de destino é do sistema"
    antes = classificar(aut, cenas_por_id)
    depois = classificar({**aut, "actions": trocar_cena_na_regra(aut, de, para)["actions"]}, cenas_por_id)
    if antes != depois:
        return f"a troca transformaria {antes} em {depois}"
    return None


def regras(executor: str, ids: list[str]) -> list[dict]:
    return [{"action_executor": executor, "entity_id": i, "executor_property": {}} for i in ids]


def acao_cena(sid: str) -> dict:
    return {"action_executor": "ruleTrigger", "entity_id": sid, "executor_property": {}}


def delay(minutos_: int) -> dict:
    return {"action_executor": "delay", "entity_id": "delay",
            "executor_property": {"hours": "0", "minutes": str(minutos_), "seconds": "0"}}


def acoes_corte(ids: list[str], cena_off: str | None) -> list[dict]:
    """Desativa os acionamentos e, depois da folga, dispara a cena de desligar. Um só delay (regra 2522)."""
    acoes = regras("ruleDisable", ids)
    if cena_off:
        if acoes:
            acoes.append(delay(FOLGA_DESATIVAR_MIN))
        acoes.append(acao_cena(cena_off))
    return acoes


def automacao_uso_unico(nome: str, dia: date, hora: str, fuso: str, cena_id: str) -> dict:
    return {"name": nome, "match_type": 1,
            "conditions": [{"entity_type": 6, "entity_id": "timer", "order_num": 1,
                            "display": {"date": dia.strftime("%Y%m%d"), "loops": "0000000",
                                        "time": hora, "timezone_id": fuso}}],
            "actions": [acao_cena(cena_id)]}


def cena_desligar(cenas: list[dict]) -> dict | None:
    """T-OFF > OFF > FECHAMENTO, ignorando cenas do sistema e preferindo nomes sem '|'."""
    ok = [c for c in cenas if not SISTEMA_RE.search(c.get("name") or "")]
    for grupo in ([c for c in ok if "|" not in (c.get("name") or "")], [c for c in ok if "|" in (c.get("name") or "")]):
        for rx in (r"T-OFF", r"OFF\.GERAL", r"\bOFF\b", r"FECHAMENTO"):
            for c in grupo:
                if re.search(rx, c.get("name") or "", re.I):
                    return c
    return None


# ------------------------------------------------------------------ cenas padrão
# T-HIGH, T-MEDIUM (ou T-MÉDIUM), T-LOW, T-FREEZER no início ou depois de . espaço |; depois dele não pode vir
# letra minúscula (aceita "T-MEDIUM[1]", "T-HIGH.SH", "T-HIGHVendaDireta"). Companheiras ·vento não são perfil.
_PERFIL_RE = re.compile(r"(?:^|[.\s|])(?i:T-(HIGH|M[EÉ]DIUM|LOW|FREEZER))(?![a-zà-ÿ])")


def _achar_perfil(nome: str):
    if not nome or SISTEMA_RE.search(nome) or VENTO_RE.search(nome):
        return None
    return _PERFIL_RE.search(nome)


def perfil_da_cena(nome: str) -> str | None:
    m = _achar_perfil(nome)
    return f"T-{m.group(1).upper().replace('É', 'E')}" if m else None


def ambiente_da_cena(nome: str) -> str | None:
    """Nome da cena sem o perfil e sem o código da loja: "0009.T-MEDIUM.SH" e "0009.T-LOW.SH" dão o mesmo
    ambiente ("#SH"). Serve para trocar uma cena pela do mesmo ambiente."""
    m = _achar_perfil(nome)
    if not m:
        return None
    s = (nome[:m.start(1) - 2] + "#" + nome[m.end(1):]).upper().replace("É", "E")
    s = re.sub(r"^\s*\d+", "", s)
    return re.sub(r"[^0-9A-Z#\[\]]", "", s)


def _props_ac(a: dict) -> dict | None:
    """Ações de AC por propriedade (dpIssue ou irIssueVii convertido). None se não for."""
    p = a.get("executor_property") or {}
    if a.get("action_executor") in ("dpIssue", "irIssueVii") and "key" not in p and "keyId" not in p \
            and p and set(p) <= PROPS_AC:
        return p
    return None


def reescrever_cena(cena: dict, cenas_por_id: dict[str, dict], temperatura: int | None,
                    vento: int | None) -> dict:
    """Calcula a nova versão de uma cena padrão. Não toca em quem desliga (PowerOff) nem em outras ações.
    Devolve {editavel, motivo?, principal, vento_cena?, mudancas, avisos}."""
    acoes = cena.get("actions") or []
    if any(a.get("action_executor") == "irIssueVii" and ("key" in (a.get("executor_property") or {})
                                                        or "keyId" in (a.get("executor_property") or {}))
           for a in acoes):
        return {"editavel": False, "motivo": "Cena feita no app com teclas IR prontas (ex.: M0_T23_S3). "
                                             "A API recusa gravar esse formato; edite no app."}
    avisos: list[str] = []
    mudancas = 0

    def converter(lst: list[dict], prop: str, valor: str) -> tuple[list[dict], int]:
        novas, n = [], 0
        for a in lst:
            p = _props_ac(a)
            if p is not None:
                p = dict(p)
                if prop in p and "PowerOff" not in p and p[prop] != valor:
                    p[prop] = valor
                    n += 1
                novas.append({"action_executor": "dpIssue", "entity_id": a["entity_id"], "executor_property": p})
            else:
                novas.append(a)
        return novas, n

    principal = list(acoes)
    if temperatura is not None:
        if not 16 <= int(temperatura) <= 30:
            raise ValueError("Temperatura fora de 16–30.")
        principal, n = converter(principal, "T", str(int(temperatura)))
        mudancas += n
        if not any((_props_ac(a) or {}).get("T") for a in acoes):
            avisos.append("cena sem ação de temperatura")
    vento_cena = None
    if vento is not None:
        if int(vento) not in (0, 1, 2, 3):
            raise ValueError("Vento deve ser 0, 1, 2 ou 3.")
        comp = next((cenas_por_id.get(a.get("entity_id")) for a in acoes if a.get("action_executor") == "ruleTrigger"
                     and VENTO_RE.search((cenas_por_id.get(a.get("entity_id")) or {}).get("name") or "")), None)
        alvo_prop = [a for a in principal if "F" in (_props_ac(a) or {})]
        if alvo_prop:
            principal, n = converter(principal, "F", str(int(vento)))
            mudancas += n
        if comp:
            novas, n = converter(comp.get("actions") or [], "F", str(int(vento)))
            mudancas += n
            if n:
                vento_cena = {"id": comp.get("scene_id") or comp.get("id"), "nome": comp.get("name"), "acoes": novas}
        if not alvo_prop and not comp:
            avisos.append("vento não alterado: a cena não tem ação de vento nem cena ·vento")
    return {"editavel": True, "principal": principal, "vento_cena": vento_cena, "mudancas": mudancas,
            "avisos": avisos}


def contar_acs(cena: dict) -> int:
    return len({a.get("entity_id") for a in cena.get("actions") or [] if _props_ac(a) is not None})

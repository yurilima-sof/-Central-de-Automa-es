"""Monta esta pasta para a Vercel a partir do código do PC (uma fonte só).
Copia para lib/: apps/bulk_ops_service (só .py), apps/tuya_integration_service, packages/tuya_common,
packages/tuya_crypto, packages/tuya_types; e o painel para public/index.html.
Nunca copia .env, liberacoes.env, dados/ nem caches.  Uso: python vercel_automacoes/montar.py"""

import json
import shutil
from pathlib import Path

AQUI = Path(__file__).resolve().parent
RAIZ = AQUI.parent
LIB = AQUI / "lib"
IGNORAR = shutil.ignore_patterns("__pycache__", "*.pyc", "dados", "*.env", ".env*", "*.bat", "instalar_*.py",
                                 "migrar_*.py", "painel", "README.md")

if LIB.exists():
    try:
        shutil.rmtree(LIB)
    except PermissionError:  # pasta sem permissão de apagar: sobrescreve por cima
        pass
(LIB / "apps").mkdir(parents=True, exist_ok=True)
(LIB / "packages").mkdir(parents=True, exist_ok=True)
(LIB / "apps" / "__init__.py").write_text("", encoding="utf-8")
(LIB / "packages" / "__init__.py").write_text("", encoding="utf-8")
for origem in ("apps/bulk_ops_service", "apps/tuya_integration_service",
               "packages/tuya_common", "packages/tuya_crypto", "packages/tuya_types"):
    shutil.copytree(RAIZ / origem, LIB / origem, ignore=IGNORAR, dirs_exist_ok=True)
# cadastro das lojas (código, nome, UF, cidade, fuso, home_id): só usado se o banco ainda estiver vazio
base = json.loads((RAIZ / "mvp_sof/base_lojas.json").read_text(encoding="utf-8"))
(LIB / "apps/bulk_ops_service/cadastro_lojas.json").write_text(json.dumps(
    [{k: l.get(k) for k in ("home_id", "codigo", "nome", "cidade", "uf", "fuso")} for l in base["lojas"]],
    ensure_ascii=False), encoding="utf-8")
(AQUI / "public").mkdir(exist_ok=True)
shutil.copy2(RAIZ / "apps/bulk_ops_service/painel/index.html", AQUI / "public/index.html")
proibidos = [p for p in AQUI.rglob("*") if p.name in (".env", "liberacoes.env") or "dados" in p.parts]
assert not proibidos, f"Arquivo sensível na pasta de deploy: {proibidos}"
print("OK: vercel_automacoes montada. Arquivos em lib/:", sum(1 for _ in LIB.rglob('*.py')))

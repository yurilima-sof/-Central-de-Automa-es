"""bulk_ops_service: operações em lote sobre automações e cenas padrão da Tuya.

Escopo deliberadamente estreito:
  * ligar/desligar automações em massa (com prévia, confirmação, foto do "antes" e desfazer);
  * atualizar cenas padrão (T-HIGH, T-MEDIUM, T-LOW, T-FREEZER) em várias lojas;
  * Meio Período: desligamento antecipado programado na própria Tuya.

Reaproveita o cliente da Tuya de `apps.tuya_integration_service` (assinatura, token,
limite de chamadas, circuit breaker). Não depende de Postgres/Redis: a Tuya é a fonte
da verdade e o estado deste serviço fica em JSON na pasta `dados/`.
Não lê nem grava nada do `mvp_sof`, exceto a leitura (somente leitura) do calendário de
feriados para evitar conflito com o Meio Período.
"""

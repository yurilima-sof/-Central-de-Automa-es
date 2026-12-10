# Central de Automações SOF na Vercel (`sof-automacoes`)

É a mesma Central do PC (artefato + `sof_lote`), publicada como site. O PC e a Vercel usam **o mesmo banco Upstash**. Por isso enxergam os mesmos meios períodos, o mesmo histórico e os mesmos lotes, e a trava por loja vale para os dois.

## Regra de trabalho

1. Toda mudança no motor (`apps/bulk_ops_service`) ou no painel (`apps/bulk_ops_service/painel/index.html`) é **testada antes no artefato do PC**.
2. Depois de validada, rode `python vercel_automacoes/montar.py`. Ele copia o código para `lib/` e o painel para `public/`.
3. Publique: envie para o GitHub (`sof-automacoes`). A Vercel faz o deploy sozinha.

Esta pasta não tem código próprio de regra de negócio. Só `api/index.py`, que cuida do login, das rotas e do cron, e os arquivos de configuração. Nunca edite `lib/` à mão.

## Arquitetura

```
Navegador ─► public/index.html (o mesmo painel do artefato; fora do Claude fala com /api)
             └─ POST /api/ferramenta/<nome>  ─► api/index.py ─► lib/apps/bulk_ops_service/ferramentas.py
                                                    │                 └─ servico.py → dominio.py / tuya_gateway.py
                                                    └─ login Google @sof.eco.br, papéis, cron
PC (app Claude) ─► artefato ─► sof_lote (MCP) ─► ferramentas.py  (o mesmo código)
                                    ambos ─► Upstash (estado + travas + token Tuya em cache)
```

**Papéis**, definidos na variável `SOF_AUTOMACOES_PAPEIS`:
- `leitura`: consulta retrato, listas e histórico.
- `operador` e `admin`: leem a Tuya, geram prévias e executam.

Quem tem conta @sof.eco.br mas não está na lista entra com o papel de `SOF_AUTOMACOES_PAPEL_PADRAO` (padrão: `leitura`).

**Cron:** todo dia às 00:15 de Brasília, entre 00:15 e 00:59 no plano Hobby, roda a conferência do meio período. Ela religa o que faltou e apaga o que foi criado só para o dia.

## Primeira publicação (passo a passo)

1. **Upstash:** no projeto da Vercel, abra Storage → Create → Upstash for Redis e ligue ao projeto. As variáveis `KV_URL`/`REDIS_URL` entram sozinhas.
2. **Google (login):** no Google Cloud Console, abra APIs e serviços → Credenciais e escolha o OAuth do SOF Desk ou crie um novo do tipo "Aplicativo da Web". Em URIs de redirecionamento autorizados, acrescente `https://<endereço-do-projeto>/api/auth/retorno`.
3. **Variáveis de ambiente**, em Settings → Environment Variables:

   | Variável | Valor |
   |---|---|
   | `TUYA_CLIENT_ID`, `TUYA_CLIENT_SECRET` | os mesmos do `.env` do PC |
   | `TUYA_BASE_URL` | `https://openapi.tuyaus.com` |
   | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | do passo 2 |
   | `SOF_SESSAO_SEGREDO` | resultado de `python -c "import secrets;print(secrets.token_hex(32))"` |
   | `CRON_SECRET` | outro valor aleatório |
   | `SOF_AUTOMACOES_PAPEIS` | `voce@sof.eco.br:admin;fulano@sof.eco.br:operador` |
   | `SOF_LOTE_ESCRITA_TODAS` | `1` |
   | `SOF_LOTE_ESCRITA_EXCLUIR` | `Escola\s*Motivo` |

4. **Ligar o PC ao mesmo banco:** copie o valor de `REDIS_URL` (Storage → Upstash → .env.local) para `apps/bulk_ops_service/liberacoes.env` como `SOF_LOTE_REDIS_URL=...`. Depois rode `python apps/bulk_ops_service/migrar_para_upstash.py` uma vez e reinicie o app Claude.
5. Faça o deploy e abra o endereço. Entre com o Google e confira se aparecem os meios períodos e o histórico migrados.

## Atenção

- **Tuya Trial:** os termos proíbem uso comercial. Com o painel publicado como site, vale migrar o plano.
- **IP:** se o projeto Tuya tiver lista de IPs liberados, a Vercel não funciona, porque não tem IP fixo.
- **Feriados:** a Vercel usa a cópia do calendário do `mvp_sof` que o PC grava no banco. Ela é atualizada a cada prévia de meio período feita no PC.

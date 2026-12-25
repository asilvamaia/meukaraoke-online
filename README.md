# Meu Karaokê Online

Aplicação de karaokê **100% online, gratuita e sem cadastro**, desenvolvida para rodar diretamente no navegador de Smart TVs, computadores, tablets e celulares.

- **Produção:** https://online.meukaraoke.app.br/
- **Repositório:** https://github.com/asilvamaia/meukaraoke-online
- **Versão Desktop (independente):** https://meukaraoke.app.br

## Arquitetura

- **Backend:** Python 3.11, Flask, Flask-SocketIO (Gevent + WebSockets), SQLAlchemy 2.0, Alembic
- **Banco de dados:** PostgreSQL (produção) / SQLite (desenvolvimento e testes)
- **Pesquisa musical:** YouTube Data API v3 com cache de referências no banco, deduplicação e controle diário de cotas
- **Reprodução:** YouTube IFrame Player API diretamente no navegador da TV (sem download, sem transcodificação e sem retransmissão pelo servidor)
- **Multi-tenant:** Salas isoladas por UUID interno e código público de 6 caracteres, sessões anônimas em cookies `HttpOnly` + proteção CSRF + salas Socket.IO isoladas

## Variáveis de Ambiente

```env
APP_NAME=meukaraoke-online
APP_ENV=production
PUBLIC_BASE_URL=https://seu-dominio.exemplo.com.br
SECRET_KEY=<chave-forte-aleatoria>
DATABASE_URL=postgresql+psycopg://usuario:senha@host:5432/banco
REDIS_URL=
YOUTUBE_API_KEY=<sua-chave-youtube-data-api-v3>
YOUTUBE_DAILY_QUOTA=9500
PLATFORM_ADMIN_PASSWORD=<senha-forte-admin-plataforma>
ROOM_IDLE_TIMEOUT=21600
MAX_ROOM_PARTICIPANTS=120
TRUST_PROXY_HOPS=1
COOKIE_SECURE=true
PORT=80
```

### Cuidados de Implantação e Proxy
- **`TRUST_PROXY_HOPS`**: defina `0` se o app estiver exposto diretamente à internet, `1` atrás de 1 proxy reverso confiável (ex.: Shardcloud) ou `2` se houver Cloudflare + proxy reverso encadeando `X-Forwarded-For`.
- **WAF / Cloudflare**: ao escalar para múltiplas instâncias, mantenha também regras de Rate Limiting no Cloudflare/proxy na borda e configure `REDIS_URL` para estado distribuído.

## Execução Local

```bash
pip install -r requirements.txt pytest
pytest -v
python -m pikaraoke.wsgi
```

## Licença e Créditos

Distribuído sob licença **GPL-3.0**. Projeto independente derivado originalmente do [PiKaraoke](https://github.com/vicwomg/pikaraoke) (Vic Wong) e evoluído a partir do [Meu Karaokê](https://github.com/asilvamaia/meu-karaoke).

## Publicação manual no Shardcloud

Com Git e GitHub CLI autenticado, execute `bash scripts/package-tested.sh`.
O script só gera o ZIP do commit local se a execução de push correspondente
na main em ci.yml tiver sucesso. Não publica nem bloqueia uploads manuais
feitos por fora do script. Confira o conteúdo do ZIP antes de enviar.

No ambiente de destino, informe RELEASE_SHA (hash do commit),
RELEASE_VERSION (ex. 1.2.3) e DEPLOYED_AT (data UTC em ISO 8601).
O log de inicialização usa unknown quando esses dados estão ausentes.
A revisão Alembic é a registrada no banco e não comprova que ele está atualizado.
ROOM_IDLE_TIMEOUT é expresso em segundos. 7200 equivale a duas horas.
Uma variável já configurada prevalece sobre o padrão. Confira o log após reiniciar.

## Retenção adicional

APPLY_RECORD_RETENTION fica desligada por padrão. Antes de ativar, confira
a política publicada e os backups. Para uma prévia sem exclusão, use
`python -m pikaraoke.services.retention` com a mesma DATABASE_URL e ambiente
do serviço. O resultado mostra até 500 candidatos por tabela por lote.
Com APPLY_RECORD_RETENTION=1, o processo de manutenção remove em lotes
as retrospectivas expiradas, as buscas e os feedbacks (inclusive abertos)
mais antigos que DATA_RETENTION_DAYS desde a criação, além das estatísticas
de dispositivos de dias anteriores ao corte UTC. A limpeza normal das salas
continua independente. Desligar a opção não restaura registros já removidos.

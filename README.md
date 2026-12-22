# Meu Karaokê Online

Aplicação de karaokê **100% online, gratuita e sem cadastro**, desenvolvida para rodar diretamente no navegador de Smart TVs, computadores, tablets e celulares.

- **Produção:** https://meukaraoke-online.shardweb.app/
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
PUBLIC_BASE_URL=https://meukaraoke-online.shardweb.app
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

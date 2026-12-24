"""Lightweight multilingual support (PT-BR, EN, ES) for Meu Karaoke Online."""

from __future__ import annotations

from urllib.parse import urlparse

from flask import g, redirect, request

SUPPORTED_LANGS: tuple[tuple[str, str, str], ...] = (
    ("pt", "PT", "Português (BR)"),
    ("en", "EN", "English"),
    ("es", "ES", "Español"),
)

VALID_LANG_CODES: set[str] = {code for code, _, _ in SUPPORTED_LANGS}

HTML_LANG_MAP: dict[str, str] = {
    "pt": "pt-BR",
    "en": "en",
    "es": "es",
}

OG_LOCALE_MAP: dict[str, str] = {
    "pt": "pt_BR",
    "en": "en_US",
    "es": "es_ES",
}

TRANSLATIONS: dict[str, dict[str, str]] = {
    "pt": {
        "meta.description": "Karaokê 100% online, gratuito e sem cadastro. Abra o telão na Smart TV ou PC, compartilhe o QR Code e deixe todo mundo escolher músicas pelo celular.",
        "meta.og_title": "Meu Karaokê Online — Karaokê grátis na TV e celular",
        "meta.og_desc": "100% online, gratuito e sem cadastro! Crie sua festa em segundos, abra o telão na Smart TV e deixe todos escolherem músicas pelo QR Code no celular.",
        "common.close": "Fechar",
        "common.back_home": "Voltar para o início",
        "common.toggle_theme": "Alternar tema",
        "common.language": "Idioma",
        "common.privacy": "Privacidade",
        "common.terms": "Termos",
        "common.footer": "Meu Karaokê Online • Projeto independente baseado no PiKaraoke (GPL-3.0)",
        "landing.title": "Meu Karaokê Online — Karaokê grátis na TV e celular",
        "landing.badge": "100% Online • Gratuito • Sem Cadastro",
        "landing.hero_title": "Sua festa de karaokê em qualquer tela",
        "landing.hero_sub": "Abra na Smart TV, computador ou tablet, compartilhe o QR Code e deixe todo mundo escolher músicas pelo próprio celular.",
        "landing.create_title": "Criar uma festa",
        "landing.create_desc": "Gere sua sala em segundos com QR Code, tela da TV e controle total da fila.",
        "landing.create_btn": "Criar festa agora",
        "landing.test_btn": "Testar agora em 1 clique",
        "landing.test_room_name": "Festa Teste",
        "landing.test_host_name": "Anfitrião",
        "landing.join_title": "Entrar em uma festa",
        "landing.join_desc": "Digite o código de 6 caracteres exibido na TV ou escaneie o QR Code.",
        "landing.join_placeholder": "EX: K7M2X9",
        "landing.join_btn": "Entrar",
        "landing.tv_strip_title": "Está na Smart TV ou Telão?",
        "landing.tv_strip_desc": "Crie a festa no celular e conecte sua TV com o Código + PIN.",
        "landing.tv_strip_btn": "Conectar Telão (/tv)",
        "landing.step1_title": "1. Abra na TV",
        "landing.step1_desc": "Reprodução direta pelo YouTube na Smart TV, PC ou HDMI.",
        "landing.step2_title": "2. Celular vira controle",
        "landing.step2_desc": "Convidados pesquisam músicas, entram na fila e mandam reações.",
        "landing.step3_title": "3. Ranking & Votação",
        "landing.step3_desc": "Rodízio justo, modo dueto, pontuação lúdica e nota da plateia.",
        "landing.demo_title": "Veja como funciona em 30 segundos",
        "landing.desktop_prompt": "Prefere rodar offline com acervo local no computador?",
        "landing.desktop_link": "Conheça o Meu Karaokê Desktop",
        "create.page_title": "Criar Festa",
        "create.heading": "Criar uma nova festa",
        "create.subtitle": "Sem cadastro, sem senha pessoal. Comece em 10 segundos.",
        "create.room_label": "Nome da festa",
        "create.room_placeholder": "Ex: Aniversário da Ana, Sextou no Karaokê",
        "create.host_label": "Seu apelido (Anfitrião)",
        "create.host_placeholder": "Ex: Alexandre",
        "create.host_help": "Este apelido aparece na fila e no ranking da festa.",
        "create.submit": "Criar festa e gerar QR Code",
        "join.page_title": "Entrar na Festa",
        "join.party_tag": "Festa {code}",
        "join.subtitle_known": "Escolha seu apelido para pesquisar músicas e entrar na fila!",
        "join.heading": "Entrar em uma festa",
        "join.subtitle": "Informe o código da sala e seu apelido.",
        "join.code_label": "Código da festa",
        "join.nick_label": "Seu apelido",
        "join.nick_placeholder": "Como quer aparecer na TV?",
        "join.submit": "Entrar e escolher músicas",
        "tv_connect.page_title": "Abrir Telão / Smart TV",
        "tv_connect.badge": "Modo Telão / Smart TV",
        "tv_connect.heading": "Conectar esta TV à Festa",
        "tv_connect.subtitle": "Informe o <strong>Código da Festa</strong> e o <strong>PIN da TV</strong> exibidos no celular do anfitrião.",
        "tv_connect.code_label": "Código da Festa",
        "tv_connect.pin_label": "PIN da TV",
        "tv_connect.submit": "Conectar e abrir Telão",
        "tv_pair.page_title": "Parear TV",
        "tv_pair.tag": "Tela da TV • Sala {code}",
        "tv_pair.subtitle": "Para autorizar esta TV como tela de reprodução, digite o <strong>PIN de Pareamento</strong> exibido no celular do anfitrião (em <em>Administrar Festa</em>).",
        "tv_pair.pin_label": "PIN de Pareamento da TV",
        "tv_pair.label_field": "Nome desta tela (opcional)",
        "tv_pair.default_label": "Smart TV Principal",
        "tv_pair.submit": "Parear e abrir TV",
        "room.tab_now": "Agora",
        "room.tab_queue": "Fila",
        "room.tab_search": "Buscar",
        "room.tab_ranking": "Ranking",
        "room.tab_host": "Festa",
        "room.open_tv": "Abrir TV",
        "room.share_qr": "QR Code",
        "room.now_playing": "Tocando agora",
        "room.nothing_playing": "Nenhuma música tocando",
        "room.up_next": "A seguir",
        "room.queue_empty": "A fila está vazia. Que tal escolher a próxima música?",
        "room.search_placeholder": "Buscar música ou artista...",
        "room.add_to_queue": "Adicionar à fila",
        "room.in_queue": "Na fila",
        "room.reactions": "Reações ao vivo na TV",
        "room.vote_prompt": "Avalie a apresentação:",
        "tv.scan_prompt": "Escaneie o QR Code ou acesse <strong>{url}</strong> para escolher músicas!",
        "tv.in_party": "na festa",
        "tv.now_playing": "Tocando agora",
        "tv.up_next": "A seguir",
        "tv.next_singer": "Próximo cantor",
        "tv.enable_audio_title": "Ativar som e vídeo na TV",
        "tv.enable_audio_desc": "Clique no botão abaixo para liberar a reprodução automática com áudio nesta tela.",
        "tv.enable_audio_btn": "Confirmar e iniciar TV",
    },
    "en": {
        "meta.description": "100% online, free, no-signup karaoke. Open the big screen on your Smart TV or PC, share the QR code, and let everyone queue songs from their phones.",
        "meta.og_title": "Meu Karaokê Online — Free Karaoke on TV & Phone",
        "meta.og_desc": "100% online, free, no signup required! Create your party in seconds, open the TV screen, and let guests pick songs via QR code.",
        "common.close": "Close",
        "common.back_home": "Back to home",
        "common.toggle_theme": "Toggle theme",
        "common.language": "Language",
        "common.privacy": "Privacy",
        "common.terms": "Terms",
        "common.footer": "Meu Karaokê Online • Independent open-source project based on PiKaraoke (GPL-3.0)",
        "landing.title": "Meu Karaokê Online — Free Karaoke on TV & Phone",
        "landing.badge": "100% Online • Free • No Signup",
        "landing.hero_title": "Your karaoke party on any screen",
        "landing.hero_sub": "Open it on a Smart TV, laptop, or tablet, share the QR code, and let everyone queue songs right from their phone.",
        "landing.create_title": "Create a party",
        "landing.create_desc": "Spin up your room in seconds with a QR code, TV display, and full queue control.",
        "landing.create_btn": "Create party now",
        "landing.test_btn": "Try now in 1 click",
        "landing.test_room_name": "Demo Party",
        "landing.test_host_name": "Host",
        "landing.join_title": "Join a party",
        "landing.join_desc": "Enter the 6-character code shown on the TV or scan the QR code.",
        "landing.join_placeholder": "E.G. K7M2X9",
        "landing.join_btn": "Join",
        "landing.tv_strip_title": "On a Smart TV or Big Screen?",
        "landing.tv_strip_desc": "Create the party on your phone and pair your TV using the Code + PIN.",
        "landing.tv_strip_btn": "Connect TV (/tv)",
        "landing.step1_title": "1. Open on TV",
        "landing.step1_desc": "Direct YouTube playback on Smart TV, PC, or HDMI.",
        "landing.step2_title": "2. Phone is the remote",
        "landing.step2_desc": "Guests search songs, join the queue, and send live reactions.",
        "landing.step3_title": "3. Ranking & Voting",
        "landing.step3_desc": "Fair rotation, duet mode, fun scores, and crowd voting.",
        "landing.demo_title": "See how it works in 30 seconds",
        "landing.desktop_prompt": "Prefer running offline with your local song library on PC?",
        "landing.desktop_link": "Discover Meu Karaokê Desktop",
        "create.page_title": "Create Party",
        "create.heading": "Create a new party",
        "create.subtitle": "No account, no personal password. Start in 10 seconds.",
        "create.room_label": "Party name",
        "create.room_placeholder": "E.g. Ana's Birthday, Friday Night Karaoke",
        "create.host_label": "Your nickname (Host)",
        "create.host_placeholder": "E.g. Alex",
        "create.host_help": "This nickname appears in the queue and party ranking.",
        "create.submit": "Create party & generate QR Code",
        "join.page_title": "Join Party",
        "join.party_tag": "Party {code}",
        "join.subtitle_known": "Pick your nickname to search songs and join the queue!",
        "join.heading": "Join a party",
        "join.subtitle": "Enter the room code and your nickname.",
        "join.code_label": "Party code",
        "join.nick_label": "Your nickname",
        "join.nick_placeholder": "How should your name appear on TV?",
        "join.submit": "Join & pick songs",
        "tv_connect.page_title": "Open TV Screen / Smart TV",
        "tv_connect.badge": "TV Screen / Smart TV Mode",
        "tv_connect.heading": "Connect this TV to the Party",
        "tv_connect.subtitle": "Enter the <strong>Party Code</strong> and <strong>TV PIN</strong> shown on the host's phone.",
        "tv_connect.code_label": "Party Code",
        "tv_connect.pin_label": "TV PIN",
        "tv_connect.submit": "Connect & open TV Screen",
        "tv_pair.page_title": "Pair TV",
        "tv_pair.tag": "TV Screen • Room {code}",
        "tv_pair.subtitle": "To authorize this TV as the playback screen, enter the <strong>Pairing PIN</strong> shown on the host's phone (in <em>Manage Party</em>).",
        "tv_pair.pin_label": "TV Pairing PIN",
        "tv_pair.label_field": "Screen name (optional)",
        "tv_pair.default_label": "Main Smart TV",
        "tv_pair.submit": "Pair & open TV",
        "room.tab_now": "Now",
        "room.tab_queue": "Queue",
        "room.tab_search": "Search",
        "room.tab_ranking": "Ranking",
        "room.tab_host": "Host",
        "room.open_tv": "Open TV",
        "room.share_qr": "QR Code",
        "room.now_playing": "Now playing",
        "room.nothing_playing": "Nothing playing right now",
        "room.up_next": "Up next",
        "room.queue_empty": "The queue is empty. Pick the next song!",
        "room.search_placeholder": "Search song or artist...",
        "room.add_to_queue": "Add to queue",
        "room.in_queue": "Queued",
        "room.reactions": "Live TV reactions",
        "room.vote_prompt": "Rate this performance:",
        "tv.scan_prompt": "Scan the QR Code or visit <strong>{url}</strong> to pick songs!",
        "tv.in_party": "in the party",
        "tv.now_playing": "Now playing",
        "tv.up_next": "Up next",
        "tv.next_singer": "Next singer",
        "tv.enable_audio_title": "Enable TV sound & video",
        "tv.enable_audio_desc": "Click the button below to enable automatic video and audio playback on this screen.",
        "tv.enable_audio_btn": "Confirm & start TV",
    },
    "es": {
        "meta.description": "Karaoke 100% online, gratis y sin registro. Abre la pantalla en tu Smart TV o PC, comparte el código QR y deja que todos elijan canciones desde el móvil.",
        "meta.og_title": "Meu Karaokê Online — Karaoke gratis en TV y móvil",
        "meta.og_desc": "¡100% online, gratis y sin registro! Crea tu fiesta en segundos, abre la pantalla en la Smart TV y elige canciones con el código QR.",
        "common.close": "Cerrar",
        "common.back_home": "Volver al inicio",
        "common.toggle_theme": "Cambiar tema",
        "common.language": "Idioma",
        "common.privacy": "Privacidad",
        "common.terms": "Términos",
        "common.footer": "Meu Karaokê Online • Proyecto independiente basado en PiKaraoke (GPL-3.0)",
        "landing.title": "Meu Karaokê Online — Karaoke gratis en TV y móvil",
        "landing.badge": "100% Online • Gratis • Sin Registro",
        "landing.hero_title": "Tu fiesta de karaoke en cualquier pantalla",
        "landing.hero_sub": "Ábrelo en tu Smart TV, computadora o tablet, comparte el código QR y deja que todos elijan canciones desde su propio móvil.",
        "landing.create_title": "Crear una fiesta",
        "landing.create_desc": "Crea tu sala en segundos con código QR, pantalla de TV y control total de la cola.",
        "landing.create_btn": "Crear fiesta ahora",
        "landing.test_btn": "Probar ahora en 1 clic",
        "landing.test_room_name": "Fiesta Demo",
        "landing.test_host_name": "Anfitrión",
        "landing.join_title": "Unirse a una fiesta",
        "landing.join_desc": "Ingresa el código de 6 caracteres mostrado en la TV o escanea el código QR.",
        "landing.join_placeholder": "EJ: K7M2X9",
        "landing.join_btn": "Entrar",
        "landing.tv_strip_title": "¿Estás en una Smart TV o Pantalla?",
        "landing.tv_strip_desc": "Crea la fiesta en tu móvil y conecta tu TV con el Código + PIN.",
        "landing.tv_strip_btn": "Conectar TV (/tv)",
        "landing.step1_title": "1. Abre en la TV",
        "landing.step1_desc": "Reproducción directa de YouTube en Smart TV, PC o HDMI.",
        "landing.step2_title": "2. El móvil es el control",
        "landing.step2_desc": "Los invitados buscan canciones, entran a la cola y envían reacciones.",
        "landing.step3_title": "3. Ranking y Votación",
        "landing.step3_desc": "Turno justo, modo dúo, puntaje divertido y votos del público.",
        "landing.demo_title": "Mira cómo funciona en 30 segundos",
        "landing.desktop_prompt": "¿Prefieres usarlo sin internet con tu biblioteca local en PC?",
        "landing.desktop_link": "Conoce Meu Karaokê Desktop",
        "create.page_title": "Crear Fiesta",
        "create.heading": "Crear una nueva fiesta",
        "create.subtitle": "Sin registro, sin contraseña personal. Empieza en 10 segundos.",
        "create.room_label": "Nombre de la fiesta",
        "create.room_placeholder": "Ej: Cumpleaños de Ana, Viernes de Karaoke",
        "create.host_label": "Tu apodo (Anfitrión)",
        "create.host_placeholder": "Ej: Alejandro",
        "create.host_help": "Este apodo aparece en la cola y en el ranking de la fiesta.",
        "create.submit": "Crear fiesta y generar código QR",
        "join.page_title": "Unirse a la Fiesta",
        "join.party_tag": "Fiesta {code}",
        "join.subtitle_known": "¡Elige tu apodo para buscar canciones y entrar a la cola!",
        "join.heading": "Unirse a una fiesta",
        "join.subtitle": "Ingresa el código de la sala y tu apodo.",
        "join.code_label": "Código de la fiesta",
        "join.nick_label": "Tu apodo",
        "join.nick_placeholder": "¿Cómo quieres aparecer en la TV?",
        "join.submit": "Entrar y elegir canciones",
        "tv_connect.page_title": "Abrir Pantalla / Smart TV",
        "tv_connect.badge": "Modo Pantalla / Smart TV",
        "tv_connect.heading": "Conectar esta TV a la Fiesta",
        "tv_connect.subtitle": "Ingresa el <strong>Código de la Fiesta</strong> y el <strong>PIN de la TV</strong> mostrados en el móvil del anfitrión.",
        "tv_connect.code_label": "Código de la Fiesta",
        "tv_connect.pin_label": "PIN de la TV",
        "tv_connect.submit": "Conectar y abrir Pantalla",
        "tv_pair.page_title": "Vincular TV",
        "tv_pair.tag": "Pantalla de TV • Sala {code}",
        "tv_pair.subtitle": "Para autorizar esta TV como pantalla de reproducción, ingresa el <strong>PIN de Vinculación</strong> mostrado en el móvil del anfitrión (en <em>Administrar Fiesta</em>).",
        "tv_pair.pin_label": "PIN de Vinculación de la TV",
        "tv_pair.label_field": "Nombre de esta pantalla (opcional)",
        "tv_pair.default_label": "Smart TV Principal",
        "tv_pair.submit": "Vincular y abrir TV",
        "room.tab_now": "Ahora",
        "room.tab_queue": "Cola",
        "room.tab_search": "Buscar",
        "room.tab_ranking": "Ranking",
        "room.tab_host": "Fiesta",
        "room.open_tv": "Abrir TV",
        "room.share_qr": "Código QR",
        "room.now_playing": "Sonando ahora",
        "room.nothing_playing": "No hay ninguna canción sonando",
        "room.up_next": "A continuación",
        "room.queue_empty": "La cola está vacía. ¡Elige la próxima canción!",
        "room.search_placeholder": "Buscar canción o artista...",
        "room.add_to_queue": "Añadir a la cola",
        "room.in_queue": "En cola",
        "room.reactions": "Reacciones en vivo en la TV",
        "room.vote_prompt": "Califica la presentación:",
        "tv.scan_prompt": "¡Escanea el código QR o entra a <strong>{url}</strong> para elegir canciones!",
        "tv.in_party": "en la fiesta",
        "tv.now_playing": "Sonando ahora",
        "tv.up_next": "A continuación",
        "tv.next_singer": "Próximo cantante",
        "tv.enable_audio_title": "Activar sonido y video en la TV",
        "tv.enable_audio_desc": "Haz clic en el botón de abajo para habilitar la reproducción automática con audio en esta pantalla.",
        "tv.enable_audio_btn": "Confirmar e iniciar TV",
    },
}


def detect_language() -> str:
    """Resolve active UI language from query param or cookie (defaults to pt-BR)."""
    cached = getattr(g, "_mko_lang", None)
    if cached in VALID_LANG_CODES:
        return cached

    q_lang = (request.args.get("lang") or "").strip().lower()[:2]
    if q_lang in VALID_LANG_CODES:
        g._mko_lang = q_lang
        return q_lang

    c_lang = (request.cookies.get("mko_lang") or "").strip().lower()[:2]
    if c_lang in VALID_LANG_CODES:
        g._mko_lang = c_lang
        return c_lang

    g._mko_lang = "pt"
    return "pt"


def t(key: str, **kwargs: object) -> str:
    """Translate a message key for the active request language."""
    lang = detect_language()
    catalog = TRANSLATIONS.get(lang) or TRANSLATIONS["pt"]
    text = catalog.get(key) or TRANSLATIONS["pt"].get(key, key)
    if kwargs:
        try:
            return text.format(**kwargs)
        except Exception:
            return text
    return text


def tr(pt: str, en: str, es: str) -> str:
    """Inline 3-language helper for templates."""
    lang = detect_language()
    if lang == "en":
        return en
    if lang == "es":
        return es
    return pt


def make_lang_redirect(lang: str):
    """Set mko_lang cookie and safely redirect back to the referring local path."""
    chosen = lang.strip().lower()[:2]
    if chosen not in VALID_LANG_CODES:
        chosen = "pt"

    target = "/"
    next_url = (request.args.get("next") or "").strip()
    if next_url.startswith("/") and not next_url.startswith("//"):
        target = next_url
    elif request.referrer:
        parsed_ref = urlparse(request.referrer)
        parsed_req = urlparse(request.host_url)
        if parsed_ref.netloc == parsed_req.netloc and parsed_ref.path.startswith("/"):
            target = parsed_ref.path + (f"?{parsed_ref.query}" if parsed_ref.query else "")

    resp = redirect(target)
    resp.set_cookie(
        "mko_lang",
        chosen,
        max_age=365 * 24 * 3600,
        samesite="Lax",
        httponly=False,
    )
    return resp

/* Meu Karaoke Online — Mobile Controller & Search-to-Queue App */
(function () {
  const cfg = window.MKO_ROOM_CONFIG;
  const apiBase = "/api/rooms/" + encodeURIComponent(cfg.roomCode);
  const socket = io();
  let snapshot = cfg.initialSnapshot || {};
  let favoriteSet = new Set(snapshot.favorites || []);
  let activeGenre = "";
  let currentTab = "search";
  let searchAbortCtrl = null;
  let searchDebounceTimer = null;
  let ytAutoFallbackTimer = null;
  let lastAutoYtQuery = "";
  let lastQuery = "";
  const QS_DISMISS_KEY = "mko-qs-dismissed-" + cfg.roomCode;

  function fmtTime(sec) {
    if (!sec || isNaN(sec) || sec < 0) return "00:00";
    const s = Math.floor(sec);
    const m = Math.floor(s / 60);
    return String(m).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0");
  }

  function fmtEta(sec) {
    if (!sec || sec < 60) return "Em breve";
    const mins = Math.ceil(sec / 60);
    return "~" + mins + " min";
  }

  async function apiFetch(path, options) {
    const opts = Object.assign({ headers: {} }, options || {});
    opts.headers["X-CSRF-Token"] = cfg.csrfToken;
    if (opts.body && typeof opts.body === "object") {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.body);
    }
    const resp = await fetch(apiBase + path, opts);
    const data = await resp.json().catch(() => ({ ok: false, error: "Erro de comunicação." }));
    return { status: resp.status, data };
  }

  function switchTab(tabName) {
    currentTab = tabName || "search";
    document.querySelectorAll(".mko-tab-pane").forEach((el) => {
      el.classList.toggle("is-active", el.id === "tab-" + tabName);
    });
    document.querySelectorAll(".mko-nav-btn").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.tab === tabName);
    });
    const hostTopBtn = document.getElementById("btn-open-host-tab");
    if (hostTopBtn) hostTopBtn.classList.toggle("is-active", tabName === "host");
    updateNoTvBanner();
    // Always reset scroll to the top when switching tabs on mobile
    try { window.scrollTo({ top: 0, left: 0, behavior: "instant" }); } catch (_e) { window.scrollTo(0, 0); }
    document.documentElement.scrollTop = 0;
    document.body.scrollTop = 0;
    if (tabName === "ranking") loadHistory();
    if (tabName === "favorites") loadFavorites();
  }

  function updateNoTvBanner() {
    const banner = document.getElementById("no-tv-banner");
    if (!banner) return;
    const tvCount = (snapshot.room && snapshot.room.tv_devices_count) || 0;
    const queue = snapshot.queue || [];
    const np = snapshot.now_playing || {};
    const shouldShow =
      tvCount === 0 &&
      (queue.length > 0 || np.is_playing || currentTab === "queue" || currentTab === "stage");
    banner.style.display = shouldShow ? "block" : "none";
  }

  function updateHostQuickstart() {
    const card = document.getElementById("host-quickstart-card");
    if (!card) return;
    const me = snapshot.me || {};
    const isHost = me.role === "host" || me.role === "kj";
    let dismissed = false;
    try { dismissed = sessionStorage.getItem(QS_DISMISS_KEY) === "1"; } catch (_e) {}
    const tvCount = (snapshot.room && snapshot.room.tv_devices_count) || 0;
    const pCount = (snapshot.room && snapshot.room.participants_count) || 1;
    const hasMusic = Boolean(
      (snapshot.queue && snapshot.queue.length > 0) ||
      (snapshot.now_playing && snapshot.now_playing.is_playing)
    );
    if (!isHost || dismissed || (tvCount > 0 && hasMusic)) {
      card.style.display = "none";
      return;
    }
    card.style.display = "block";
    const sTv = document.getElementById("qs-step-tv");
    const bTv = document.getElementById("qs-badge-tv");
    if (sTv && bTv) {
      sTv.classList.toggle("is-done", tvCount > 0);
      bTv.textContent = tvCount > 0 ? "✓" : "1";
    }
    const sInv = document.getElementById("qs-step-invite");
    const bInv = document.getElementById("qs-badge-invite");
    if (sInv && bInv) {
      sInv.classList.toggle("is-done", pCount > 1);
      bInv.textContent = pCount > 1 ? "✓" : "2";
    }
    const sSong = document.getElementById("qs-step-song");
    const bSong = document.getElementById("qs-badge-song");
    if (sSong && bSong) {
      sSong.classList.toggle("is-done", hasMusic);
      bSong.textContent = hasMusic ? "✓" : "3";
    }
  }

  function renderSongList(ulElement, songs) {
    ulElement.innerHTML = "";
    if (!songs || !songs.length) {
      ulElement.innerHTML = '<li class="has-text-centered has-text-grey-light py-5">Nenhuma música encontrada. Tente outro termo ou cole um link do YouTube.</li>';
      return;
    }
    songs.forEach((song) => {
      const li = document.createElement("li");
      const versions = Array.isArray(song.versions) && song.versions.length ? song.versions : null;
      const defaultVid = song.video_id || (versions ? versions[0].video_id : "");
      const isFav = favoriteSet.has(defaultVid);
      const durBadge = song.duration_formatted
        ? `<span class="sr-duration">${window.mkoEscape(song.duration_formatted)}</span>`
        : "";
      let versionPickerHtml = "";
      if (versions && versions.length > 1) {
        const opts = versions.map((v) =>
          `<option value="${window.mkoEscape(v.video_id)}">${window.mkoEscape(v.version_label)}${v.duration_formatted ? " (" + window.mkoEscape(v.duration_formatted) + ")" : ""}</option>`
        ).join("");
        versionPickerHtml = `<div class="select is-small mt-1"><select class="js-version-select">${opts}</select></div>`;
      } else if (song.version_label) {
        versionPickerHtml = `<span class="tag is-dark is-small mt-1">${window.mkoEscape(song.version_label)}</span>`;
      }
      li.innerHTML = `
        <div class="sr-thumb-wrap">
          <img src="${window.mkoEscape(song.thumbnail_url)}" alt="" loading="lazy">
          ${durBadge}
        </div>
        <div class="sr-meta">
          <div class="has-text-weight-bold is-size-6 mb-1">${window.mkoEscape(song.display_title || song.title)}</div>
          <div class="is-size-7 has-text-grey-light">${window.mkoEscape(song.artist || song.channel_title || "YouTube")}</div>
          ${versionPickerHtml}
        </div>
        <div class="sr-actions">
          <button type="button" class="button is-dark is-small js-fav-btn" data-vid="${window.mkoEscape(defaultVid)}" title="Favoritar">
            <span class="icon ${isFav ? "has-text-warning" : ""}"><i class="ph ph-star"></i></span>
          </button>
          <button type="button" class="button is-success has-text-weight-bold js-enqueue-btn" data-vid="${window.mkoEscape(defaultVid)}">
            <span class="icon"><i class="ph ph-plus-circle"></i></span>
            <span>Adicionar à fila</span>
          </button>
        </div>
      `;
      ulElement.appendChild(li);
    });
  }

  async function runSearch(query, genre, sourceMode) {
    if (searchAbortCtrl) searchAbortCtrl.abort();
    searchAbortCtrl = new AbortController();

    const loader = document.getElementById("search-loading");
    const warnEl = document.getElementById("search-quota-warning");
    const heading = document.getElementById("search-results-heading");
    const srcBadge = document.getElementById("search-source-badge");
    const ytFallback = document.getElementById("youtube-fallback-bar");

    lastQuery = query || "";
    loader.style.display = "inline-flex";
    const nonKaraoke = document.getElementById("chk-non-karaoke").checked;
    const params = new URLSearchParams({
      q: lastQuery,
      non_karaoke: String(nonKaraoke),
      source: sourceMode || "auto",
    });
    if (genre !== undefined) activeGenre = genre;
    if (activeGenre) params.set("genre", activeGenre);

    let data;
    try {
      const resp = await fetch(apiBase + "/search?" + params.toString(), {
        headers: { "X-CSRF-Token": cfg.csrfToken },
        signal: searchAbortCtrl.signal,
      });
      data = await resp.json();
    } catch (err) {
      if (err && err.name === "AbortError") return;
      loader.style.display = "none";
      window.mkoToast("Erro ao pesquisar.", "danger");
      return;
    }
    loader.style.display = "none";

    if (!data.ok) {
      window.mkoToast(data.error || "Erro ao pesquisar.", "danger");
      return;
    }
    heading.textContent = lastQuery
      ? `Resultados para "${lastQuery}"`
      : (activeGenre ? "Músicas deste estilo" : "Músicas prontas para cantar");
    if (srcBadge) {
      srcBadge.style.display = "inline-flex";
      if (data.source === "catalog") {
        srcBadge.textContent = "Pronto para cantar";
        srcBadge.className = "tag is-success is-light is-small";
      } else if (data.source === "direct_link") {
        srcBadge.textContent = "Link do YouTube";
        srcBadge.className = "tag is-info is-light is-small";
      } else {
        srcBadge.textContent = "YouTube";
        srcBadge.className = "tag is-danger is-light is-small";
      }
    }
    if (data.quota_warning) {
      warnEl.textContent = data.quota_warning;
      warnEl.style.display = "block";
    } else {
      warnEl.style.display = "none";
    }
    renderSongList(document.getElementById("search-results-list"), data.results || []);
    if (ytFallback) {
      ytFallback.style.display = (data.can_search_youtube && lastQuery.length >= 2) ? "block" : "none";
    }
    return data;
  }

  async function loadPopular() {
    const { data } = await apiFetch("/popular");
    if (data.ok) {
      renderSongList(document.getElementById("search-results-list"), data.popular || []);
    }
  }

  async function loadFavorites() {
    const { data } = await apiFetch("/favorites");
    if (data.ok) {
      renderSongList(document.getElementById("favorites-list"), data.favorites || []);
    }
  }

  async function loadHistory() {
    const { data } = await apiFetch("/history");
    const el = document.getElementById("history-list");
    if (!data.ok || !data.history.length) {
      el.innerHTML = '<p class="has-text-grey-light is-size-7">Nenhuma música cantada ainda nesta festa.</p>';
      return;
    }
    el.innerHTML = data.history.map((h) => {
      const singer = h.duet_partner_name ? `${h.singer_name} & ${h.duet_partner_name}` : h.singer_name;
      const aud = h.audience_score != null ? ` &bull; ⭐ Plateia ${h.audience_score}/10` : "";
      const fun = h.fun_score != null ? ` &bull; 🎯 ${h.fun_score} pts` : "";
      return `
        <div class="py-2" style="border-bottom: 1px solid var(--bulma-border-weak);">
          <div class="has-text-weight-semibold is-size-6">${window.mkoEscape(h.title)}</div>
          <div class="is-size-7 has-text-grey-light">${window.mkoEscape(singer)}${fun}${aud}</div>
        </div>
      `;
    }).join("");
  }

  function renderSnapshot() {
    window.dispatchEvent(new CustomEvent("mko:snapshot", { detail: snapshot }));
    const np = snapshot.now_playing || {};
    const queue = snapshot.queue || [];
    const me = snapshot.me || {};
    const prefs = snapshot.preferences || {};

    if (snapshot.favorites) favoriteSet = new Set(snapshot.favorites);
    document.getElementById("hdr-participants").textContent = (snapshot.room && snapshot.room.participants_count) || 1;

    // Queue badge
    const badge = document.getElementById("nav-queue-badge");
    badge.textContent = queue.length;
    badge.style.display = queue.length > 0 ? "inline-block" : "none";
    document.getElementById("queue-count-tag").textContent = `${queue.length} na fila`;

    // Minha Vez
    const turnBanner = document.getElementById("my-turn-banner");
    if (snapshot.my_turn) {
      turnBanner.style.display = "block";
      document.getElementById("my-turn-pos").textContent = `🎤 Sua vez: #${snapshot.my_turn.position} na fila`;
      document.getElementById("my-turn-song").textContent = snapshot.my_turn.title;
      document.getElementById("my-turn-eta").textContent = fmtEta(snapshot.my_turn.estimated_wait_seconds);
    } else {
      turnBanner.style.display = "none";
    }

    // Mini player & Stage (Now Playing cover + Queue Now Playing card)
    const mini = document.getElementById("mini-player");
    const stageCoverWrap = document.getElementById("stage-cover-wrap");
    const stageThumb = document.getElementById("stage-thumb");
    const queueNowEl = document.getElementById("queue-now-playing");
    if (np.is_playing && np.title) {
      mini.style.display = "block";
      const singer = np.duet_partner_name ? `${np.singer_name} & ${np.duet_partner_name}` : (np.singer_name || "");
      document.getElementById("mini-title").textContent = "🎵 " + np.title;
      document.getElementById("mini-singer").textContent = singer;
      document.getElementById("stage-song-title").textContent = np.title;
      document.getElementById("stage-singer-name").textContent = "🎤 " + singer;
      if (stageCoverWrap && stageThumb && np.video_id) {
        stageThumb.src = `https://i.ytimg.com/vi/${encodeURIComponent(np.video_id)}/hqdefault.jpg`;
        stageCoverWrap.style.display = "block";
      }
      if (queueNowEl) {
        queueNowEl.innerHTML = `
          <div class="queue-now-card">
            <div class="is-size-7 has-text-success has-text-weight-bold mb-1">▶ TOCANDO AGORA NA TV</div>
            <div class="has-text-weight-bold is-size-6">${window.mkoEscape(np.title)}</div>
            <div class="is-size-7 has-text-grey-light">🎤 ${window.mkoEscape(singer)}</div>
          </div>`;
        queueNowEl.style.display = "block";
      }
      const pauseBtn = document.getElementById("btn-stage-pause");
      if (pauseBtn) {
        pauseBtn.querySelector("span:last-child").textContent = np.is_paused ? "Retomar" : "Pausar";
      }
    } else {
      mini.style.display = "none";
      if (stageCoverWrap) stageCoverWrap.style.display = "none";
      if (queueNowEl) queueNowEl.style.display = "none";
      document.getElementById("stage-song-title").textContent = "Nenhuma música tocando";
      document.getElementById("stage-singer-name").textContent = "Escolha uma música na aba Buscar!";
    }

    // Stage controls: full controls for host/kj; "Pular minha música" for current song owner
    const isManager = me.role === "host" || me.role === "kj";
    const isSongOwner = Boolean(
      np.is_playing &&
      np.singer_participant_id &&
      me.id &&
      np.singer_participant_id === me.id
    );
    const stageHostControls = document.getElementById("stage-host-controls");
    const stageOwnerSkip = document.getElementById("stage-owner-skip-wrap");
    if (stageHostControls) stageHostControls.style.display = isManager ? "flex" : "none";
    if (stageOwnerSkip) {
      stageOwnerSkip.style.display = (!isManager && (np.can_skip_current || isSongOwner)) ? "block" : "none";
    }

    // Host dedicated mobile tab state
    const hostClaimBox = document.getElementById("host-claim-box");
    const hostControlsBox = document.getElementById("host-controls-box");
    if (hostClaimBox) hostClaimBox.style.display = isManager ? "none" : "block";
    if (hostControlsBox) hostControlsBox.style.display = isManager ? "block" : "none";
    const hostTopBtn = document.getElementById("btn-open-host-tab");
    if (hostTopBtn) {
      hostTopBtn.classList.toggle("is-warning", isManager);
      hostTopBtn.classList.toggle("is-light", isManager);
      hostTopBtn.classList.toggle("is-dark", !isManager);
    }
    updateHostQuickstart();
    updateNoTvBanner();
    const volSlider = document.getElementById("host-vol-slider");
    const volLabel = document.getElementById("host-vol-label");
    if (volSlider && volLabel && typeof np.volume === "number") {
      const pct = Math.round(np.volume * 100);
      volSlider.value = pct;
      volLabel.textContent = pct + "%";
    }

    // Progress
    const pos = np.position_seconds || 0;
    const dur = np.duration_seconds || 0;
    const pct = dur > 0 ? Math.min(100, (pos / dur) * 100) : 0;
    document.getElementById("stage-elapsed").textContent = fmtTime(pos);
    document.getElementById("stage-duration").textContent = fmtTime(dur);
    document.getElementById("stage-progress").value = pct;
    const miniFill = document.getElementById("mini-progress-fill");
    if (miniFill) miniFill.style.width = pct + "%";

    // Reactions & Voting visibility
    document.getElementById("reactions-card").style.display = prefs.enable_reactions === false ? "none" : "block";
    const voteCard = document.getElementById("voting-card");
    if (np.is_playing && np.voting_open) {
      voteCard.style.display = "block";
      const vSum = np.vote_count > 0 ? `Média ${np.vote_avg}/10 (${np.vote_count} voto${np.vote_count > 1 ? "s" : ""})` : "Seja o primeiro a votar!";
      document.getElementById("voting-summary").textContent = vSum;
      document.querySelectorAll(".js-vote-btn").forEach((btn) => {
        const val = parseInt(btn.dataset.score, 10);
        btn.classList.toggle("is-warning", np.my_vote === val);
        btn.disabled = np.my_vote != null;
      });
    } else {
      voteCard.style.display = "none";
    }

    // Queue list
    const qEl = document.getElementById("queue-list");
    if (!queue.length) {
      qEl.innerHTML = '<p class="has-text-centered has-text-grey-light py-5">A fila está vazia. Busque uma música para começar!</p>';
    } else {
      qEl.innerHTML = queue.map((item, idx) => {
        const singer = item.duet_partner_name ? `${item.singer_name} & ${item.duet_partner_name}` : item.singer_name;
        const isManager = me.role === "host" || me.role === "kj";
        const isMine = Boolean(me.id && item.singer_participant_id === me.id);
        const canRemove = isManager || isMine;
        const mineTag = isMine ? ' <span class="tag is-success is-light is-small ml-1">Sua música</span>' : "";
        const reorderBtns = isManager
          ? `${idx > 0 ? `<button type="button" class="button is-small is-dark js-move-queue" data-old="${idx}" data-new="${idx - 1}" title="Subir"><i class="ph ph-arrow-up"></i></button>` : ""}` +
            `${idx < queue.length - 1 ? `<button type="button" class="button is-small is-dark js-move-queue" data-old="${idx}" data-new="${idx + 1}" title="Descer"><i class="ph ph-arrow-down"></i></button>` : ""}`
          : "";
        return `
          <div class="is-flex is-justify-content-space-between is-align-items-center py-3" style="border-bottom: 1px solid var(--bulma-border-weak); gap: 0.75rem;">
            <div class="is-flex is-align-items-center" style="gap: 0.75rem; min-width: 0;">
              <span class="tag ${isMine ? "is-success" : "is-dark"} has-text-weight-bold">#${item.position}</span>
              <div style="min-width: 0;">
                <div class="has-text-weight-bold is-size-6" style="white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">${window.mkoEscape(item.title)}</div>
                <div class="is-size-7 has-text-grey-light">🎤 ${window.mkoEscape(singer)}${mineTag} &bull; ${fmtEta(item.estimated_wait_seconds)}</div>
              </div>
            </div>
            <div class="buttons are-small mb-0" style="flex-shrink:0;">
              ${reorderBtns}
              ${canRemove ? `<button type="button" class="button is-small is-danger is-light js-remove-queue" data-id="${window.mkoEscape(item.id)}" title="Remover"><i class="ph ph-trash"></i></button>` : ""}
            </div>
          </div>
        `;
      }).join("");
    }

    // Rankings
    const rEl = document.getElementById("ranking-list");
    const rankings = snapshot.rankings || [];
    if (!rankings.length) {
      rEl.innerHTML = '<p class="has-text-grey-light is-size-7">O ranking aparecerá assim que a primeira música terminar.</p>';
    } else {
      const medals = ["🥇", "🥈", "🥉"];
      rEl.innerHTML = rankings.map((r, i) => `
        <div class="is-flex is-justify-content-space-between is-align-items-center py-2" style="border-bottom: 1px solid var(--bulma-border-weak);">
          <div>
            <span class="mr-2">${medals[i] || `#${i + 1}`}</span>
            <strong>${window.mkoEscape(r.singer)}</strong>
            <span class="is-size-7 has-text-grey-light ml-2">${r.songs_sung} música(s)</span>
          </div>
          <span class="tag is-warning is-light has-text-weight-bold">
            ${r.avg_audience_score != null ? `⭐ ${r.avg_audience_score}/10` : `${r.total_points} pts`}
          </span>
        </div>
      `).join("");
    }
  }

  // Event listeners
  document.querySelectorAll(".mko-nav-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });
  const btnOpenHostTab = document.getElementById("btn-open-host-tab");
  if (btnOpenHostTab) {
    btnOpenHostTab.addEventListener("click", () => {
      switchTab(currentTab === "host" ? "search" : "host");
    });
  }
  document.querySelectorAll("[data-goto-tab]").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.gotoTab));
  });
  document.getElementById("btn-open-share").addEventListener("click", () => {
    document.getElementById("share-modal").classList.add("is-active");
  });
  document.querySelectorAll(".js-open-share-modal").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.getElementById("share-modal").classList.add("is-active");
    });
  });
  const btnDismissQs = document.getElementById("btn-dismiss-quickstart");
  if (btnDismissQs) {
    btnDismissQs.addEventListener("click", () => {
      try { sessionStorage.setItem(QS_DISMISS_KEY, "1"); } catch (_e) {}
      const card = document.getElementById("host-quickstart-card");
      if (card) card.style.display = "none";
    });
  }
  const btnQsFocusSearch = document.getElementById("btn-qs-focus-search");
  if (btnQsFocusSearch) {
    btnQsFocusSearch.addEventListener("click", () => {
      switchTab("search");
      const inp = document.getElementById("search-input");
      if (inp) {
        inp.focus();
        inp.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    });
  }
  document.querySelectorAll(".js-genre-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      const nextGenre = chip.dataset.genre || "";
      activeGenre = nextGenre;
      document.querySelectorAll(".js-genre-chip").forEach((c) => {
        c.classList.toggle("is-active", (c.dataset.genre || "") === activeGenre);
      });
      const val = (document.getElementById("search-input") || {}).value || "";
      if (!activeGenre && !val.trim()) {
        document.getElementById("search-results-heading").textContent = "Músicas prontas para cantar";
        loadPopular();
      } else {
        runSearch(val.trim(), activeGenre, "catalog");
      }
    });
  });

  document.getElementById("search-form").addEventListener("submit", (e) => {
    e.preventDefault();
    clearTimeout(searchDebounceTimer);
    clearTimeout(ytAutoFallbackTimer);
    const val = document.getElementById("search-input").value.trim();
    lastAutoYtQuery = val.toLowerCase();
    runSearch(val, activeGenre, "auto");
  });

  // Quota-safe smart search:
  // 1) Typing queries ONLY local PostgreSQL catalog (250ms, 0 YouTube quota)
  // 2) If 0 local matches remain after a 1500ms pause (>= 4 chars), automatically queries YouTube once
  document.getElementById("search-input").addEventListener("input", (e) => {
    clearTimeout(searchDebounceTimer);
    clearTimeout(ytAutoFallbackTimer);
    const val = e.target.value.trim();
    if (!val) {
      runSearch("", activeGenre, "catalog");
      return;
    }
    searchDebounceTimer = setTimeout(async () => {
      const res = await runSearch(val, activeGenre, "catalog");
      if (
        res &&
        res.ok &&
        res.source === "catalog" &&
        (!res.results || res.results.length === 0) &&
        val.length >= 4 &&
        lastAutoYtQuery !== val.toLowerCase()
      ) {
        ytAutoFallbackTimer = setTimeout(() => {
          lastAutoYtQuery = val.toLowerCase();
          runSearch(val, activeGenre, "auto");
        }, 1250);
      }
    }, 250);
  });

  const btnCopyLink = document.getElementById("btn-copy-link");
  if (btnCopyLink) {
    btnCopyLink.addEventListener("click", async () => {
      const url = btnCopyLink.dataset.url || window.location.href;
      try {
        await navigator.clipboard.writeText(url);
        window.mkoToast("Link da festa copiado!", "success");
      } catch (_e) {
        window.mkoToast("Link: " + url, "info");
      }
    });
  }

  const btnEditNick = document.getElementById("btn-edit-nick");
  if (btnEditNick) {
    btnEditNick.addEventListener("click", async () => {
      const current = (snapshot.me && snapshot.me.nickname) || "";
      const next = prompt("Digite seu novo apelido na festa:", current);
      if (!next || !next.trim() || next.trim() === current) return;
      const { data } = await apiFetch("/me/nickname", {
        method: "POST",
        body: { nickname: next.trim() },
      });
      if (data.ok) {
        document.getElementById("hdr-me-name").textContent = data.nickname;
        if (snapshot.me) snapshot.me.nickname = data.nickname;
        window.mkoToast("Apelido atualizado para " + data.nickname, "success");
      } else {
        window.mkoToast(data.error || "Não foi possível alterar o apelido.", "danger");
      }
    });
  }

  const hostClaimForm = document.getElementById("host-claim-form");
  if (hostClaimForm) {
    hostClaimForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const input = document.getElementById("input-host-code");
      const codeVal = (input.value || "").trim();
      if (!codeVal) return;
      const btn = document.getElementById("btn-claim-host");
      btn.classList.add("is-loading");
      const { data } = await apiFetch("/recover-host", {
        method: "POST",
        body: { recovery_token: codeVal },
      });
      btn.classList.remove("is-loading");
      if (data.ok) {
        input.value = "";
        window.mkoToast(data.message || "Você agora é o Anfitrião!", "success");
        if (data.snapshot) {
          snapshot = data.snapshot;
          renderSnapshot();
        }
      } else {
        window.mkoToast(data.error || "Código de anfitrião inválido.", "danger");
      }
    });
  }

  const hostVolSlider = document.getElementById("host-vol-slider");
  if (hostVolSlider) {
    hostVolSlider.addEventListener("change", async (e) => {
      const v = parseInt(e.target.value, 10);
      const lbl = document.getElementById("host-vol-label");
      if (lbl) lbl.textContent = v + "%";
      await apiFetch("/playback/volume", { method: "POST", body: { volume: v / 100 } });
    });
  }

  const btnHostClearQueue = document.getElementById("btn-host-clear-queue");
  if (btnHostClearQueue) {
    btnHostClearQueue.addEventListener("click", async () => {
      if (!confirm("Limpar todas as músicas da fila?")) return;
      const { data } = await apiFetch("/queue/clear", { method: "POST", body: {} });
      window.mkoToast(data.ok ? "Fila limpa!" : (data.error || "Erro"), data.ok ? "info" : "danger");
    });
  }

  const btnSearchYt = document.getElementById("btn-search-youtube");
  if (btnSearchYt) {
    btnSearchYt.addEventListener("click", () => {
      runSearch(document.getElementById("search-input").value.trim(), "", "youtube");
    });
  }

  // Update enqueue/fav button video_id when user switches version dropdown
  document.addEventListener("change", (e) => {
    const sel = e.target.closest(".js-version-select");
    if (!sel) return;
    const li = sel.closest("li");
    if (!li) return;
    const newVid = sel.value;
    li.querySelectorAll(".js-enqueue-btn, .js-fav-btn").forEach((b) => { b.dataset.vid = newVid; });
  });

  // Delegate enqueue & favorite clicks
  document.addEventListener("click", async (e) => {
    const enqBtn = e.target.closest(".js-enqueue-btn");
    if (enqBtn) {
      enqBtn.classList.add("is-loading");
      enqBtn.disabled = true;
      const duet = (document.getElementById("input-duet") || {}).value || "";
      const kjSinger = (document.getElementById("input-kj-singer") || {}).value || "";
      const { data } = await apiFetch("/queue", {
        method: "POST",
        body: { video_id: enqBtn.dataset.vid, duet_partner: duet.trim(), singer_name: kjSinger.trim() },
      });
      enqBtn.classList.remove("is-loading");
      if (data.ok) {
        const origHtml = enqBtn.innerHTML;
        enqBtn.classList.remove("is-success");
        enqBtn.classList.add("is-primary");
        enqBtn.innerHTML = '<span class="icon"><i class="ph ph-check-circle"></i></span><span>Na fila!</span>';
        setTimeout(() => {
          enqBtn.innerHTML = origHtml;
          enqBtn.classList.remove("is-primary");
          enqBtn.classList.add("is-success");
          enqBtn.disabled = false;
        }, 3500);
        if (data.snapshot) {
          snapshot = data.snapshot;
          renderSnapshot();
        }
        const tvCount = (snapshot.room && snapshot.room.tv_devices_count) || 0;
        const pos = snapshot.my_turn && snapshot.my_turn.position;
        if (tvCount === 0) {
          window.mkoToast("✅ Música na fila! Agora conecte uma TV para começar a tocar.", "info", 5500);
        } else if (pos) {
          window.mkoToast(`✅ Adicionada! Você está na posição #${pos} da fila.`, "success", 3800);
        }
      } else {
        enqBtn.disabled = false;
        window.mkoToast(data.error || "Não foi possível adicionar.", "warning");
      }
      return;
    }

    const favBtn = e.target.closest(".js-fav-btn");
    if (favBtn) {
      const { data } = await apiFetch("/favorites/toggle", {
        method: "POST",
        body: { video_id: favBtn.dataset.vid },
      });
      if (data.ok) {
        if (data.is_favorite) favoriteSet.add(data.video_id);
        else favoriteSet.delete(data.video_id);
        favBtn.querySelector(".icon").classList.toggle("has-text-warning", data.is_favorite);
        window.mkoToast(data.is_favorite ? "Salva nas favoritas!" : "Removida das favoritas.", "info");
      }
      return;
    }

    const moveBtn = e.target.closest(".js-move-queue");
    if (moveBtn) {
      const { data } = await apiFetch("/queue/reorder", {
        method: "POST",
        body: {
          old_index: parseInt(moveBtn.dataset.old, 10),
          new_index: parseInt(moveBtn.dataset.new, 10),
        },
      });
      if (!data.ok) window.mkoToast(data.error || "Não foi possível reordenar.", "warning");
      return;
    }

    const remBtn = e.target.closest(".js-remove-queue");
    if (remBtn) {
      const { data } = await apiFetch("/queue/" + encodeURIComponent(remBtn.dataset.id), {
        method: "DELETE",
      });
      if (data.ok) window.mkoToast(data.message || "Removida.", "info");
      else window.mkoToast(data.error || "Erro ao remover.", "danger");
      return;
    }

    const pbBtn = e.target.closest(".js-playback-btn");
    if (pbBtn) {
      const { data } = await apiFetch("/playback/" + pbBtn.dataset.action, { method: "POST" });
      if (!data.ok) window.mkoToast(data.error || "Ação indisponível.", "warning");
      return;
    }

    const reactBtn = e.target.closest(".js-reaction-btn");
    if (reactBtn) {
      reactBtn.classList.add("is-pulsing");
      setTimeout(() => reactBtn.classList.remove("is-pulsing"), 180);
      socket.emit("send_reaction", { emoji: reactBtn.dataset.emoji });
      window.mkoToast("Reação enviada: " + reactBtn.dataset.emoji, "primary", 1500);
      return;
    }

    const voteBtn = e.target.closest(".js-vote-btn");
    if (voteBtn) {
      const score = parseInt(voteBtn.dataset.score, 10);
      const { data } = await apiFetch("/vote", { method: "POST", body: { score } });
      if (data.ok) {
        window.mkoToast(data.message, "success");
        if (snapshot.now_playing) {
          snapshot.now_playing.my_vote = score;
          snapshot.now_playing.vote_count = data.vote_count;
          snapshot.now_playing.vote_avg = data.vote_avg;
          renderSnapshot();
        }
      } else {
        window.mkoToast(data.error || "Erro ao votar.", "warning");
      }
    }
  });

  // Socket.IO room events
  socket.on("connect", () => {
    const rb = document.getElementById("ws-reconnect-banner");
    if (rb) rb.style.display = "none";
    socket.emit("join_party", { room_code: cfg.roomCode, mode: "participant" });
  });
  socket.on("disconnect", () => {
    const rb = document.getElementById("ws-reconnect-banner");
    if (rb) rb.style.display = "block";
  });
  socket.on("room_snapshot", (data) => {
    if (!data) return;
    // Preserve personal fields if broadcast snapshot had me=null
    const prevMe = snapshot.me;
    const prevFavs = snapshot.favorites;
    const prevVote = snapshot.now_playing && snapshot.now_playing.my_vote;
    const prevPb = snapshot.now_playing && snapshot.now_playing.playback_id;
    snapshot = data;
    if (!snapshot.me) snapshot.me = prevMe;
    if (!snapshot.favorites || !snapshot.favorites.length) snapshot.favorites = prevFavs;
    if (snapshot.now_playing && snapshot.now_playing.playback_id === prevPb && snapshot.now_playing.my_vote == null) {
      snapshot.now_playing.my_vote = prevVote;
    }
    renderSnapshot();
  });
  socket.on("playback_position", (data) => {
    if (!data || !snapshot.now_playing) return;
    snapshot.now_playing.position_seconds = data.position_seconds || 0;
    if (data.duration_seconds) snapshot.now_playing.duration_seconds = data.duration_seconds;
    document.getElementById("stage-elapsed").textContent = fmtTime(snapshot.now_playing.position_seconds);
    const dur = snapshot.now_playing.duration_seconds || 0;
    const pct = dur > 0 ? Math.min(100, (snapshot.now_playing.position_seconds / dur) * 100) : 0;
    document.getElementById("stage-duration").textContent = fmtTime(dur);
    document.getElementById("stage-progress").value = pct;
    const miniFill = document.getElementById("mini-progress-fill");
    if (miniFill) miniFill.style.width = pct + "%";
  });
  socket.on("vote_updated", (data) => {
    if (!data || !snapshot.now_playing) return;
    snapshot.now_playing.vote_count = data.vote_count;
    snapshot.now_playing.vote_avg = data.vote_avg;
    renderSnapshot();
  });
  socket.on("room_notification", (data) => {
    if (data && data.message) window.mkoToast(data.message, data.category || "info");
    if (data && Array.isArray(data.alternatives) && data.alternatives.length) {
      const altBanner = document.getElementById("alt-version-banner");
      if (altBanner) {
        const first = data.alternatives[0];
        altBanner.innerHTML = `
          <div class="is-flex is-justify-content-space-between is-align-items-center is-flex-wrap-wrap" style="gap: 0.5rem;">
            <span class="is-size-7"><strong>Versão alternativa disponível:</strong> ${window.mkoEscape(first.youtube_title || first.version_label)}</span>
            <button type="button" class="button is-small is-success js-enqueue-btn" data-vid="${window.mkoEscape(first.video_id)}">Adicionar alternativa</button>
          </div>`;
        altBanner.style.display = "block";
        setTimeout(() => { altBanner.style.display = "none"; }, 12000);
      }
    }
  });
  socket.on("room_closed", (data) => {
    window.mkoToast((data && data.message) || "Esta festa foi encerrada.", "danger", 8000);
  });

  renderSnapshot();
  loadPopular();
})();

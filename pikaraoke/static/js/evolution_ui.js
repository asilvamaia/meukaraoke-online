/**
 * Meu Karaoke Online — Post-Test Evolution Client UI Module
 * Features (all progressive, zero login, ultra-simple UX):
 *  1. Strict local-only search autocomplete (0 YouTube API cost, min 3 chars)
 *  2. Turn proximity alerts (3 songs / 1 song / next / your turn, deduplicated)
 *  3. Independent karaoke version quality rating modal
 *  4. Non-intrusive user feedback modal
 *  5. Host retrospective generator & privacy toggle (hidden nicknames by default)
 */
(function () {
  "use strict";

  const cfg = window.MKO_ROOM_CONFIG || {};
  const API_BASE = "/api/rooms/" + encodeURIComponent(cfg.roomCode || "");
  const CSRF = cfg.csrfToken || "";
  const STORAGE_KEY_MUTE = "mko-turn-alerts-muted";
  const STORAGE_KEY_SENT = "mko-turn-alerts-sent-" + (cfg.roomCode || "");

  let latestSnapshot = cfg.initialSnapshot || null;
  let lastPlaybackId = null;
  let lastVideoId = null;
  let lastSongTitle = "";

  function apiJson(url, options) {
    const opts = Object.assign({ headers: {} }, options || {});
    opts.headers = Object.assign(
      { "Content-Type": "application/json", "X-CSRF-Token": CSRF },
      opts.headers
    );
    if (opts.body && typeof opts.body !== "string") {
      opts.body = JSON.stringify(opts.body);
    }
    return fetch(url, opts).then(function (r) {
      return r.json().catch(function () { return { ok: false, error: "Erro de resposta." }; });
    });
  }

  function closeModal(id) {
    const el = document.getElementById(id);
    if (el) el.classList.remove("is-active");
  }
  function openModal(id) {
    const el = document.getElementById(id);
    if (el) el.classList.add("is-active");
  }

  // =========================================================================
  // 1. STRICT LOCAL-ONLY AUTOCOMPLETE (Zero YouTube API calls, min 3 chars)
  // =========================================================================
  const searchInput = document.getElementById("search-input");
  const acBox = document.getElementById("search-autocomplete");
  let acTimer = null;
  let acAbort = null;

  function hideAc() {
    if (acBox) {
      acBox.innerHTML = "";
      acBox.style.display = "none";
    }
  }

  if (searchInput && acBox) {
    searchInput.addEventListener("input", function () {
      const q = searchInput.value.trim();
      clearTimeout(acTimer);
      if (q.length < 3 || /^https?:\/\//i.test(q)) {
        hideAc();
        return;
      }
      acTimer = setTimeout(function () {
        if (acAbort) acAbort.abort();
        acAbort = new AbortController();
        fetch(API_BASE + "/autocomplete?q=" + encodeURIComponent(q), { signal: acAbort.signal })
          .then(function (r) { return r.json(); })
          .then(function (data) {
            const list = (data && data.suggestions) || [];
            if (!list.length) {
              hideAc();
              return;
            }
            acBox.innerHTML = "";
            list.forEach(function (item) {
              const btn = document.createElement("button");
              btn.type = "button";
              btn.className = "mko-ac-item";
              const titleSpan = document.createElement("span");
              titleSpan.className = "mko-ac-item-title";
              titleSpan.textContent = item.title || "";
              btn.appendChild(titleSpan);
              if (item.artist) {
                const artSpan = document.createElement("span");
                artSpan.className = "mko-ac-item-artist";
                artSpan.textContent = item.artist;
                btn.appendChild(artSpan);
              }
              btn.addEventListener("click", function () {
                searchInput.value = item.title;
                hideAc();
                const form = document.getElementById("search-form");
                if (form) form.dispatchEvent(new Event("submit", { cancelable: true, bubbles: true }));
              });
              acBox.appendChild(btn);
            });
            acBox.style.display = "block";
          })
          .catch(function () {});
      }, 240);
    });
    const searchForm = document.getElementById("search-form");
    if (searchForm) {
      searchForm.addEventListener("submit", hideAc);
    }
    document.addEventListener("click", function (e) {
      if (!e.target.closest("#search-form")) hideAc();
    });
  }

  // =========================================================================
  // 2. TURN PROXIMITY ALERTS (deduplicated, optional vibration, mutable)
  // =========================================================================
  function getSentAlerts() {
    try { return JSON.parse(sessionStorage.getItem(STORAGE_KEY_SENT) || "{}"); } catch (e) { return {}; }
  }
  function markSent(key) {
    try {
      const m = getSentAlerts();
      m[key] = 1;
      sessionStorage.setItem(STORAGE_KEY_SENT, JSON.stringify(m));
    } catch (e) {}
  }
  function isMuted() {
    try { return localStorage.getItem(STORAGE_KEY_MUTE) === "1"; } catch (e) { return false; }
  }

  function evaluateTurnAlerts(snap) {
    if (!snap || !snap.me || isMuted()) return;
    const myId = snap.me.id;
    const np = snap.now_playing || {};

    if (np.playback_id && np.singer_participant_id === myId) {
      const k = np.playback_id + ":now";
      const sent = getSentAlerts();
      if (!sent[k]) {
        markSent(k);
        if (window.mkoToast) window.mkoToast("🎤 Chegou a sua vez de cantar: " + (np.title || "") + "!", "success", 6000);
        if (navigator.vibrate) try { navigator.vibrate([160, 80, 160]); } catch (e) {}
      }
      return;
    }

    const queue = snap.queue || [];
    const idx = queue.findIndex(function (it) { return it.singer_participant_id === myId; });
    if (idx === -1) return;
    const item = queue[idx];
    const away = idx + 1;
    let stage = null;
    let msg = null;
    if (away === 1) { stage = "next"; msg = "⭐ Você é o próximo! Prepare-se para '" + (item.title || "") + "'."; }
    else if (away === 2) { stage = "1left"; msg = "🎵 Falta 1 música para a sua vez ('" + (item.title || "") + "')."; }
    else if (away === 4) { stage = "3left"; msg = "⏳ Faltam 3 músicas para a sua vez!"; }

    if (stage && msg) {
      const k = (item.id || idx) + ":" + stage;
      const sent = getSentAlerts();
      if (!sent[k]) {
        markSent(k);
        if (window.mkoToast) window.mkoToast(msg, "info", 5000);
        if (stage === "next" && navigator.vibrate) try { navigator.vibrate([100, 60, 100]); } catch (e) {}
      }
    }
  }

  function syncMuteBtn() {
    const b = document.getElementById("btn-toggle-turn-alerts");
    if (!b) return;
    const muted = isMuted();
    b.innerHTML = muted
      ? '<span class="icon"><i class="ph ph-bell-slash"></i></span><span>Avisos off</span>'
      : '<span class="icon"><i class="ph ph-bell-ringing"></i></span><span>Avisos on</span>';
  }
  syncMuteBtn();

  window.addEventListener("mko:snapshot", function (ev) {
    const snap = ev.detail;
    latestSnapshot = snap;
    const np = (snap && snap.now_playing) || {};
    if (np.playback_id && np.video_id) {
      lastPlaybackId = np.playback_id;
      lastVideoId = np.video_id;
      lastSongTitle = np.title || "";
      const btn = document.getElementById("btn-open-rate-version");
      if (btn) btn.style.display = "inline-flex";
    }
    evaluateTurnAlerts(snap);
  });

  // =========================================================================
  // 3. GLOBAL CLICK & SUBMIT DELEGATION (CSP-safe)
  // =========================================================================
  document.addEventListener("click", function (e) {
    if (e.target.closest("#btn-toggle-turn-alerts")) {
      try { localStorage.setItem(STORAGE_KEY_MUTE, isMuted() ? "0" : "1"); } catch (err) {}
      syncMuteBtn();
      if (window.mkoToast) window.mkoToast(isMuted() ? "Avisos de vez silenciados." : "Avisos de vez ativados!", "info", 2500);
      return;
    }
    if (e.target.closest("#btn-open-rate-version")) {
      const lbl = document.getElementById("rate-version-song-label");
      if (lbl) lbl.textContent = lastSongTitle || "Versão atual";
      openModal("rate-version-modal");
      return;
    }
    if (e.target.closest("#btn-open-feedback")) {
      openModal("feedback-modal");
      return;
    }
    if (e.target.closest("#btn-host-retrospective")) {
      const out = document.getElementById("retro-link-box");
      if (out) out.innerHTML = '<p class="is-size-7">Gerando resumo da festa...</p>';
      openModal("retro-modal");
      apiJson(API_BASE + "/retrospective", { method: "POST", body: {} }).then(function (data) {
        if (!out) return;
        if (!data.ok) {
          out.innerHTML = '<p class="has-text-danger is-size-7">' + window.mkoEscape(data.error || "Erro ao gerar retrospectiva.") + "</p>";
          return;
        }
        var namesHidden = !!data.hide_participants;
        out.innerHTML =
          '<p class="is-size-7 mb-2">Link somente leitura (expira em 48h, sem código da festa ou PIN):</p>' +
          '<input class="input is-small mb-2" type="text" readonly value="' + window.mkoEscape(data.url) + '" id="retro-url-input">' +
          '<div class="buttons are-small">' +
            '<a class="button is-primary has-text-weight-bold" href="' + window.mkoEscape(data.url) + '" target="_blank" rel="noopener noreferrer">Abrir Retrospectiva</a>' +
            '<button type="button" class="button is-link is-light" id="btn-copy-retro">Copiar Link</button>' +
            '<button type="button" class="button is-warning is-light" id="btn-toggle-retro-names" data-hidden="' + (namesHidden ? "1" : "0") + '">' +
              (namesHidden ? "Exibir apelidos" : "Ocultar apelidos") +
            "</button>" +
            '<button type="button" class="button is-danger is-light" id="btn-del-retro">Excluir Link</button>' +
          "</div>";
      });
      return;
    }
    if (e.target.closest("#btn-toggle-retro-names")) {
      const btn = e.target.closest("#btn-toggle-retro-names");
      const currentlyHidden = btn.getAttribute("data-hidden") === "1";
      const nextHidden = !currentlyHidden;
      apiJson(API_BASE + "/retrospective/toggle", {
        method: "POST",
        body: { hide_participants: nextHidden },
      }).then(function (data) {
        if (data.ok) {
          btn.setAttribute("data-hidden", data.hide_participants ? "1" : "0");
          btn.textContent = data.hide_participants ? "Exibir apelidos" : "Ocultar apelidos";
          if (window.mkoToast) window.mkoToast(data.hide_participants ? "Apelidos ocultados na retrospectiva." : "Apelidos exibidos na retrospectiva.", "info");
        }
      });
      return;
    }
    if (e.target.closest("#btn-copy-retro")) {
      const inp = document.getElementById("retro-url-input");
      if (inp && navigator.clipboard) {
        navigator.clipboard.writeText(inp.value);
        if (window.mkoToast) window.mkoToast("Link da retrospectiva copiado!", "success");
      }
      return;
    }
    if (e.target.closest("#btn-del-retro")) {
      apiJson(API_BASE + "/retrospective/toggle", { method: "POST", body: { delete: true } }).then(function () {
        closeModal("retro-modal");
        if (window.mkoToast) window.mkoToast("Retrospectiva excluída.", "info");
      });
      return;
    }
    const closeBtn = e.target.closest(".js-mko-modal-close");
    if (closeBtn) {
      const m = closeBtn.closest(".modal");
      if (m) m.classList.remove("is-active");
    }
  });

  // Submit: Rate version
  const rateForm = document.getElementById("rate-version-form");
  if (rateForm) {
    rateForm.addEventListener("submit", function (e) {
      e.preventDefault();
      if (!lastPlaybackId || !lastVideoId) {
        if (window.mkoToast) window.mkoToast("Nenhuma apresentação ativa para avaliar agora.", "warning");
        return;
      }
      const cat = (document.getElementById("rate-version-category") || {}).value || "good";
      const comment = (document.getElementById("rate-version-comment") || {}).value || "";
      apiJson(API_BASE + "/rate-version", {
        method: "POST",
        body: { playback_id: lastPlaybackId, video_id: lastVideoId, category: cat, comment: comment },
      }).then(function (data) {
        if (data.ok) {
          closeModal("rate-version-modal");
          rateForm.reset();
          if (window.mkoToast) window.mkoToast(data.message || "Obrigado pela avaliação!", "success");
        } else {
          if (window.mkoToast) window.mkoToast(data.error || "Não foi possível registrar.", "warning");
        }
      });
    });
  }

  // Submit: User feedback
  const fbForm = document.getElementById("feedback-form");
  if (fbForm) {
    fbForm.addEventListener("submit", function (e) {
      e.preventDefault();
      const cat = (document.getElementById("fb-category") || {}).value || "other";
      const msg = (document.getElementById("fb-message") || {}).value || "";
      const contact = (document.getElementById("fb-contact") || {}).value || "";
      apiJson("/feedback", {
        method: "POST",
        body: { category: cat, message: msg, contact: contact },
      }).then(function (data) {
        if (data.ok) {
          closeModal("feedback-modal");
          fbForm.reset();
          if (window.mkoToast) window.mkoToast(data.message || "Obrigado pelo envio!", "success");
        } else {
          if (window.mkoToast) window.mkoToast(data.error || "Verifique sua mensagem.", "warning");
        }
      });
    });
  }

  if (latestSnapshot) {
    window.dispatchEvent(new CustomEvent("mko:snapshot", { detail: latestSnapshot }));
  }
})();

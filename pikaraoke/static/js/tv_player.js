/* Meu Karaoke Online — Smart TV YouTube IFrame Player Controller */
(function () {
  const cfg = window.MKO_TV_CONFIG;
  const socket = io();

  let ytPlayer = null;
  let ytApiReady = false;
  let tvActivated = false;
  let isMaster = false;
  let snapshot = cfg.initialSnapshot || {};
  let loadedPlaybackId = null;
  let loadedVideoId = null;
  let positionTimer = null;
  let idleSeconds = 0;
  let screensaverActive = false;
  let endingPlaybackId = null;
  let autoplayCheckTimer = null;

  function formatTime(sec) {
    if (!sec || isNaN(sec) || sec < 0) return "00:00";
    const s = Math.floor(sec);
    const m = Math.floor(s / 60);
    const r = s % 60;
    return String(m).padStart(2, "0") + ":" + String(r).padStart(2, "0");
  }

  function tvToast(msg, category) {
    const stack = document.getElementById("tv-toast-stack");
    if (!stack) return;
    const el = document.createElement("div");
    el.className = "notification is-" + (category || "info") + " py-2 px-4 mb-0";
    el.textContent = msg;
    stack.appendChild(el);
    setTimeout(() => el.remove(), 4000);
  }

  function spawnReaction(emoji, sender) {
    const layer = document.getElementById("tv-reactions-layer");
    if (!layer || !emoji) return;
    const bubble = document.createElement("div");
    bubble.className = "tv-reaction-bubble";
    bubble.style.left = (10 + Math.random() * 78) + "vw";
    const em = document.createElement("span");
    em.className = "tv-reaction-emoji";
    em.textContent = emoji;
    bubble.appendChild(em);
    if (sender) {
      const sd = document.createElement("span");
      sd.className = "tv-reaction-sender";
      sd.textContent = sender;
      bubble.appendChild(sd);
    }
    layer.appendChild(bubble);
    setTimeout(() => bubble.remove(), 3300);
  }

  function applyPreferences(prefs) {
    if (!prefs) return;
    // TV screen is always kept in Dark Mode for best stage contrast
    document.documentElement.setAttribute("data-theme", "dark");
    document.getElementById("tv-qr-img").style.display = prefs.hide_qr_code ? "none" : "block";
    document.getElementById("tv-url-block").style.display = prefs.hide_url ? "none" : "block";
    document.getElementById("qr-box").style.display = (prefs.hide_qr_code && prefs.hide_url) ? "none" : "flex";
    const tvLogo = document.getElementById("tv-logo");
    if (tvLogo) tvLogo.style.display = prefs.hide_logo ? "none" : "inline-flex";
    document.getElementById("tv-clock").style.display = prefs.show_splash_clock ? "inline-flex" : "none";

    const bgVideo = document.getElementById("bg-video");
    const palcoFx = document.getElementById("palco-stage-fx");
    const choice = prefs.bg_video_choice || "palco_microfone_4k.mp4";
    if (prefs.disable_bg_video) {
      bgVideo.pause();
      bgVideo.style.display = "none";
      if (palcoFx) palcoFx.style.display = "none";
    } else if (choice === "palco_lilas_dourado") {
      bgVideo.pause();
      bgVideo.style.display = "none";
      if (palcoFx) palcoFx.style.display = "block";
    } else if (cfg.bgVideos.length) {
      if (palcoFx) palcoFx.style.display = "none";
      bgVideo.style.display = "block";
      const match = cfg.bgVideos.find((v) => v.filename === choice && v.filename.endsWith(".mp4")) || cfg.bgVideos.find((v) => v.filename.endsWith(".mp4"));
      if (match && bgVideo.getAttribute("src") !== match.url) {
        bgVideo.setAttribute("src", match.url);
      }
      if (match && bgVideo.paused) {
        bgVideo.play().catch(() => {});
      }
    }
  }

  function renderPodium(rankings) {
    const container = document.getElementById("tv-podium");
    if (!container) return;
    container.innerHTML = "";
    const top = (rankings || []).slice(0, 3);
    const medals = ["🥇", "🥈", "🥉"];
    top.forEach((r, idx) => {
      const div = document.createElement("div");
      div.className = "podium-chip rank-" + (idx + 1);
      const scoreText = r.avg_audience_score != null
        ? `Plateia ${r.avg_audience_score}/10`
        : `${r.total_points} pts`;
      div.innerHTML =
        `<div style="font-size:1.4rem;">${medals[idx]}</div>` +
        `<div class="has-text-weight-bold"></div>` +
        `<div class="is-size-7 has-text-warning">${r.songs_sung} música(s) &bull; ${scoreText}</div>`;
      div.querySelector(".has-text-weight-bold").textContent = r.singer;
      container.appendChild(div);
    });
  }

  function updateOverlays() {
    const np = snapshot.now_playing || {};
    const prefs = snapshot.preferences || {};
    applyPreferences(prefs);
    renderPodium(snapshot.rankings || []);
    const pCountEl = document.getElementById("tv-participants-count");
    if (pCountEl && snapshot.room && snapshot.room.participants_count != null) {
      pCountEl.textContent = snapshot.room.participants_count;
    }

    const playing = Boolean(np.is_playing && np.video_id);
    document.getElementById("tv-idle-center").style.display = playing ? "none" : "flex";
    document.getElementById("yt-container").style.display = playing ? "block" : "none";

    const npBox = document.getElementById("now-playing-box");
    if (playing && !prefs.hide_overlay) {
      npBox.style.display = "block";
      document.getElementById("np-song").textContent = np.title || "";
      const singerLabel = np.duet_partner_name
        ? `${np.singer_name} & ${np.duet_partner_name}`
        : (np.singer_name || "");
      document.getElementById("np-singer").textContent = singerLabel;
    } else {
      npBox.style.display = "none";
    }

    const upBox = document.getElementById("up-next-box");
    if (np.up_next && !prefs.hide_overlay) {
      upBox.style.display = "block";
      document.getElementById("up-next-song").textContent = np.up_next.title || "";
      const nextSinger = np.up_next.duet_partner_name
        ? `${np.up_next.singer_name} & ${np.up_next.duet_partner_name}`
        : (np.up_next.singer_name || "");
      document.getElementById("up-next-singer").textContent = nextSinger;
    } else {
      upBox.style.display = "none";
    }

    if (playing) {
      idleSeconds = 0;
      hideScreensaver();
    }
  }

  function showStageCall(singer, duet, title) {
    return new Promise((resolve) => {
      const banner = document.getElementById("stage-call-banner");
      document.getElementById("stage-call-singer").textContent = duet ? `${singer} & ${duet}` : (singer || "");
      document.getElementById("stage-call-song").textContent = title || "";
      banner.classList.add("is-showing");
      banner.style.display = "flex";
      const delayMs = Math.max(1500, ((snapshot.preferences && snapshot.preferences.splash_delay) || 3) * 1000);
      setTimeout(() => {
        banner.style.display = "none";
        banner.classList.remove("is-showing");
        resolve();
      }, delayMs);
    });
  }

  async function runScoreOverlay(funScore, audienceScore, voteCount) {
    const prefs = snapshot.preferences || {};
    if (prefs.disable_score || prefs.score_mode === "off") return;
    const audEl = document.getElementById("score-audience-badge");
    if (audienceScore != null && voteCount > 0) {
      audEl.textContent = `⭐ Nota da Plateia: ${audienceScore}/10 (${voteCount} voto${voteCount > 1 ? "s" : ""})`;
      audEl.style.display = "block";
    } else {
      audEl.style.display = "none";
    }
    if (typeof window.startScore === "function") {
      try {
        await window.startScore(cfg.staticBase);
      } catch (_e) {}
    }
  }

  function ensureYouTubePlayer(videoId) {
    if (!ytApiReady || !tvActivated) return;
    if (ytPlayer) {
      ytPlayer.loadVideoById(videoId);
      const vol = Math.round(((snapshot.now_playing && snapshot.now_playing.volume) || 0.85) * 100);
      ytPlayer.setVolume(vol);
      return;
    }
    ytPlayer = new YT.Player("yt-player", {
      videoId: videoId,
      playerVars: {
        autoplay: 1,
        controls: 1,
        rel: 0,
        modestbranding: 1,
        playsinline: 1,
        fs: 1,
        origin: window.location.origin,
      },
      events: {
        onReady: function (e) {
          const vol = Math.round(((snapshot.now_playing && snapshot.now_playing.volume) || 0.85) * 100);
          e.target.setVolume(vol);
          e.target.playVideo();
        },
        onStateChange: function (e) {
          const unblockBtn = document.getElementById("btn-unblock-audio");
          if (e.data === YT.PlayerState.PLAYING) {
            if (unblockBtn) unblockBtn.style.display = "none";
            if (autoplayCheckTimer) { clearTimeout(autoplayCheckTimer); autoplayCheckTimer = null; }
          } else if (e.data === YT.PlayerState.ENDED) {
            handleTrackEnded();
          }
        },
        onError: function (e) {
          const code = e.data;
          tvToast("Vídeo indisponível no YouTube (código " + code + "). Pulando...", "warning");
          if (isMaster && loadedPlaybackId) {
            const pid = loadedPlaybackId;
            const vid = loadedVideoId;
            loadedPlaybackId = null;
            loadedVideoId = null;
            socket.emit("tv_playback_error", {
              playback_id: pid,
              video_id: vid,
              error_code: code,
            });
          }
        },
      },
    });
  }

  async function handleTrackEnded() {
    if (!loadedPlaybackId || endingPlaybackId === loadedPlaybackId) return;
    const finishedId = loadedPlaybackId;
    endingPlaybackId = finishedId;
    const np = snapshot.now_playing || {};
    const funScore = Math.max(1, Math.min(99, Math.floor(Math.pow(Math.random(), 0.5) * 99)));
    await runScoreOverlay(funScore, np.vote_avg, np.vote_count || 0);
    if (isMaster) {
      socket.emit("tv_song_ended", {
        playback_id: finishedId,
        reason: "complete",
        fun_score: funScore,
      });
    }
  }

  async function syncPlaybackFromSnapshot() {
    updateOverlays();
    const np = snapshot.now_playing || {};
    if (!tvActivated) return;

    if (!np.is_playing || !np.video_id) {
      loadedPlaybackId = null;
      loadedVideoId = null;
      if (ytPlayer && typeof ytPlayer.stopVideo === "function") {
        ytPlayer.stopVideo();
      }
      return;
    }

    if (np.playback_id !== loadedPlaybackId) {
      loadedPlaybackId = np.playback_id;
      loadedVideoId = np.video_id;
      endingPlaybackId = null;
      await showStageCall(np.singer_name, np.duet_partner_name, np.title);
      if (loadedPlaybackId === np.playback_id) {
        ensureYouTubePlayer(np.video_id);
        if (autoplayCheckTimer) clearTimeout(autoplayCheckTimer);
        autoplayCheckTimer = setTimeout(() => {
          if (ytPlayer && typeof ytPlayer.getPlayerState === "function") {
            const st = ytPlayer.getPlayerState();
            if (st === -1 || st === 5) {
              const btn = document.getElementById("btn-unblock-audio");
              if (btn) btn.style.display = "inline-flex";
            }
          }
        }, 3500);
      }
    } else if (ytPlayer && typeof ytPlayer.getPlayerState === "function") {
      if (np.is_paused && ytPlayer.getPlayerState() === YT.PlayerState.PLAYING) {
        ytPlayer.pauseVideo();
      } else if (!np.is_paused && ytPlayer.getPlayerState() === YT.PlayerState.PAUSED) {
        ytPlayer.playVideo();
      }
    }
  }

  function startPositionReporter() {
    if (positionTimer) clearInterval(positionTimer);
    positionTimer = setInterval(() => {
      // Clock update
      const clockEl = document.getElementById("tv-clock");
      if (clockEl && clockEl.style.display !== "none") {
        clockEl.textContent = new Date().toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit" });
      }
      // Screensaver timer when idle
      const np = snapshot.now_playing || {};
      const ssTimeout = (snapshot.preferences && snapshot.preferences.screensaver_timeout) || 0;
      if (!np.is_playing && ssTimeout > 0) {
        idleSeconds += 1;
        if (idleSeconds >= ssTimeout && !screensaverActive) {
          showScreensaver();
        }
      }
      // Report YouTube player position
      if (ytPlayer && loadedPlaybackId && typeof ytPlayer.getCurrentTime === "function") {
        const cur = ytPlayer.getCurrentTime() || 0;
        const dur = ytPlayer.getDuration() || (np.duration_seconds || 0);
        document.getElementById("np-timer").textContent = formatTime(cur) + " / " + formatTime(dur);
        if (isMaster && ytPlayer.getPlayerState() === YT.PlayerState.PLAYING) {
          socket.emit("tv_playback_position", {
            playback_id: loadedPlaybackId,
            position: cur,
            duration: dur > 0 ? dur : null,
          });
        }
      }
    }, 1000);
  }

  function showScreensaver() {
    screensaverActive = true;
    const ss = document.getElementById("screensaver");
    if (ss) ss.style.visibility = "visible";
    if (typeof window.startScreensaver === "function") window.startScreensaver();
  }

  function hideScreensaver() {
    if (!screensaverActive) return;
    screensaverActive = false;
    const ss = document.getElementById("screensaver");
    if (ss) ss.style.visibility = "hidden";
    if (typeof window.stopScreensaver === "function") window.stopScreensaver();
  }

  window.onYouTubeIframeAPIReady = function () {
    ytApiReady = true;
    syncPlaybackFromSnapshot();
  };

  socket.on("connect", () => {
    const rb = document.getElementById("tv-reconnect-badge");
    if (rb) rb.style.display = "none";
    socket.emit("join_party", { room_code: cfg.roomCode, mode: "tv" }, (res) => {
      if (!res || !res.ok) {
        tvToast((res && res.error) || "Erro ao conectar TV.", "danger");
      }
    });
  });

  socket.on("disconnect", () => {
    const rb = document.getElementById("tv-reconnect-badge");
    if (rb) rb.style.display = "inline-flex";
  });

  const btnUnblock = document.getElementById("btn-unblock-audio");
  if (btnUnblock) {
    btnUnblock.addEventListener("click", () => {
      btnUnblock.style.display = "none";
      if (ytPlayer && typeof ytPlayer.playVideo === "function") {
        ytPlayer.unMute && ytPlayer.unMute();
        ytPlayer.playVideo();
      }
    });
  }

  socket.on("tv_role", (data) => {
    isMaster = Boolean(data && data.is_master);
    const badge = document.getElementById("tv-role-badge");
    badge.style.display = "inline-flex";
    badge.textContent = isMaster ? "TV Principal" : "TV Secundária";
    badge.className = isMaster ? "tag is-success is-light is-small" : "tag is-info is-light is-small";
  });

  socket.on("room_snapshot", (data) => {
    snapshot = data || snapshot;
    syncPlaybackFromSnapshot();
  });

  socket.on("playback_command", (data) => {
    if (!ytPlayer || !data) return;
    if (data.command === "pause") ytPlayer.pauseVideo();
    else if (data.command === "play") ytPlayer.playVideo();
    else if (data.command === "restart") {
      ytPlayer.seekTo(0, true);
      ytPlayer.playVideo();
    } else if (data.command === "volume" && typeof data.volume === "number") {
      ytPlayer.setVolume(Math.round(data.volume * 100));
    }
  });

  socket.on("tv_reaction", (data) => {
    if (data && data.emoji) spawnReaction(data.emoji, data.sender);
  });

  socket.on("room_notification", (data) => {
    if (data && data.message) tvToast(data.message, data.category);
  });

  socket.on("room_closed", (data) => {
    tvToast((data && data.message) || "Festa encerrada.", "danger");
    if (ytPlayer && typeof ytPlayer.stopVideo === "function") ytPlayer.stopVideo();
  });

  function activateTvScreen() {
    const modal = document.getElementById("permissions-modal");
    if (modal) modal.classList.remove("is-active");
    if (tvActivated) return;
    tvActivated = true;
    // Automatically request fullscreen on first interaction (fails silently if blocked)
    if (!document.fullscreenElement && document.documentElement.requestFullscreen) {
      document.documentElement.requestFullscreen().catch(() => {});
    }
    const bgVideo = document.getElementById("bg-video");
    if (bgVideo && bgVideo.getAttribute("src")) bgVideo.play().catch(() => {});
    syncPlaybackFromSnapshot();
    startPositionReporter();
  }

  const btnActivateTv = document.getElementById("btn-activate-tv");
  if (btnActivateTv) {
    btnActivateTv.addEventListener("click", activateTvScreen);
  }

  // Smart TV remote support: pressing Enter / OK / Space activates sound or unblocks audio
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" && e.key !== " " && e.keyCode !== 13 && e.keyCode !== 23) return;
    const modal = document.getElementById("permissions-modal");
    if (modal && modal.classList.contains("is-active")) {
      e.preventDefault();
      activateTvScreen();
      return;
    }
    if (btnUnblock && btnUnblock.style.display !== "none") {
      e.preventDefault();
      btnUnblock.click();
    }
  });

  document.getElementById("btn-fullscreen").addEventListener("click", () => {
    if (!document.fullscreenElement) {
      document.documentElement.requestFullscreen && document.documentElement.requestFullscreen().catch(() => {});
    } else {
      document.exitFullscreen && document.exitFullscreen().catch(() => {});
    }
  });

  updateOverlays();
})();

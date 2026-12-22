/* Meu Karaokê Online — Smooth 60fps Brand Screensaver */
(function () {
  let x = 40;
  let y = 40;
  let dirX = 1;
  let dirY = 1;
  const speed = 1.15;
  const accents = [
    { border: "#b98af7", glow: "rgba(185, 138, 247, 0.32)" },
    { border: "#ffe16d", glow: "rgba(255, 225, 109, 0.28)" },
    { border: "#ffc7d8", glow: "rgba(255, 199, 216, 0.30)" },
    { border: "#72c5a8", glow: "rgba(114, 197, 168, 0.30)" },
  ];
  let colorIdx = 0;
  let animationId = null;
  let animationRunning = false;

  function applyNextAccent(dvd) {
    colorIdx = (colorIdx + 1) % accents.length;
    const acc = accents[colorIdx];
    dvd.style.borderColor = acc.border;
    dvd.style.boxShadow = `0 18px 48px rgba(0, 0, 0, 0.55), 0 0 28px ${acc.glow}`;
  }

  function animate() {
    if (!animationRunning) return;
    const dvd = document.getElementById("dvd");
    if (!dvd) return;

    const maxW = Math.max(0, window.innerWidth - dvd.offsetWidth);
    const maxH = Math.max(0, window.innerHeight - dvd.offsetHeight);

    x += dirX * speed;
    y += dirY * speed;

    let bounced = false;
    if (x <= 0) {
      x = 0;
      dirX = 1;
      bounced = true;
    } else if (x >= maxW) {
      x = maxW;
      dirX = -1;
      bounced = true;
    }
    if (y <= 0) {
      y = 0;
      dirY = 1;
      bounced = true;
    } else if (y >= maxH) {
      y = maxH;
      dirY = -1;
      bounced = true;
    }

    if (bounced) applyNextAccent(dvd);
    dvd.style.transform = `translate3d(${x}px, ${y}px, 0)`;
    animationId = window.requestAnimationFrame(animate);
  }

  window.startScreensaver = function () {
    if (animationRunning) return;
    animationRunning = true;
    const dvd = document.getElementById("dvd");
    if (dvd) {
      const acc = accents[colorIdx];
      dvd.style.borderColor = acc.border;
      dvd.style.boxShadow = `0 18px 48px rgba(0, 0, 0, 0.55), 0 0 28px ${acc.glow}`;
    }
    animationId = window.requestAnimationFrame(animate);
  };

  window.stopScreensaver = function () {
    animationRunning = false;
    if (animationId != null) {
      window.cancelAnimationFrame(animationId);
      animationId = null;
    }
  };
})();

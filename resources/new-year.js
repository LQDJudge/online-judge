/* global createFireworks */
const seasonCelebration = (() => {
  const button = document.getElementById('season-toggle');
  const yearText = button.dataset.year;
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  let sheet, raf, timeout;
  function stop() {
    cancelAnimationFrame(raf);
    clearTimeout(timeout);
    sheet?.remove();
    sheet = null;
  }
  function celebrate() {
    stop();
    if (reduced.matches || document.hidden || !document.body.hasAttribute('data-season')) return;
    sheet = document.createElement('div');
    sheet.className = 'ny-show';
    sheet.innerHTML =
      '<canvas aria-hidden="true"></canvas><div class="wish"></div><div class="year"></div>';
    sheet.querySelector('.wish').textContent = button.dataset.wish;
    document.body.append(sheet);
    timeout = setTimeout(stop, 6200);
    sheet.setAttribute('role', 'status');
    const canvas = sheet.querySelector('canvas');
    sheet.querySelector('.year').textContent = yearText;
    const festival = makeFestival(sheet, canvas);
    const mask = document.createElement('canvas');
    const year = sheet.querySelector('.year');
    mask.width = 520;
    mask.height = 260;
    const pen = mask.getContext('2d');
    pen.font = '900 230px Arial,sans-serif';
    pen.textBaseline = 'middle';
    pen.textAlign = 'center';
    pen.letterSpacing = '-12px';
    pen.fillText(yearText, 260, 130, 520);
    const pixels = pen.getImageData(0, 0, 520, 260).data;
    const sparks = [];
    for (let y = 0; y < 260; y += 5)
      for (let x = 0; x < 520; x += 5) {
        if (pixels[(y * 520 + x) * 4 + 3])
          sparks.push([x - 260, y - 130, Math.random() * 6.28, Math.random()]);
      }
    const start = performance.now();
    let last = -100;
    const ink = getComputedStyle(sheet).getPropertyValue('--lemon');
    function draw(now) {
      const t = (now - start) / 1000;
      if (t >= 6) return stop();
      raf = requestAnimationFrame(draw);
      if (now - last < 30) return;
      last = now;
      festival(t);
      if (t < 1.3 || t > 2.85) return;
      const ctx = canvas.getContext('2d');
      const size = parseFloat(getComputedStyle(year).fontSize) / 230;
      const cx = innerWidth / 2,
        cy = year.offsetTop + year.offsetHeight / 2 + 18 * size;
      const fade = Math.min(1, (2.85 - t) * 2, (t - 1.3) * 2);
      ctx.fillStyle = ink;
      for (const [x, y, a, s] of sparks) {
        const r = Math.max(0, 1 - (t - 1.3) / (0.7 + 0.55 * s)) ** 2 * (200 + 250 * s) * size;
        ctx.globalAlpha = fade * (0.55 + 0.45 * Math.sin(a + t * 8));
        ctx.fillRect(cx + x * size + r * Math.cos(a), cy + y * size + r * Math.sin(a), 2, 2);
      }
      ctx.globalAlpha = 1;
    }
    raf = requestAnimationFrame(draw);
  }
  document.addEventListener('visibilitychange', stop);
  reduced.addEventListener?.('change', stop);
  window.addEventListener('pagehide', stop);
  return { play: celebrate, stop };
})();
function makeFestival(sheet, c) {
  return createFireworks(c, sheet, [
    [0.9, 0.29, 0.34, 0.2, 'gold'],
    [1.13, 0.72, 0.26, 0.18, 'mint'],
    [1.56, 0.54, 0.2, 0.14, 'rose'],
    [1.86, 0.14, 0.47, 0.13, 'ice'],
    [2.11, 0.85, 0.39, 0.16, 'lilac'],
    [2.49, 0.43, 0.32, 0.23, 'gold'],
    [2.61, 0.62, 0.4, 0.16, 'mint'],
    [3.2, 0.15, 0.28, 0.19, 'mint'],
    [3.48, 0.89, 0.25, 0.22, 'gold'],
    [4.02, 0.32, 0.15, 0.13, 'rose'],
    [4.15, 0.71, 0.19, 0.15, 'ice'],
  ]);
}

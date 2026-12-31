const seasonCelebration = (function() {
  'use strict';

  const button = document.getElementById('season-toggle');

  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  let celebration;
  let treeBounce;
  let endTimer;

  function stopCelebration() {
    clearTimeout(endTimer);
    if (treeBounce) treeBounce.cancel();
    if (celebration) celebration.remove();
    celebration = null;
    treeBounce = null;
  }

  function celebrate() {
    if (document.hidden) return;
    const rect = button.getBoundingClientRect();
    const x = rect.left + rect.width / 2;
    const y = rect.top + rect.height / 2;
    celebration = document.createElement('div');
    celebration.className = 'christmas-celebration';
    const message = document.createElement('div');
    message.className = 'christmas-wish';
    message.setAttribute('role', 'status');
    message.textContent = button.dataset.wish;
    celebration.appendChild(message);
    document.body.appendChild(celebration);
    const width = message.offsetWidth;
    message.style.left = Math.max(8, Math.min(x - width / 2, innerWidth - width - 8)) + 'px';
    endTimer = setTimeout(stopCelebration, 2700);
    if (reducedMotion.matches || !button.animate) return;

    treeBounce = button.querySelector('svg').animate([
      { transform: 'scale(1)' },
      { transform: 'scale(.85, .78) rotate(-8deg)' },
      { transform: 'scale(1.22) rotate(8deg)' },
      { transform: 'scale(1.06) rotate(-4deg)' },
      { transform: 'scale(1)' }
    ], { duration: 640, easing: 'ease-in-out' });
    message.animate([
      { opacity: 0, transform: 'translateY(-12px) scale(.8)' },
      { opacity: 1, transform: 'translateY(3px) scale(1.04)', offset: .14 },
      { opacity: 1, transform: 'none', offset: .22 },
      { opacity: 1, transform: 'none', offset: .82 },
      { opacity: 0, transform: 'translateY(-8px)' }
    ], { duration: 2450, delay: 180, fill: 'both' });

    // A short fan of stars from the tree, followed by a dusting of snow.
    const compact = innerWidth < 800 || navigator.hardwareConcurrency <= 4;
    const stars = compact ? 10 : 18;
    const flakes = compact ? 12 : 26;
    for (let i = 0; i < stars + flakes; i++) {
      const star = i < stars;
      const item = document.createElement('i');
      item.className = star ? 'christmas-star' : 'christmas-flurry';
      item.setAttribute('aria-hidden', 'true');
      const size = star ? 8 + Math.random() * 11 : 3 + Math.random() * 4;
      item.style.width = item.style.height = size + 'px';
      item.style.left = (star ? x - size / 2 : Math.random() * innerWidth) + 'px';
      item.style.top = (star ? y : Math.random() * innerHeight * .52) + 'px';
      celebration.appendChild(item);
      const angle = (i / stars) * Math.PI;
      const reach = (compact ? 145 : 195) * (.65 + Math.random() * .45);
      const dx = star ? Math.cos(angle) * reach : Math.random() * 70 - 35;
      const dy = star ? Math.sin(angle) * reach * .65 : 35 + Math.random() * 75;
      item.animate([
        { transform: 'scale(0)', opacity: 0 },
        { transform: 'translate(' + dx * .7 + 'px,' + dy * .4 + 'px) rotate(65deg)', opacity: star ? 1 : .65, offset: .38 },
        { transform: 'translate(' + dx + 'px,' + (dy + 58) + 'px) rotate(165deg) scale(.25)', opacity: 0 }
      ], {
        duration: (star ? 850 : 1600) + Math.random() * 350,
        delay: 100 + Math.random() * (star ? 180 : 500),
        fill: 'both'
      });
    }
  }

  document.addEventListener('visibilitychange', stopCelebration);
  if (reducedMotion.addEventListener) reducedMotion.addEventListener('change', stopCelebration);

  return {play: celebrate, stop: stopCelebration};
})();

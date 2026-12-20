(function() {
  'use strict';

  const button = document.getElementById('christmas-tree');
  if (!button) return;

  const savedEffect = document.currentScript.dataset.effect;
  const greeting = document.getElementById('christmas-greeting');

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

  async function post(state) {
    const response = await fetch(button.dataset.url, {
      method: 'POST',
      headers: { 'X-CSRFToken': button.dataset.csrf },
      body: new URLSearchParams({ state })
    });
    if (!response.ok) throw new Error(response.status);
    return response.json();
  }

  // Send the greeting request only in a browser, never during template rendering.
  async function greet() {
    greeting.querySelector('button').addEventListener('click', () => greeting.remove());
    document.addEventListener('keydown', function(event) {
      if (event.key === 'Escape') greeting.remove();
    });
    try {
      if ((await post('greet')).show) {
        greeting.hidden = false;
        setTimeout(() => greeting.remove(), 6500);
      }
    } catch (error) {
      greeting.remove();
    }
  }

  const ready = greeting ? greet() : Promise.resolve();

  button.addEventListener('click', async function() {
    const enable = button.getAttribute('aria-pressed') !== 'true';
    stopCelebration();
    button.disabled = true;
    if (greeting) greeting.remove();
    try {
      await ready;
      const result = await post(enable ? 'on' : 'off');
      const active = result.christmas_mode;
      if (active) {
        document.documentElement.style.setProperty('--christmas-wallpaper',
          result.christmas_url ? 'url(' + JSON.stringify(result.christmas_url) + ')' : 'none');
      }
      document.body.toggleAttribute('data-christmas', active);
      button.setAttribute('aria-pressed', String(active));
      button.title = active ? button.dataset.restore : button.dataset.enable;
      window.DYNAMIC_EFFECT = active ? 'snow' : savedEffect;
      window.dispatchEvent(new CustomEvent('dynamic-effect-change', { detail: result }));
      if (active) celebrate();
    } catch (error) {
      alert(button.dataset.error);
    } finally {
      button.disabled = false;
    }
  });
})();

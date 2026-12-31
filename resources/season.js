/* global seasonCelebration */
(function () {
  'use strict';
  const button = document.getElementById('season-toggle');
  if (!button) return;
  const { effect: savedEffect, seasonEffect, greet } = document.currentScript.dataset;
  const greeting = document.getElementById('christmas-greeting');
  const animation = typeof seasonCelebration === 'undefined' ? null : seasonCelebration;

  async function post(state) {
    const response = await fetch(button.dataset.url, {
      method: 'POST',
      headers: { 'X-CSRFToken': button.dataset.csrf },
      body: new URLSearchParams({ state }),
    });
    if (!response.ok) throw new Error(response.status);
    return response.json();
  }

  async function showGreeting() {
    if (greet !== '1') return;
    try {
      if (!(await post('greet')).show || button.disabled) return;
      if (!greeting) {
        animation?.play();
        return;
      }
      greeting.hidden = false;
      greeting.querySelector('button').addEventListener('click', () => greeting.remove());
      setTimeout(() => greeting.remove(), 6500);
    } catch {
      greeting?.remove();
    }
  }

  const ready = showGreeting();
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      greeting?.remove();
      animation?.stop();
    }
  });

  button.addEventListener('click', async function () {
    const enable = button.getAttribute('aria-pressed') !== 'true';
    animation?.stop();
    button.disabled = true;
    if (greeting) greeting.remove();
    try {
      await ready;
      const result = await post(enable ? 'on' : 'off');
      const active = result.seasonal_mode;
      if (active) {
        document.documentElement.style.setProperty(
          '--seasonal-wallpaper',
          result.seasonal_url ? 'url(' + JSON.stringify(result.seasonal_url) + ')' : 'none',
        );
      }
      document.body.toggleAttribute('data-season', active);
      button.setAttribute('aria-pressed', String(active));
      button.title = active ? button.dataset.restore : button.dataset.enable;
      window.DYNAMIC_EFFECT = active ? seasonEffect : savedEffect;
      window.dispatchEvent(new CustomEvent('dynamic-effect-change', { detail: result }));
      if (active) animation?.play();
    } catch (error) {
      alert(button.dataset.error);
    } finally {
      button.disabled = false;
    }
  });
})();

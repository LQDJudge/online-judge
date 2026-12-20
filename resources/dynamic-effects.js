(function() {
  'use strict';

  var motionQuery = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;
  var overrideKey = 'dynamic-effects-motion-override';
  var motionOverride = false;
  try {
    motionOverride = localStorage.getItem(overrideKey) === 'true';
  } catch (error) {
    // Storage may be unavailable; the override still works for this page.
  }
  var light = !window.DYNAMIC_EFFECT_DARK;
  var particleInstance;
  var container;
  var libraryPromise;
  var refreshQueue = Promise.resolve();
  var refreshVersion = 0;

  function setStatus(state) {
    var status = document.getElementById('dynamic-effect-status');
    if (status) {
      status.textContent = status.getAttribute('data-' + state) || '';
    }
    var override = document.getElementById('dynamic-effect-motion-override');
    if (override) {
      override.hidden = !(motionQuery && motionQuery.matches);
      override.querySelector('input').checked = motionOverride;
    }
    var retry = document.getElementById('dynamic-effect-retry-wrapper');
    if (retry) retry.hidden = state !== 'failed';
  }

  function clamp(value, min, max) {
    return Math.max(min, Math.min(max, value));
  }

  function getPerformanceProfile() {
    var ratio = window.innerWidth < 800 ? 0.6 : 1;
    var cores = navigator.hardwareConcurrency;
    var memory = navigator.deviceMemory;
    var dpr = window.devicePixelRatio || 1;
    var viewportArea = (window.innerWidth * window.innerHeight) / 1000000;

    if (cores && cores <= 2) {
      ratio *= 0.55;
    } else if (cores && cores <= 4) {
      ratio *= 0.75;
    }

    if (memory && memory <= 2) {
      ratio *= 0.65;
    } else if (memory && memory <= 4) {
      ratio *= 0.8;
    }

    if (dpr >= 2.5) {
      ratio *= 0.75;
    } else if (dpr >= 2) {
      ratio *= 0.85;
    }

    if (viewportArea >= 2.5) {
      ratio *= 0.8;
    } else if (viewportArea >= 1.5) {
      ratio *= 0.9;
    }

    return {
      particleRatio: clamp(ratio, 0.3, 1),
      fpsLimit: ratio < 0.65 ? 24 : 30
    };
  }

  var performanceProfile = getPerformanceProfile();

  function scaleParticleCount(value, minimum) {
    return Math.max(Math.ceil(minimum * (window.innerWidth < 800 ? 0.6 : 1)), Math.round(value * performanceProfile.particleRatio));
  }

  function ensureLibrary() {
    if (typeof tsParticles !== 'undefined') return Promise.resolve();
    if (!libraryPromise) {
      libraryPromise = new Promise(function(resolve, reject) {
        var script = document.createElement('script');
        var timeout = setTimeout(function() { fail(); }, 15000);
        function fail() {
          clearTimeout(timeout);
          script.remove();
          reject(new Error('Unable to load particle effects'));
        }
        script.src = window.DYNAMIC_EFFECT_LIBRARY;
        script.onerror = fail;
        script.onload = function() {
          clearTimeout(timeout);
          if (typeof tsParticles === 'undefined') fail();
          else resolve();
        };
        document.head.appendChild(script);
      }).catch(function(error) {
        libraryPromise = null;
        throw error;
      });
    }
    return libraryPromise;
  }

  function fallingCharacters(count, colors, chars, speed, minOpacity) {
    return {
      number: { value: count },
      color: { value: colors },
      shape: { type: 'char', options: { char: { value: chars, font: 'Segoe UI Emoji', weight: 400 } } },
      opacity: { value: { min: minOpacity, max: 0.9 } },
      size: { value: { min: 8, max: 14 } },
      move: { enable: true, speed: speed, direction: 'bottom', straight: true, outModes: { default: 'out' } },
      rotate: {
        value: { min: 0, max: 360 },
        direction: 'random',
        animation: { enable: true, speed: 2 }
      }
    };
  }

  function particleOptions(effect) {
    switch (effect) {
      case 'snowflakes':
        return fallingCharacters(scaleParticleCount(25, 12),
          light ? ['#548ebd', '#74abd4', '#4787b9'] : ['#87CEEB', '#B0E0E6', '#ADD8E6', '#E0FFFF'],
          ['❄', '❅', '❆', '✻'], 0.5, 0.4);
      case 'cherry_blossoms':
        return fallingCharacters(scaleParticleCount(20, 10),
          light ? ['#cf4b79', '#de6092', '#c73f6f'] : ['#ffb7c5', '#ffc0cb', '#ff69b4', '#ffaec9'],
          ['❀', '✿', '❁', '✾'], 0.4, 0.5);
      case 'rain':
        return {
          number: { value: scaleParticleCount(85, 32) },
          color: { value: light ? ['#386891', '#4079a2', '#376d90'] : ['#87CEEB', '#B0E0E6', '#ADD8E6', '#6eb5ff'] },
          shape: {
            type: 'char',
            options: {
              char: {
                value: ['|'],
                font: 'monospace',
                weight: 400
              }
            }
          },
          opacity: { value: light ? { min: 0.4, max: 0.7 } : { min: 0.3, max: 0.6 } },
          size: { value: { min: 6, max: 12 } },
          move: {
            enable: true,
            speed: 2.5,
            direction: 'bottom',
            straight: true,
            outModes: { default: 'out' }
          }
        };
      case 'fireflies':
        return {
          number: { value: scaleParticleCount(40, 18) },
          color: { value: light ? ['#cb7e0e', '#e3a01c', '#d98428'] : ['#ffff66', '#ffd700', '#ffa500', '#ffb347', '#ffe135'] },
          shape: { type: 'circle' },
          opacity: {
            value: { min: 0.1, max: 1 },
            animation: { enable: true, speed: 1.5, minimumValue: 0.1, sync: false }
          },
          size: { value: { min: 2, max: 4 } },
          move: {
            enable: true,
            speed: 0.5,
            direction: 'none',
            outModes: { default: 'bounce' },
            random: true
          },
          shadow: {
            enable: true,
            color: '#ffa500',
            blur: Math.max(8, Math.round(15 * performanceProfile.particleRatio))
          }
        };
    }
  }

  function random(min, max) {
    return min + Math.random() * (max - min);
  }

  // Only transforms and opacity change during flight. Stagger the start so
  // the whole viewport is populated even on the first frame.
  function drift(item, phase, speed, alpha, kind) {
    var distance = window.innerHeight + 80;
    var duration = distance / Math.abs(speed) * 1000;
    var offset = random(-50, 50);
    var frames = [0, 0.25, 0.5, 0.75, 1].map(function(t) {
      var wave = Math.sin(t * 2 * Math.PI);
      var x = offset * t + wave * 15;
      var y = -40 + distance * (speed > 0 ? t : 1 - t);
      var transform = 'translate3d(' + x + 'px,' + y + 'px,0)';
      if (kind !== 'snow') {
        var angle = kind === 'lantern' ? wave * 6 : (t - 0.5) * 90;
        transform += ' rotate(' + angle + 'deg)';
      }
      var opacity = kind === 'sparkle' && t === 0.5 ? alpha * 0.32 : alpha;
      return {
        transform: transform,
        opacity: t === 0 || t === 1 ? 0 : opacity
      };
    });
    item.style.position = 'absolute';
    item.style.top = '0';
    item.style.left = random(0, 99) + '%';
    container.appendChild(item);
    item.animate(frames, { duration: duration, iterations: Infinity, delay: -duration * phase });
  }

  function initSnow() {
    var colors = light ? ['#77a7cb', '#5595c4', '#98bbde'] : ['#ffffff'];
    var count = scaleParticleCount(72, 18);
    for (var i = 0; i < count; i++) {
      // Interleave distant, middle and foreground snow in a 6:3:1 ratio.
      var level = (i * 7) % 10;
      var size = level < 6 ? random(2, 4) : level < 9 ? random(4, 5.5) : random(5.5, 7);
      var speed = level < 6 ? random(11, 15) : level < 9 ? random(15, 19) : random(19, 23);
      var item = document.createElement('span');
      item.style.width = item.style.height = size + 'px';
      item.style.borderRadius = '50%';
      item.style.backgroundColor = colors[i % colors.length];
      drift(item, i / count, speed, random(0.35, 0.72), 'snow');
    }
  }

  function initLunarNewYear() {
    var art = {
      envelope: '<rect x="4" y="1" width="16" height="22" rx="2" fill="#c50b20"/>' +
        '<rect x="5" y="3" width="14" height="18" rx="1" fill="#fa142b"/>' +
        '<path d="M4 5L12 10L20 5M6 20H18" stroke="#ffcd35" stroke-width="1.4" fill="none"/>' +
        '<circle cx="12" cy="12" r="4.2" fill="#ffdb44"/>' +
        '<path fill="#db370c" d="M12 9L15 12L12 15L9 12Z"/>',
      lantern: '<path d="M12 0V23M8 3H16M8 19H16" stroke="#eaaa1c" stroke-width="2.6"/>' +
        '<ellipse cx="12" cy="11" rx="9" ry="8" fill="#c9061b"/>' +
        '<ellipse cx="12" cy="11" rx="6.2" ry="8" fill="#f32c17" stroke="#ffad16" stroke-width=".8"/>' +
        '<ellipse cx="12" cy="11" rx="3" ry="8" fill="#ff6331" stroke="#ffd053" stroke-width=".8"/>' +
        '<path d="M7 4H17M7 18H17" stroke="#ffc82e" stroke-width="1.6"/>',
      firecracker: '<path d="M12 5Q10 3 17 1" stroke="#ee8a12" fill="none"/>' +
        '<rect x="7" y="5" width="10" height="17" rx="2" fill="#de2526"/>' +
        '<path d="M7 8H17M7 19H17" stroke="#ffd255" stroke-width="2"/>',
      fan: '<path d="M12 19L1 9Q12 -2 23 9Z" fill="#e33a44"/>' +
        '<path d="M12 22V5M12 19L6 6M12 19L18 6" fill="none" stroke="#ffcb68"/>',
      stars: '<path fill="#edab18" d="M11 3L14 11L21 13L14 15L11 23L8 15L1 13L8 11ZM19 1L20 4L23 5L20 6L19 9L18 6L15 5L18 4Z"/>',
      star: '<path fill="currentColor" d="M12 0Q13 11 24 12Q13 13 12 24Q11 13 0 12Q11 11 12 0Z"/>',
      outline: '<path fill="none" stroke="currentColor" stroke-width="2" d="M12 2L15 9L22 12L15 15L12 22L9 15L2 12L9 9Z"/>'
    };
    art.blossom = '';
    for (var i = 0; i < 5; i++) {
      art.blossom += '<ellipse transform="rotate(' + (i * 72) + ' 12 12)" cx="12" cy="7" rx="4.2" ry="5.6" fill="#ffce15" stroke="#e28a08" stroke-width=".8"/>';
    }
    art.blossom += '<circle cx="12" cy="12" r="3.2" fill="#ee6500"/><circle cx="12" cy="12" r="1.4" fill="#fff3af"/>';

    function add(kind, count, designs, minSize, maxSize, speed) {
      for (var j = 0; j < count; j++) {
        var item = document.createElement('span');
        var lantern = kind === 'lantern';
        var alpha = lantern ? random(0.75, 0.94) : random(0.58, 0.85);
        item.style.fontSize = random(minSize, maxSize) + 'px';
        item.style.lineHeight = '1';
        item.style.color = light ? '#dc8b00' : '#ffce39';
        if (lantern) item.style.background = 'radial-gradient(ellipse,rgba(255,151,13,.55),transparent 72%)';
        item.innerHTML = '<svg width="1em" height="1em" viewBox="0 0 24 24">' + designs[j % designs.length] + '</svg>';
        drift(item, j / count, speed * random(0.72, 1.3), alpha, kind);
      }
    }

    add('decoration', scaleParticleCount(24, 9),
      [art.envelope, art.blossom, art.blossom, art.firecracker, art.fan, art.blossom], 16, 24, 14);
    add('lantern', scaleParticleCount(5, 2), [art.lantern], 28, 39, -9);
    add('sparkle', scaleParticleCount(15, 6), [art.stars, art.star, art.outline], 9, 17, 6);
  }

  // Red poinciana / phoenix flower (Hoa Phượng) effect.
  // Keep the same gentle pace as cherry blossoms, but use a warmer red-orange palette
  // and a custom five-petal flower with a pale spotted banner petal and long stamens.
  function initRedPoinciana() {
    container.className = (container.className + ' poinciana-effects').trim();

    if (!document.getElementById('poinciana-effects-style')) {
      var style = document.createElement('style');
      style.id = 'poinciana-effects-style';
      style.textContent = [
        '.poinciana-effects .poinciana-flower,.poinciana-effects .poinciana-petal{',
        'position:absolute;top:-8vh;left:0;will-change:transform,opacity;',
        'filter:drop-shadow(0 0 3px rgba(255,58,31,.45));',
        'animation-name:poinciana-fall;animation-timing-function:linear;animation-iteration-count:infinite;',
        '}',
        '.poinciana-effects .poinciana-petal{filter:none;}',
        '.poinciana-effects svg{display:block;width:100%;height:100%;}',
        '@keyframes poinciana-fall{',
        '0%{transform:translate3d(var(--x-start),-12vh,0) rotate(var(--r-start));opacity:0;}',
        '8%{opacity:var(--opacity);}',
        '100%{transform:translate3d(var(--x-end),112vh,0) rotate(var(--r-end));opacity:0;}',
        '}'
      ].join('');
      document.head.appendChild(style);
    }

    var flowerSvg = [
      '<svg viewBox="-38 -42 76 84" aria-hidden="true">',
      '<g>',
      '<path d="M0 -8 C-11 -35 19 -42 17 -14 C35 -23 44 4 18 7 C31 30 5 39 -5 14 C-24 31 -42 8 -17 0 C-33 -19 -12 -35 0 -8Z" fill="#e31b23"/>',
      '<path d="M0 -10 C-8 -32 16 -38 14 -13 C31 -21 39 3 16 5 C27 25 6 33 -4 12 C-21 27 -35 8 -14 0 C-28 -16 -10 -30 0 -10Z" fill="#ff3b1f" opacity=".86"/>',
      '<path d="M-4 -12 C-10 -38 15 -44 22 -18 C19 -8 8 -2 0 -5Z" fill="#fff2a6"/>',
      '<path d="M-2 -13 C4 -20 11 -21 18 -17 M1 -9 C7 -12 12 -12 17 -9 M2 -5 C7 -6 11 -5 15 -2" fill="none" stroke="#c8102e" stroke-width="2" stroke-linecap="round" opacity=".8"/>',
      '<circle cx="4" cy="-15" r="1.5" fill="#c8102e"/><circle cx="10" cy="-13" r="1.2" fill="#c8102e"/><circle cx="14" cy="-7" r="1.2" fill="#c8102e"/>',
      '<path d="M0 5 C-3 15 -10 22 -18 30 M3 5 C3 17 -1 25 -6 35 M6 4 C10 15 15 22 22 31" fill="none" stroke="#b40016" stroke-width="2" stroke-linecap="round"/>',
      '<circle cx="-18" cy="30" r="2" fill="#ffd166"/><circle cx="-6" cy="35" r="2" fill="#ffd166"/><circle cx="22" cy="31" r="2" fill="#ffd166"/>',
      '<circle cx="0" cy="2" r="5" fill="#9c0012"/>',
      '</g>',
      '</svg>'
    ].join('');

    var petalSvg = [
      '<svg viewBox="-14 -12 28 24" aria-hidden="true">',
      '<path d="M0 -10 C10 -6 12 5 0 11 C-12 5 -10 -6 0 -10Z" fill="#e31b23"/>',
      '<path d="M0 -8 C5 -4 6 4 0 8" fill="none" stroke="#ff7a18" stroke-width="1.4" stroke-linecap="round" opacity=".75"/>',
      '</svg>'
    ].join('');

    function addFallingItem(className, svg, index, total, minSize, maxSize, minDuration, maxDuration) {
      var item = document.createElement('div');
      var size = minSize + Math.random() * (maxSize - minSize);
      var xStart = Math.random() * 100;
      var drift = -8 + Math.random() * 16;
      var duration = minDuration + Math.random() * (maxDuration - minDuration);
      var delay = -(index / total) * duration;
      var opacity = 0.55 + Math.random() * 0.35;

      item.className = className;
      item.style.width = size + 'px';
      item.style.height = size + 'px';
      item.style.setProperty('--x-start', xStart + 'vw');
      item.style.setProperty('--x-end', Math.max(-5, Math.min(105, xStart + drift)) + 'vw');
      item.style.setProperty('--r-start', Math.floor(Math.random() * 360) + 'deg');
      item.style.setProperty('--r-end', Math.floor(360 + Math.random() * 540) + 'deg');
      item.style.setProperty('--opacity', opacity.toFixed(2));
      item.style.animationDuration = duration + 's';
      item.style.animationDelay = delay + 's';
      item.innerHTML = svg;
      container.appendChild(item);
    }

    var flowerCount = scaleParticleCount(20, 10);
    var petalCount = scaleParticleCount(14, 7);

    for (var i = 0; i < flowerCount; i++) {
      addFallingItem('poinciana-flower', flowerSvg, i, flowerCount, 18, 30, 24, 34);
    }
    for (var j = 0; j < petalCount; j++) {
      addFallingItem('poinciana-petal', petalSvg, j, petalCount, 7, 13, 24, 34);
    }
  }

  async function init(effect, version) {
    container = document.createElement('div');
    container.id = 'dynamic-effects-container';
    container.setAttribute('aria-hidden', 'true');
    container.style.cssText = 'position:fixed;inset:0;overflow:hidden;pointer-events:none;user-select:none;z-index:9999;';
    document.body.appendChild(container);
    if (effect === 'snow') return initSnow();
    if (effect === 'lunar_new_year') return initLunarNewYear();
    if (effect === 'red_poinciana') return initRedPoinciana();

    var particles = particleOptions(effect);
    if (!particles) throw new Error('Unknown effect: ' + effect);
    await ensureLibrary();
    if (version !== refreshVersion) return;
    // Density scaling would override the device budget calculated above.
    particles.number.density = { enable: false };
    var instance = await tsParticles.load(container.id, {
      particles: particles,
      fpsLimit: performanceProfile.fpsLimit,
      detectRetina: false,
      pauseOnBlur: true,
      pauseOnOutsideViewport: true,
      interactivity: { events: { onClick: { enable: false }, onHover: { enable: false } } },
      background: { color: 'transparent' }
    });
    if (!instance) throw new Error('Unable to initialize particle effects');
    if (version !== refreshVersion) instance.destroy();
    else particleInstance = instance;
  }

  function cleanup() {
    if (particleInstance) particleInstance.destroy();
    particleInstance = null;
    if (container) {
      container.getAnimations({ subtree: true }).forEach(function(animation) { animation.cancel(); });
      container.remove();
      container = null;
    }
  }

  function updateVisibility() {
    if (!container) return;
    if (particleInstance) {
      if (document.hidden) particleInstance.pause();
      else particleInstance.play();
    } else {
      container.getAnimations({ subtree: true }).forEach(function(animation) {
        if (document.hidden) animation.pause();
        else animation.play();
      });
    }
  }

  function refresh() {
    var version = ++refreshVersion;
    // Respect a changed motion preference immediately, even during a slow load.
    if (motionQuery && motionQuery.matches && !motionOverride) {
      cleanup();
      setStatus(window.DYNAMIC_EFFECT && window.DYNAMIC_EFFECT !== 'none' ? 'paused' : 'none');
    }
    refreshQueue = refreshQueue.then(async function() {
      if (version !== refreshVersion) return;
      cleanup();
      if (!window.DYNAMIC_EFFECT || window.DYNAMIC_EFFECT === 'none') {
        setStatus('none');
        return;
      }
      if (motionQuery && motionQuery.matches && !motionOverride) {
        setStatus('paused');
        return;
      }
      performanceProfile = getPerformanceProfile();
      setStatus('loading');
      try {
        await init(window.DYNAMIC_EFFECT, version);
        if (version !== refreshVersion) return;
        if (document.hidden) updateVisibility();
        setStatus('running');
      } catch (error) {
        if (version !== refreshVersion) return;
        cleanup();
        setStatus('failed');
        console.warn('Dynamic effects failed:', error);
      }
    });
  }

  function start() {
    var override = document.querySelector('#dynamic-effect-motion-override input');
    if (override) override.addEventListener('change', function() {
      motionOverride = override.checked;
      try { localStorage.setItem(overrideKey, String(motionOverride)); } catch (error) {}
      refresh();
    });
    var retry = document.getElementById('dynamic-effect-retry');
    if (retry) retry.addEventListener('click', refresh);
    window.addEventListener('dynamic-effect-change', refresh);
    document.addEventListener('visibilitychange', updateVisibility);
    var resizeTimer;
    window.addEventListener('resize', function() {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(refresh, 300);
    });
    if (motionQuery) {
      if (motionQuery.addEventListener) motionQuery.addEventListener('change', refresh);
      else if (motionQuery.addListener) motionQuery.addListener(refresh);
    }
    window.addEventListener('storage', function(event) {
      if (event.key === overrideKey || event.key === null) {
        motionOverride = event.key === overrideKey && event.newValue === 'true';
        refresh();
      }
    });
    refresh();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }
})();

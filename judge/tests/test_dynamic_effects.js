const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../../resources/dynamic-effects.js'), 'utf8');

async function scenario({width = 1200, reduced = false, stored = null, blocked = false, effect = 'rain', dark = false, cores = 2, fail = false, missingLibrary = false, deferred = false} = {}) {
  const events = {}, nodes = {}, loads = [], scripts = [], finishLoads = [];
  let destroyed = 0;
  function element(id) {
    const node = {id, style: {setProperty() {}}, children: [], className: '', checked: false,
      setAttribute(key, value) { this[key] = value; },
      animate(frames, options) {
        this.animation = {frames, options, state: 'running',
          pause() { this.state = 'paused'; },
          play() { this.state = 'running'; },
          cancel() { this.state = 'cancelled'; }};
      },
      getAnimations() { return this.children.map(child => child.animation).filter(Boolean); },
      getAttribute: key => key.replace('data-', ''),
      addEventListener(name, fn) { this[name] = fn; },
      appendChild(child) { this.children.push(child); if (child.id) nodes[child.id] = child; },
      querySelector() { return input; }, remove() { delete nodes[this.id]; }};
    if (id) nodes[id] = node;
    return node;
  }
  const status = element('dynamic-effect-status');
  const input = element();
  element('dynamic-effect-motion-override');
  element('dynamic-effect-retry');
  element('dynamic-effect-retry-wrapper');
  const motion = {matches: reduced, addEventListener(name, fn) { this.change = fn; }};
  const particles = {load: async (id, options) => {
    if (fail) throw Error('Initialization failed');
    loads.push({id, options});
    if (deferred) await new Promise(resolve => finishLoads.push(resolve));
    return {
      pause() { particles.paused = true; },
      play() { particles.paused = false; },
      destroy() { destroyed++; }
    };
  }};
  const context = {
    window: {innerWidth: width, innerHeight: 900, DYNAMIC_EFFECT: effect, DYNAMIC_EFFECT_DARK: dark,
      DYNAMIC_EFFECT_LIBRARY: '/static/tsparticles-2.12.0.bundle.min.js',
      matchMedia: () => motion, addEventListener: (name, fn) => { events[name] = fn; }},
    navigator: {hardwareConcurrency: cores, deviceMemory: cores},
    localStorage: {getItem() { if (blocked) throw Error('Storage blocked'); return stored; },
      setItem(key, value) { if (blocked) throw Error('Storage blocked'); stored = value; }},
    document: {addEventListener(name, fn) { events[name] = fn; }, readyState: 'complete', getElementById: id => nodes[id],
      querySelector: () => input, createElement: tag => Object.assign(element(), {tag}), body: element(),
      head: {appendChild(script) { if (script.tag === 'script') scripts.push(script); }}},
    tsParticles: particles, console: {warn() {}}, setTimeout, clearTimeout
  };
  if (missingLibrary) delete context.tsParticles;
  vm.runInNewContext(source, context);
  async function settle() { await new Promise(resolve => setImmediate(resolve)); }
  await settle();
  return {context, motion, nodes, loads, scripts, input, status, events, settle, finishLoads, particles,
    destroyed: () => destroyed, stored: () => stored};
}

(async () => {
  const small = await scenario({width: 375});
  assert.equal(small.status.textContent, 'running');
  assert.ok(small.loads[0].options.particles.number.value < 28);
  assert.equal(small.loads[0].options.particles.number.density.enable, false);
  for (const hidden of [true, false]) {
    small.context.document.hidden = hidden;
    small.events.visibilitychange();
    assert.equal(small.particles.paused, hidden);
    assert.equal(small.loads.length, 1);
  }
  const switched = await scenario({effect: 'rain'});
  switched.context.window.DYNAMIC_EFFECT = 'snow';
  switched.events['dynamic-effect-change']();
  await switched.settle();
  assert.equal(switched.destroyed(), 1);
  const flakes = switched.nodes['dynamic-effects-container'].getAnimations();
  assert.ok(flakes.length > 0);
  switched.context.window.DYNAMIC_EFFECT = 'none';
  switched.events['dynamic-effect-change']();
  await switched.settle();
  assert.ok(flakes.every(animation => animation.state === 'cancelled'));
  assert.equal(switched.nodes['dynamic-effects-container'], undefined);
  const paused = await scenario({reduced: true});
  assert.equal(paused.status.textContent, 'paused');
  assert.equal(paused.loads.length, 0);
  paused.input.checked = true;
  paused.input.change();
  await paused.settle();
  assert.equal(paused.status.textContent, 'running');
  assert.equal(paused.stored(), 'true');
  paused.input.checked = false;
  paused.input.change();
  await paused.settle();
  assert.equal(paused.status.textContent, 'paused');
  assert.equal(paused.destroyed(), 1);
  assert.equal((await scenario({reduced: true, stored: 'true'})).status.textContent, 'running');
  const blocked = await scenario({reduced: true, blocked: true});
  blocked.input.checked = true;
  blocked.input.change();
  await blocked.settle();
  assert.equal(blocked.status.textContent, 'running');
  small.context.window.innerWidth = 1400;
  small.events.resize();
  await new Promise(resolve => setTimeout(resolve, 350));
  assert.equal(small.destroyed(), 1);
  assert.equal(small.loads.length, 2);
  small.motion.matches = true;
  small.motion.change();
  await small.settle();
  assert.equal(small.status.textContent, 'paused');
  small.events.storage({key: 'dynamic-effects-motion-override', newValue: 'true'});
  await small.settle();
  assert.equal(small.status.textContent, 'running');
  small.events.storage({key: null});
  await small.settle();
  assert.equal(small.status.textContent, 'paused');
  for (const [effect, count] of Object.entries({snow: 72, lunar_new_year: 44, red_poinciana: 34})) {
    const native = await scenario({effect, cores: 8, missingLibrary: true});
    const container = native.nodes['dynamic-effects-container'];
    assert.equal(native.status.textContent, 'running');
    assert.equal(native.scripts.length, 0);
    assert.equal(container.children.length, count);
    assert.equal(container['aria-hidden'], 'true');
    if (effect !== 'red_poinciana') {
      const animations = container.getAnimations();
      assert.equal(animations.length, count);
      native.context.document.hidden = true;
      native.events.visibilitychange();
      assert.ok(animations.every(a => a.state === 'paused'));
      native.context.document.hidden = false;
      native.events.visibilitychange();
      assert.ok(animations.every(a => a.state === 'running'));
      if (effect === 'snow') {
        assert.equal(container.children[0].style.backgroundColor, '#77a7cb');
        assert.ok(animations.every(a => a.options.duration >= 980000 / 23 && a.options.duration <= 980000 / 11));
      }
    }
    native.motion.matches = true;
    native.motion.change();
    await native.settle();
    assert.equal(native.nodes['dynamic-effects-container'], undefined);
    assert.ok(container.getAnimations().every(a => a.state === 'cancelled'));
  }
  const phone = await scenario({effect: 'snow', dark: true, width: 375});
  assert.equal(phone.nodes['dynamic-effects-container'].children.length, 22);
  assert.equal(phone.nodes['dynamic-effects-container'].children[0].style.backgroundColor, '#ffffff');
  for (const [effect, count] of Object.entries({rain: 85, snowflakes: 25, cherry_blossoms: 20, fireflies: 40})) {
    const light = await scenario({effect, cores: 8});
    const dark = await scenario({effect, cores: 8, dark: true});
    const options = light.loads[0].options;
    assert.equal(options.particles.number.value, count);
    assert.notDeepEqual(options.particles.color.value, dark.loads[0].options.particles.color.value);
    if (effect === 'rain') assert.equal(options.particles.move.speed, 2.5);
  }
  assert.equal((await scenario({effect: 'none'})).status.textContent, 'none');
  assert.equal((await scenario({effect: 'red_poinciana', width: 375})).status.textContent, 'running');
  assert.equal((await scenario({fail: true})).status.textContent, 'failed');
  const library = await scenario({effect: 'none'});
  delete library.context.tsParticles;
  library.context.window.DYNAMIC_EFFECT = 'rain';
  library.nodes['dynamic-effect-retry'].click();
  await library.settle();
  assert.equal(library.status.textContent, 'loading');
  assert.equal(library.scripts[0].src, library.context.window.DYNAMIC_EFFECT_LIBRARY);
  library.scripts[0].onerror();
  await library.settle();
  assert.equal(library.status.textContent, 'failed');
  assert.equal(library.nodes['dynamic-effect-retry-wrapper'].hidden, false);
  library.nodes['dynamic-effect-retry'].click();
  await library.settle();
  library.context.tsParticles = {load: async () => ({destroy() {}})};
  library.scripts[1].onload();
  await library.settle();
  assert.equal(library.status.textContent, 'running');
  assert.equal(library.nodes['dynamic-effect-retry-wrapper'].hidden, true);

  // A motion preference change must win over a library request already in flight.
  const slowLibrary = await scenario({missingLibrary: true});
  slowLibrary.motion.matches = true;
  slowLibrary.motion.change();
  assert.equal(slowLibrary.status.textContent, 'paused');
  slowLibrary.context.tsParticles = slowLibrary.particles;
  slowLibrary.scripts[0].onload();
  await slowLibrary.settle();
  assert.equal(slowLibrary.loads.length, 0);
  assert.equal(slowLibrary.status.textContent, 'paused');

  // Stale particle instances must be destroyed when asynchronous initialization finishes.
  const slowParticles = await scenario({deferred: true, effect: 'snowflakes'});
  slowParticles.motion.matches = true;
  slowParticles.motion.change();
  assert.equal(slowParticles.status.textContent, 'paused');
  slowParticles.finishLoads.forEach(resolve => resolve());
  await slowParticles.settle();
  assert.equal(slowParticles.destroyed(), 1);
  assert.equal(slowParticles.status.textContent, 'paused');

  // Multiple requests while a library is loading coalesce into one final start.
  const queued = await scenario({missingLibrary: true});
  queued.nodes['dynamic-effect-retry'].click();
  queued.nodes['dynamic-effect-retry'].click();
  queued.context.tsParticles = queued.particles;
  queued.scripts[0].onload();
  await queued.settle();
  assert.equal(queued.loads.length, 1);
  assert.equal(queued.status.textContent, 'running');
  console.log('Dynamic effects: adaptive sizing, motion preferences, overrides, storage failure, resize, cleanup, load failure and retry passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });

import {createComponent, createGlassSystem} from './upstream/lens/lab/design-system/index.js';
import {paintAurora} from './aurora.js';

const stage = document.getElementById('stage');
const optics = createGlassSystem(stage, {
  material: 'thick', scene: 'aurora', artwork: paintAurora, motion: false, audio: {storage: null}
});
optics.sound.set({enabled: false});
const surfaces = new Map();
let scene;
let wallpaperKey;
let wallpaperUrl;
let revision = 0;

function artwork(sceneName, url, version) {
  const renderer = optics.renderer;
  if (!renderer) return;
  const useScene = image => {
    if (version !== revision) return;
    renderer.artwork = (context, size) => {
      const {width, height} = size;
      if (image) {
        const scale = Math.max(width / image.width, height / image.height);
        const w = image.width * scale;
        const h = image.height * scale;
        context.drawImage(image, (width - w) / 2, (height - h) / 2, w, h);
      } else {
        paintAurora(context, size);
      }
      context.fillStyle = sceneName === 'ocean' ? 'rgba(10, 27, 49, .51)' : 'rgba(246, 248, 252, .17)';
      context.fillRect(0, 0, width, height);
    };
    optics.setScene(sceneName);
  };
  if (!url) {
    useScene(null);
    return;
  }
  const image = new Image();
  image.onload = () => useScene(image);
  image.onerror = () => useScene(null);
  image.src = url;
}

window.alpLens = {
  apply({dark, rects, wallpaper, wallpaperId, reduced}) {
    const next = dark ? 'ocean' : 'aurora';
    if (scene !== next || wallpaperKey !== wallpaperId) {
      scene = next;
      wallpaperKey = wallpaperId;
      if (wallpaper !== undefined) wallpaperUrl = wallpaper;
      artwork(scene, wallpaperUrl, ++revision);
    }
    optics.jelly.reduced = reduced;
    if (optics.renderer) optics.renderer.reducedMotion = reduced;
    const keys = new Set();
    for (const [id, x, y, w, h, cx, cy, cw, ch, radius] of rects) {
      keys.add(id);
      let surface = surfaces.get(id);
      if (!surface) {
        const clip = document.createElement('div');
        clip.className = 'lens-clip';
        const component = createComponent('panel', {label: 'Toolbox surface', motion: 'none'});
        clip.append(component.element);
        stage.append(clip);
        optics.mount(clip);
        surface = {clip, component};
        surfaces.set(id, surface);
      }
      Object.assign(surface.clip.style, {
        left: cx + 'px', top: cy + 'px', width: cw + 'px', height: ch + 'px'
      });
      Object.assign(surface.component.element.style, {
        left: (x - cx) + 'px', top: (y - cy) + 'px', width: w + 'px',
        height: h + 'px', borderRadius: radius + 'px'
      });
    }
    for (const [id, surface] of surfaces) {
      if (keys.has(id)) continue;
      surface.component.destroy();
      surface.clip.remove();
      surfaces.delete(id);
    }
    optics.renderer?.invalidate();
    return this.state();
  },
  pointer(x, y) {
    stage.dispatchEvent(new PointerEvent('pointermove', {clientX: x, clientY: y}));
  },
  state() {
    return document.querySelector('.lg-canvas')?.dataset.gpuState || 'fallback';
  }
};

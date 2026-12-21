<script lang="ts" module>
  /** A prop drawn with the scene: one glb, stood wherever `instances` says (null: where the pack's own actor puts it). */
  export interface SceneProp { url: string; instances: { pos: number[]; rot: number; scale: number[] }[] | null }
</script>

<script lang="ts">
  import { onMount } from 'svelte'
  import * as THREE from 'three'
  import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js'
  import { GLTFLoader } from 'three/examples/jsm/loaders/GLTFLoader.js'
  import * as SkeletonUtils from 'three/examples/jsm/utils/SkeletonUtils.js'
  import { restoreMaskedLayers, applyPolishedLayer } from './maskedLayers.js'
  import { urls, type BankInfo, type ModelInfo } from './api'

  let { entry, models, banks = [], parts = [], variants = [], bank = $bindable(''), height = '65vh', pose = undefined, whole = false, overlay = undefined, props = [], animateProps = true }: { entry: number; models: (Pick<ModelInfo, 'section' | 'meshes' | 'triangles'> & { title?: string })[]; banks?: BankInfo[]; parts?: string[]; variants?: { slot: number; name: string; entry: number }[]; bank?: string; height?: string; pose?: number; whole?: boolean; overlay?: string; props?: SceneProp[]; animateProps?: boolean } = $props()
  // banks that animate the shown model: a prop pack's banks each belong to one of its models
  const shownBanks = $derived(banks.filter(b => b.model === undefined || b.model === null || b.model === section))
  let showLines = $state(false)   // the collision overlay hides the stadium; ask for it
  let lines: THREE.Group | null = null
  // what hangs on each wrist: '', 'hand', 'glove' or 'bat'; a character starts with its hands on
  const defaultPart = (side: 'L' | 'R') => parts.includes(`${side}_hand`) ? 'hand' : ''
  let left = $state(defaultPart('L'))
  let right = $state(defaultPart('R'))
  // the request: per-side mesh names joined by commas (L_hand,R_bat), '' for the body alone
  const part = $derived([left && `L_${left}`, right && `R_${right}`].filter(Boolean).join(','))
  const choices = (side: 'L' | 'R') => (['hand', 'glove', 'bat'] as const).filter(c => parts.includes(`${side}_${c}`))
  let variant = $state<number | undefined>(undefined)  // colour variant slot
  let canvas: HTMLCanvasElement
  let section = $state(models[0]?.section ?? 0)
  let wire = $state(false)
  let lit = $state(true)          // lighting on: a soft ambient and a headlight; off: the game's shading alone
  let fmt = $state<'glb' | 'obj' | 'dae'>('glb')   // download format; glb is the only one that carries the rig and the textures together
  // `bank`: animation bank key, '' = static export (bindable so a page can drive it)
  let clips = $state<THREE.AnimationClip[]>([])
  let clip = $state('')
  let playing = $state(true)
  const FPS = 30                    // the banks' key times are frames, stepped at 30 a second (anim.FRAME_RATE)
  let speed = $state(1)
  let frame = $state(0)
  let msg = $state('')
  let renderer: THREE.WebGLRenderer, scene: THREE.Scene, camera: THREE.PerspectiveCamera, controls: OrbitControls
  let root: THREE.Object3D | null = null
  let mixer: THREE.AnimationMixer | null = null
  let action: THREE.AnimationAction | null = null
  let grid: THREE.GridHelper
  let alive = true
  let radius = 1                       // scene size, which sets the fly speed and the near plane
  const held = new Set<string>()       // keys down for the fly camera
  const clock = new THREE.Clock()

  onMount(() => {
    renderer = new THREE.WebGLRenderer({ canvas, antialias: true })
    renderer.setPixelRatio(devicePixelRatio)
    scene = new THREE.Scene()
    scene.background = new THREE.Color(0x101216)
    camera = new THREE.PerspectiveCamera(45, 1, 0.1, 100000)
    controls = new OrbitControls(camera, canvas)
    controls.zoomToCursor = true
    controls.zoomSpeed = 1.4
    // WASD flies the camera and its pivot together, so you can go past the point
    // orbiting alone can reach - inside the stands, under the roof, up to a sign
    canvas.tabIndex = 0
    canvas.addEventListener('pointerdown', () => canvas.focus())
    canvas.addEventListener('keydown', e => key(e, true))
    canvas.addEventListener('keyup', e => key(e, false))
    canvas.addEventListener('blur', () => held.clear())
    // a soft ambient plus a headlight riding on the camera (lit materials only; see dress)
    scene.add(new THREE.AmbientLight(0xffffff, 0.55))
    const head = new THREE.DirectionalLight(0xffffff, 0.7); head.position.set(0.3, 0.6, 1); camera.add(head); scene.add(camera)
    grid = new THREE.GridHelper(1000, 20, 0x334455, 0x223344); scene.add(grid)
    const tick = () => {
      if (!alive) return
      const w = canvas.clientWidth, h = canvas.clientHeight
      if (w && h && (canvas.width !== w * devicePixelRatio || canvas.height !== h * devicePixelRatio)) { renderer.setSize(w, h, false); camera.aspect = w / h; camera.updateProjectionMatrix() }
      const dt = clock.getDelta()
      if (mixer && playing) { mixer.update(dt * speed); if (action) frame = Math.round(action.time * FPS) }
      if (animateProps) for (const g of propRoots.values()) for (const mx of (g.userData.mixers ?? []) as THREE.AnimationMixer[]) mx.update(dt)
      fly(dt)
      // a stadium spans thousands of units, so a fixed near plane leaves the depth
      // buffer too coarse to keep the field's painted layers apart: tie it to how
      // far away the camera actually is
      const near = Math.max(camera.position.distanceTo(controls.target) / 250, radius * 1e-6)
      if (Math.abs(near - camera.near) > camera.near * 0.2) { camera.near = near; camera.updateProjectionMatrix() }
      controls.update(); renderer.render(scene, camera); requestAnimationFrame(tick)
    }
    tick()
    return () => { alive = false; renderer.dispose() }
  })

  const LOOK: Record<string, string> = { arrowleft: 'left', arrowright: 'right', arrowup: 'up', arrowdown: 'down' }
  function key(e: KeyboardEvent, down: boolean) {
    const k = e.key.toLowerCase()
    if (!'wasdqe'.includes(k) && k !== 'shift' && !(k in LOOK)) return
    if (down) held.add(k in LOOK ? LOOK[k] : k); else held.delete(k in LOOK ? LOOK[k] : k)
    e.preventDefault()
  }
  const FWD = new THREE.Vector3(), RIGHT = new THREE.Vector3(), MOVE = new THREE.Vector3()
  const AIM = new THREE.Spherical()
  // The arrow keys turn the camera on the spot: dragging orbits around the pivot,
  // which is unusable once you are inside the scene and the pivot is behind you.
  function look(dt: number) {
    const yaw = (held.has('left') ? 1 : 0) - (held.has('right') ? 1 : 0)
    const pitch = (held.has('up') ? 1 : 0) - (held.has('down') ? 1 : 0)
    if (!yaw && !pitch) return
    const step = dt * 1.6 * (held.has('shift') ? 2 : 1)
    // keep the pivot the same distance ahead, and swing it around the camera
    AIM.setFromVector3(MOVE.copy(controls.target).sub(camera.position))
    AIM.theta += yaw * step
    AIM.phi = Math.min(Math.PI - 0.01, Math.max(0.01, AIM.phi - pitch * step))
    controls.target.copy(camera.position).add(MOVE.setFromSpherical(AIM))
  }

  function fly(dt: number) {
    if (!held.size || !controls) return
    look(dt)
    MOVE.set(0, 0, 0)
    camera.getWorldDirection(FWD)
    RIGHT.crossVectors(FWD, camera.up).normalize()
    if (held.has('w')) MOVE.add(FWD)
    if (held.has('s')) MOVE.sub(FWD)
    if (held.has('d')) MOVE.add(RIGHT)
    if (held.has('a')) MOVE.sub(RIGHT)
    if (held.has('e')) MOVE.y += 1
    if (held.has('q')) MOVE.y -= 1
    if (!MOVE.lengthSq()) return
    // speed follows how close in you already are, so it suits a hand and a park
    // alike, capped at the scene's own size so flying past it does not run away
    const gap = camera.position.distanceTo(controls.target)
    const reach = Math.min(Math.max(gap, radius * 0.002), radius)
    MOVE.normalize().multiplyScalar(reach * dt * 0.8 * (held.has('shift') ? 4 : 1))
    camera.position.add(MOVE)
    controls.target.add(MOVE)
  }

  $effect(() => { if (bank && !shownBanks.some(b => b.key === bank)) bank = '' })
  $effect(() => { const s = section, e = entry, b = bank, p = part, v = variant, k = pose; if (renderer) load(e, s, b, p, v, k) })
  $effect(() => { const w = wire; scene?.traverse(o => { const ms = (o as THREE.Mesh).userData?.mats; if (ms) { ms.lit.wireframe = w; ms.unlit.wireframe = w } }) })
  $effect(() => { const on = lit; scene?.traverse(o => { const ms = (o as THREE.Mesh).userData?.mats; if (ms) (o as THREE.Mesh).material = on ? ms.lit : ms.unlit }) })
  $effect(() => { const c = clip; if (mixer) play(c) })
  // field lines: fences, walls and base paths from the stadium's collision table
  $effect(() => {
    const url = overlay
    if (lines) { scene.remove(lines); lines = null }
    if (!url || !renderer) return
    fetch(url).then(r => r.json()).then((j: { triangles: number[][][]; tags: number[]; names: Record<string, string> }) => {
      tagNames = j.names ?? {}
      if (url !== overlay) return
      // the collision mesh: translucent panels coloured by surface tag, with their edges
      const g = new THREE.Group(); g.name = 'collision'
      const flat = new Float32Array(j.triangles.length * 9)
      const cols = new Float32Array(j.triangles.length * 9)
      const seen = new Map<number, number>()
      j.triangles.forEach((t, i) => t.forEach((p, k) => {
        flat.set(p, i * 9 + k * 3)
        const c = tagColour(j.tags[i]); cols.set([c.r, c.g, c.b], i * 9 + k * 3)
        seen.set(j.tags[i], (seen.get(j.tags[i]) ?? 0) + 1)
      }))
      const geo = new THREE.BufferGeometry(); geo.setAttribute('position', new THREE.BufferAttribute(flat, 3)); geo.setAttribute('color', new THREE.BufferAttribute(cols, 3))
      g.add(new THREE.Mesh(geo, new THREE.MeshBasicMaterial({ vertexColors: true, transparent: true, opacity: 0.35, side: THREE.DoubleSide, depthWrite: false })))
      g.add(new THREE.LineSegments(new THREE.WireframeGeometry(geo), new THREE.LineBasicMaterial({ color: 0xffffff, transparent: true, opacity: 0.25 })))
      tagLegend = [...seen.entries()].sort((a, b) => a[0] - b[0]).map(([t, n]) => ({ tag: t, n, css: '#' + tagColour(t).getHexString() }))
      g.visible = showLines
      lines = g; scene.add(g)
    }).catch(() => {})
  })
  // read showLines first: an effect only re-runs on what it actually read, and
  // `lines` arrives from a fetch, so `if (lines) ... showLines` registers no
  // dependency on the first pass and the collision overlay then never hides
  $effect(() => { const on = showLines; if (lines) lines.visible = on })
  let lastEntry = entry
  // the parts list can arrive after the entry (the Characters page fetches it), so key on both
  let lastParts = ''
  $effect(() => { const key = parts.join(','); if (entry !== lastEntry || key !== lastParts) { if (entry !== lastEntry) { bank = ''; variant = undefined } lastEntry = entry; lastParts = key; left = defaultPart('L'); right = defaultPart('R') } })

  // Restore the independent mask and texture coordinates before dressing
  // the main model and any instanced props.
  function modelLoader() {
    return new GLTFLoader().register(() => ({ name: 'C3MaskedLayers', afterRoot: restoreMaskedLayers }))
  }

  function load(e: number, s: number, b: string, p: string, v?: number, k?: number) {
    msg = 'loading…'
    modelLoader().load(whole ? urls.scene(e) : urls.glb(e, s, b || undefined, p || undefined, v, k), g => {
      if (root) scene.remove(root)
      root = g.scene; scene.add(root)
      const tris = dress(root)
      mixer = g.animations.length ? new THREE.AnimationMixer(root) : null
      action = null
      clips = g.animations
      clip = g.animations[0]?.name ?? ''
      if (mixer) play(clip)
      reset()
      msg = `${Math.round(tris).toLocaleString()} triangles` + (g.animations.length ? ` · ${g.animations.length} animations` : '') + ' · drag to orbit, wheel to zoom, right-drag to pan · W/A/S/D flies (Q/E down/up), arrow keys turn, shift faster'
    }, undefined, err => (msg = 'could not load model: ' + err))
  }

  // props drawn with the scene (a stadium's prop pack): each model loaded once, a copy stood at
  // every place the game puts one, each copy looping its own animation
  const propRoots = new Map<string, THREE.Group>()
  const IDLE = /taiki|normal|kihon|walk/   // of a prop's several animations, the one it rests in
  $effect(() => {
    const want = props
    if (!renderer) return
    const keyOf = (p: SceneProp) => p.url + '|' + JSON.stringify(p.instances)
    const keys = new Set(want.map(keyOf))
    for (const [k, g] of propRoots) if (!keys.has(k)) { scene.remove(g); propRoots.delete(k) }
    for (const p of want) {
      const k = keyOf(p)
      if (propRoots.has(k)) continue
      const holder = new THREE.Group(); holder.userData.mixers = []; propRoots.set(k, holder); scene.add(holder)
      modelLoader().load(p.url, g => {
        if (propRoots.get(k) !== holder) return
        const c = g.animations.find(a => IDLE.test(a.name)) ?? g.animations[0]
        for (const at of p.instances ?? [null]) {
          const copy = SkeletonUtils.clone(g.scene)
          dress(copy)
          const spot = new THREE.Group(); spot.add(copy)
          if (at) { spot.position.fromArray(at.pos); spot.rotation.y = at.rot * Math.PI / 180; spot.scale.fromArray(at.scale) }
          holder.add(spot)
          if (c) { const mx = new THREE.AnimationMixer(copy); mx.clipAction(c).play(); holder.userData.mixers.push(mx) }
        }
      }, undefined, () => {})
    }
  })

  /** Material fixes the game's scenes need; returns the triangle count. */
  function dress(root: THREE.Object3D): number {
      let tris = 0
      root.traverse(o => {
        const m = o as THREE.Mesh
        if (!m.isMesh) return
        tris += m.geometry.index ? m.geometry.index.count / 3 : 0
        // two materials per mesh: unlit shows the game's own shading (textures and
        // vertex colours) as is; lit adds a soft ambient and a headlight on the
        // camera so surface detail reads without any side going chalky
        const std = m.material as THREE.MeshStandardMaterial
        const common = { map: std.map, color: std.color, vertexColors: std.vertexColors, transparent: std.transparent,
                         opacity: std.opacity, alphaTest: std.alphaTest, alphaMap: std.alphaMap, name: std.name }
        const mats = { lit: new THREE.MeshLambertMaterial(common), unlit: new THREE.MeshBasicMaterial(common) }
        m.userData.mats = mats
        m.material = lit ? mats.lit : mats.unlit
        if (isGlare(m)) m.visible = false   // the sun-glare billboard is a screen effect, not scenery
        m.frustumCulled = false
        for (const mat of [mats.lit, mats.unlit]) {
          mat.userData = std.userData
          applyPolishedLayer(std, mat)
          mat.side = isSky(m) ? THREE.BackSide : THREE.DoubleSide
          mat.wireframe = wire
          // markings, scuffs, shadows and lettering the game painted into the surface
          // below them (extras.decal is the layer): identical depths cannot be told
          // apart, so nudge and order them instead of letting them tear
          const decal = (std.userData?.decal ?? 0) as number
          if (decal) {
            mat.polygonOffset = true
            mat.polygonOffsetFactor = 0
            // Order the flat layers without writing biased depth over the
            // slightly raised turf rims. Keep the real field depth for props.
            mat.polygonOffsetUnits = -2
            mat.transparent = true
            mat.depthWrite = false
            mat.forceSinglePass = true
            m.renderOrder = decal
          }
          if (std.userData?.maskedLayer) {
            mat.depthWrite = false
            mat.forceSinglePass = true
          }
          if (std.userData?.blend === 'add') {
            // paint on a black ground: the console added it to what was underneath
            mat.blending = THREE.AdditiveBlending
            mat.transparent = true
            mat.depthWrite = false
            if (std.userData?.dim) mat.opacity = std.userData.dim as number
          }
        }
      })
      return tris
  }
  // a stadium's sky dome encloses the park: draw it inside-out so the orbit camera looks through it
  const isSky = (m: THREE.Object3D) => /sky|cloud|enkei/i.test(m.name) || /sky|cloud/i.test(m.parent?.name ?? '')
  const isGlare = (m: THREE.Object3D) => /glare/.test(m.name) || /glare/.test(m.parent?.name ?? '')
  // one colour per surface tag: the low 7 bits pick a hue, the high bit lightens it
  let tagLegend = $state<{ tag: number; n: number; css: string }[]>([])
  let tagNames = $state<Record<string, string>>({})
  const tagName = (t: number) => tagNames[String(t)] ?? `surface ${t & 0x7f}${t & 0x80 ? ' (foul)' : ''}`
  // fixed colours for the game's surface types (BALL_COLLISION_TYPE); foul territory is the paler shade
  const SURFACE_HUES: Record<number, number> = { 1: 120, 2: 30, 3: 0, 4: 60, 5: 15, 6: 40, 7: 280, 8: 260, 9: 90, 10: 200, 11: 320 }
  function tagColour(t: number) {
    const hue = SURFACE_HUES[t & 0x7f] ?? ((t & 0x7f) * 47) % 360
    return new THREE.Color().setHSL(hue / 360, 0.8, t & 0x80 ? 0.75 : 0.45)
  }
  function play(name: string) {
    if (!mixer) return
    const c = clips.find(x => x.name === name)
    if (!c) return
    mixer.stopAllAction()
    action = mixer.clipAction(c); action.reset().play()
    frame = 0
  }
  function seek(f: number) { if (action) { action.paused = false; action.time = f / FPS; playing = false; action.paused = true; frame = f } }
  function reset() {
    if (!root) return
    if (mixer) mixer.update(0)
    root.updateMatrixWorld(true)
    // bounds from the meshes in their current pose plus every bone position, so a rigged
    // character is framed as a whole even when the body is skinned
    const box = new THREE.Box3()
    root.traverse(o => {
      const m = o as THREE.Mesh
      if (m.isMesh && !(m as THREE.SkinnedMesh).isSkinnedMesh && !isSky(m)) box.expandByObject(m)
      if (o.name.startsWith('bone')) box.expandByPoint(o.getWorldPosition(new THREE.Vector3()))
    })
    if (box.isEmpty()) box.setFromObject(root)
    const size = box.getSize(new THREE.Vector3()), c = box.getCenter(new THREE.Vector3())
    const r = Math.max(size.x, size.y, size.z, 1)
    grid.position.y = box.min.y; grid.scale.setScalar(r / 500)
    radius = r
    camera.position.set(c.x + r * 1.1, c.y + r * 0.35, c.z + r * 1.4); camera.near = r / 5000; camera.far = r * 50; camera.updateProjectionMatrix()
    controls.minDistance = r / 20000; controls.maxDistance = r * 20
    controls.target.copy(c); controls.update()
  }
  const duration = $derived(clips.find(x => x.name === clip)?.duration ?? 0)
  // the whole-scene routes only do glb and dae, so obj is not offered there
  const downloadUrl = $derived(whole
    ? (fmt === 'dae' ? urls.sceneDaeZip(entry) : urls.scene(entry))
    : fmt === 'obj' ? urls.obj(entry, section, pose)
    : fmt === 'dae' ? urls.daeZip(entry, section, bank || undefined, part || undefined, variant, pose)
    : urls.glb(entry, section, bank || undefined, part || undefined, variant, pose))
  $effect(() => { if (action) action.paused = !playing })
</script>

<div class="tools">
  {#if models.length > 1 && !whole}
    <select bind:value={section}>
      {#each models as m}<option value={m.section}>{m.title ?? m.meshes.join(', ')} ({m.triangles.toLocaleString()} tris)</option>{/each}
    </select>
  {/if}
  {#if banks.length}
    <select bind:value={bank} title="Animation bank">
      <option value="">no animation</option>
      {#each shownBanks as b}<option value={b.key}>{b.label}{b.sequences ? ` · ${b.sequences} animations` : ''}</option>{/each}
    </select>
  {/if}
  {#if variants.length}
    <select bind:value={variant} title="Colour variant (same model, another texture set)">
      <option value={undefined}>own colours</option>
      {#each variants as v}<option value={v.slot}>{v.name}</option>{/each}
    </select>
  {/if}
  {#if parts.length}
    {#each [['L', 'left'], ['R', 'right']] as [side, name]}
      {#if choices(side as 'L' | 'R').length}
        <select value={side === 'L' ? left : right} onchange={e => { const v = (e.target as HTMLSelectElement).value; if (side === 'L') left = v; else right = v }} title="What the {name} hand holds (the game's left is on the viewer's right)">
          <option value="">{name}: none</option>
          {#each choices(side as 'L' | 'R') as c}<option value={c}>{name}: {c === 'bat' ? 'bat' : c}</option>{/each}
        </select>
      {/if}
    {/each}
  {/if}
  <label><input type="checkbox" bind:checked={wire}> wireframe</label>
  <label title="a soft ambient light and a headlight on the camera; off shows the game's own shading alone"><input type="checkbox" bind:checked={lit}> lighting</label>
  {#if overlay}<label title="the stadium's collision panels: fences, walls, dugouts"><input type="checkbox" bind:checked={showLines}> collision</label>{/if}
  {#if overlay && showLines && tagLegend.length}<span class="legend">{#each tagLegend as l}<span title="{l.n} triangles"><i style="background:{l.css}"></i>{tagName(l.tag)}</span>{/each}</span>{/if}
  <button onclick={reset}>Reset view</button>
  <select bind:value={fmt} title="Download format">
    <option value="glb" title="glTF binary: the skeleton, the selected animation bank and the textures, all in one file">.glb</option>
    {#if !whole}<option value="obj" title="Wavefront OBJ: geometry in the current pose only - no skeleton, no animation, no vertex colours">.obj</option>{/if}
    <option value="dae" title="COLLADA, with the skeleton and the selected animation bank; downloads as a zip, because the document names its textures as files beside it">.dae (zip)</option>
  </select>
  <a class="btn" href={downloadUrl}>Download{whole ? ' (whole scene)' : ''}</a>
  <span class="dim">{msg}</span>
</div>
{#if clips.length}
  <div class="tools anim">
    <select bind:value={clip}>
      {#each clips as c}<option value={c.name}>{c.name} ({Math.round(c.duration * FPS)} frames)</option>{/each}
    </select>
    <button onclick={() => (playing = !playing)}>{playing ? '⏸ pause' : '▶ play'}</button>
    <input type="range" min="0" max={Math.max(1, Math.round(duration * FPS))} value={frame} oninput={e => seek(+(e.target as HTMLInputElement).value)} style="flex:1;min-width:120px">
    <span class="dim mono">frame {frame} / {Math.round(duration * FPS)}</span>
    <select bind:value={speed} title="speed">
      <option value={0.25}>¼×</option><option value={0.5}>½×</option><option value={1}>1×</option><option value={2}>2×</option>
    </select>
  </div>
{/if}
<canvas bind:this={canvas} style="height:{height}"></canvas>

<style>
  .tools { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-bottom: 8px; }  /* not .bar: app.css uses that for progress bars */
  .mono { font-family: ui-monospace, Consolas, monospace; font-size: 12px; }
  .legend { display: inline-flex; gap: 10px; flex-wrap: wrap; font-size: 11px; color: var(--dim); }
  .legend i { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 4px; vertical-align: -1px; }
  canvas { width: 100%; height: 65vh; min-height: 320px; display: block; border: 1px solid var(--line); border-radius: 6px; background: #101216; }
</style>

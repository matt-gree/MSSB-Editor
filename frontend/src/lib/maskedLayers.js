import * as THREE from 'three'

/**
 * C3 modes A,C sample a coverage mask at UV0 and a repeating picture at UV1.
 * The glTF base map combines them for readers with one set of coordinates.
 * @param {import('three/examples/jsm/loaders/GLTFLoader.js').GLTF} gltf
 */
export async function restoreMaskedLayers(gltf) {
  /** @type {Map<number, Promise<THREE.Texture>>} */
  const textures = new Map()
  /** @param {number} index @param {boolean} color */
  function layer(index, color) {
    const key = index * 2 + Number(color)
    let pending = textures.get(key)
    if (!pending) {
      pending = gltf.parser.getDependency('texture', index).then((/** @type {THREE.Texture} */ original) => {
        const t = original.clone()
        t.channel = color ? 1 : 0
        t.colorSpace = color ? THREE.SRGBColorSpace : THREE.NoColorSpace
        if (!color) {
          t.generateMipmaps = false
          t.minFilter = THREE.LinearFilter
        }
        t.needsUpdate = true
        return t
      })
      textures.set(key, pending)
    }
    return pending
  }
  /** @type {Set<THREE.MeshStandardMaterial>} */
  const materials = new Set()
  /** @type {Set<THREE.MeshStandardMaterial>} */
  const reflective = new Set()
  // Some trim stands slightly proud of the ground and has no coplanar
  // decal number. Draw it over the flat shading under its edges.
  let lastDecal = 0
  gltf.scene.traverse(o => {
    if (o instanceof THREE.Mesh) lastDecal = Math.max(lastDecal, o.material.userData?.decal ?? 0)
  })
  gltf.scene.traverse(o => {
    if (o instanceof THREE.Mesh && o.material.userData?.polishedLayer && o.geometry.hasAttribute('uv1')) {
      reflective.add(o.material)
    }
    if (o instanceof THREE.Mesh && o.geometry.hasAttribute('uv1') && o.material.userData?.maskedLayer) {
      materials.add(o.material)
      if (!o.material.userData.decal) o.renderOrder = lastDecal + 1
      const attr = o.geometry.getAttribute('color')
      if (attr) {
        // GX modulates the picture by the display-space vertex colour.
        const c = new THREE.Color()
        for (let i = 0; i < attr.count; i++) {
          c.fromBufferAttribute(attr, i).convertSRGBToLinear()
          attr.setXYZ(i, c.r, c.g, c.b)
        }
      }
    }
  })
  await Promise.all([...reflective].map(async material => {
    const {overlay, lookup, strength} = material.userData.polishedLayer
    const [detail, environment] = await Promise.all([layer(overlay, false), layer(lookup, false)])
    environment.wrapS = environment.wrapT = THREE.ClampToEdgeWrapping
    polished.set(material, {overlay: detail, lookup: environment, strength})
  }))
  await Promise.all([...materials].map(async material => {
    const {mask, color} = material.userData.maskedLayer
    const [alphaMap, map] = await Promise.all([layer(mask, false), layer(color, true)])
    material.map = map
    material.alphaMap = alphaMap
    material.transparent = true
    material.depthWrite = false
  }))
}

// Keep live GPU resources out of JSON userData when the viewer clones a model.
/** @type {WeakMap<THREE.Material, {overlay: THREE.Texture, lookup: THREE.Texture, strength: number}>} */
const polished = new WeakMap()

/**
 * C3 DisplayObject.c, modes 1 and 7, followed by a view-normal lookup.
 * Work in GX display space until both layers have been composited.
 * @param {THREE.Material} source
 * @param {THREE.Material} target
 */
export function applyPolishedLayer(source, target) {
  const layer = polished.get(source)
  if (!layer) return
  polished.set(target, layer)
  target.customProgramCacheKey = () => 'c3-polished'
  target.onBeforeCompile = shader => {
    shader.uniforms.c3Overlay = {value: layer.overlay}
    shader.uniforms.c3Lookup = {value: layer.lookup}
    shader.uniforms.c3Weight = {value: layer.strength / 255}
    shader.vertexShader = `
      #ifndef USE_UV1
        attribute vec2 uv1;
      #endif
      varying vec4 c3Coords;
    ` + shader.vertexShader.replace('#include <begin_vertex>', `
      #include <begin_vertex>
      c3Coords = vec4(uv1, .5 + normalize(normalMatrix * normal).xy * vec2(-.5,.5));
    `)
    shader.fragmentShader = `
      varying vec4 c3Coords;
      uniform sampler2D c3Overlay, c3Lookup;
      uniform float c3Weight;
    ` + shader.fragmentShader.replace('#include <color_fragment>', `
      vec3 baked = vec3(1.);
      #if defined(USE_COLOR) || defined(USE_COLOR_ALPHA)
        baked = vColor.rgb;
      #endif
      vec4 detail = texture2D(c3Overlay,c3Coords.xy);
      vec3 base = sRGBTransferOETF(diffuseColor).rgb;
      vec3 shaded = mix(base,detail.rgb,detail.a) * baked * baked;
      vec3 gx = mix(shaded,texture2D(c3Lookup,c3Coords.zw).rgb,c3Weight);
      diffuseColor.rgb = mix(pow((gx+.055)/1.055,vec3(2.4)),gx/12.92,lessThanEqual(gx,vec3(.04045)));
    `)
  }
}

/** @param {THREE.Material} material */
export function polishedTextures(material) {
  const layer = polished.get(material)
  return layer ? [layer.overlay, layer.lookup] : []
}

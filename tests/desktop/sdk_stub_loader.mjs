// Node.js ESM loader hooks stubbing Hermes Desktop's 3 runtime-provided modules
// (@hermes/plugin-sdk, react, react/jsx-runtime) so tests can import desktop/plugin.js
// directly under headless `node --test` with zero npm dependencies.

export async function resolve(specifier, context, nextResolve) {
  if (
    specifier === '@hermes/plugin-sdk' ||
    specifier === 'react' ||
    specifier === 'react/jsx-runtime'
  ) {
    return {
      shortCircuit: true,
      url: `stub:///${specifier}`
    }
  }
  return nextResolve(specifier, context)
}

export async function load(url, context, nextLoad) {
  if (url === 'stub:///@hermes/plugin-sdk') {
    return {
      shortCircuit: true,
      format: 'module',
      source: `
        export const __atoms = {
          focusedStoredSessionId: { value: 'sess-demo-001', get() { return this.value } },
          focusedSessionId: { value: 'sess-demo-001', get() { return this.value } },
          activeSessionId: { value: 'sess-demo-001', get() { return this.value } }
        }
        export const __notifications = []
        export const host = {
          state: __atoms,
          notify(msg) { __notifications.push(msg) },
          notifyError(err, msg) { __notifications.push({ kind: 'error', err, msg }) }
        }
        export function useValue(atom) {
          return atom && typeof atom.get === 'function' ? atom.get() : null
        }
      `
    }
  }

  if (url === 'stub:///react') {
    return {
      shortCircuit: true,
      format: 'module',
      source: `
        export function useState(init) {
          const val = typeof init === 'function' ? init() : init
          return [val, () => {}]
        }
        export function useEffect() {}
        export function useCallback(fn) { return fn }
        export function useMemo(fn) { return fn() }
        export function useRef(init) { return { current: init } }
      `
    }
  }

  if (url === 'stub:///react/jsx-runtime') {
    return {
      shortCircuit: true,
      format: 'module',
      source: `
        export function jsx(type, props, key) {
          return { $$vnode: true, type, props: props || {}, key }
        }
        export const jsxs = jsx
      `
    }
  }

  return nextLoad(url, context)
}

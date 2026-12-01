/** Utilitaire de mesure de performance pour les hooks de données. */

// Contrôlé par la variable d'env VITE_DEBUG_PERF=true (false par défaut en production)
const DEBUG_PERF = import.meta.env.VITE_DEBUG_PERF === 'true'

const T0 = performance.now()

const FETCH_TIMEOUT_MS = 10_000

/**
 * fetch() avec timeout : abandonne la requête si le serveur n'a pas commencé à répondre
 * (en-têtes HTTP reçus) au bout de FETCH_TIMEOUT_MS. Une fois la réponse commencée, le timeout
 * est annulé pour ne pas couper le téléchargement des gros JSON (routes, shapes).
 * En cas de timeout, la promesse est rejetée → comptée comme un échec par les hooks.
 */
export async function fetchWithTimeout(url: string): Promise<Response> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS)
  try {
    return await fetch(url, { signal: controller.signal })
  } finally {
    clearTimeout(timer)
  }
}

export async function perfFetch(label: string, url: string): Promise<Response> {
  const t = performance.now()
  if (DEBUG_PERF) {
    const sinceOpen = ((t - T0) / 1000).toFixed(2)
    console.log(`%c[PERF] ${label} ⏳ fetch start (T+${sinceOpen}s)`, 'color: #a3a3a3')
  }

  const res = await fetchWithTimeout(url)

  if (DEBUG_PERF) {
    const networkMs = (performance.now() - t).toFixed(0)
    const contentLength = res.headers.get('content-length')
    const sizeInfo = contentLength ? `${(+contentLength / 1024).toFixed(0)} KB` : 'taille inconnue'
    console.log(`%c[PERF] ${label} 🌐 réseau: ${networkMs}ms (${sizeInfo})`, 'color: #facc15')
  }

  return res
}

export function perfJson<T>(label: string, res: Response): Promise<T> {
  const t = performance.now()
  return res.json().then((data: T) => {
    if (DEBUG_PERF) {
      const parseMs = (performance.now() - t).toFixed(0)
      const sizeKB = (JSON.stringify(data).length / 1024).toFixed(0)
      console.log(`%c[PERF] ${label} 📦 JSON.parse: ${parseMs}ms (${sizeKB} KB dé-sérialisé)`, 'color: #fb923c')
    }
    return data
  })
}

export function perfDone(label: string, count: number | string, startTime: number) {
  if (!DEBUG_PERF) return
  const totalMs = (performance.now() - startTime).toFixed(0)
  const sinceOpen = ((performance.now() - T0) / 1000).toFixed(2)
  console.log(`%c[PERF] ${label} ✅ ${count} éléments — total: ${totalMs}ms (T+${sinceOpen}s)`, 'color: #4ade80; font-weight: bold')
}

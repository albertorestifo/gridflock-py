// Thin client for the GridFlock API contract. Nothing here knows parameter names.

export class ApiError extends Error {
  constructor(message, { status = 0, field = null } = {}) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.field = field;
  }
}

async function fail(res) {
  let message = `${res.status} ${res.statusText}`;
  let field = null;
  try {
    const body = await res.json();
    if (body && body.error) message = body.error;
    if (body && body.field) field = body.field;
  } catch { /* non-JSON error body */ }
  throw new ApiError(message, { status: res.status, field });
}

async function post(path, body, signal) {
  let res;
  try {
    res = await fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal,
    });
  } catch (err) {
    if (err.name === 'AbortError') throw err;
    throw new ApiError('Backend unreachable. Is the server running?');
  }
  if (!res.ok) await fail(res);
  return res;
}

export async function getSchema() {
  let res;
  try {
    res = await fetch('/api/schema');
  } catch {
    throw new ApiError('Backend unreachable. Is the server running?');
  }
  if (!res.ok) await fail(res);
  return res.json();
}

export async function postPlan(config, signal) {
  return (await post('/api/plan', { config }, signal)).json();
}

/** view: {mode:'layout'} | {mode:'plate', plate:int} | {mode:'stack', stack:int} -> ArrayBuffer (GLB) */
export async function postMesh(config, view, signal) {
  const body = view.mode === 'stack' ? { config, view: 'stack', stack: view.stack }
    : view.mode === 'plate' ? { config, view: 'plate', plate: view.plate }
      : { config, view: 'layout' };
  return (await post('/api/mesh', body, signal)).arrayBuffer();
}

/** format: '3mf' | 'stl-zip' -> {blob, filename} */
export async function postExport(config, format) {
  const res = await post('/api/export', { config, format });
  const cd = res.headers.get('Content-Disposition') || '';
  const m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(cd);
  const fallback = format === '3mf' ? 'gridflock_stacks.3mf' : 'gridflock_stl.zip';
  return { blob: await res.blob(), filename: m ? decodeURIComponent(m[1]) : fallback };
}

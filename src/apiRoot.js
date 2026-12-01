// API lives under the page path by default ('/api' locally, '/aicap/api' in production).
// VITE_API_ROOT lets a copy served from another path (e.g. /v2/) reuse the same API.
export const API_ROOT = import.meta.env.VITE_API_ROOT || `${import.meta.env.BASE_URL}api`

import { defineConfig } from 'vite'

const loopbackPeers = new Set(['127.0.0.1', '::1', '::ffff:127.0.0.1'])

export default defineConfig({
  plugins: [{
    name: 'local-monitoring-boundary',
    configureServer(server) {
      // Check the original peer before Vite forwards the request over loopback.
      server.middlewares.use('/api/monitoring-local', (request, response, next) => {
        if (loopbackPeers.has(request.socket.remoteAddress)) return next()
        response.writeHead(404).end()
      })
    },
  }],
  server: { host: '0.0.0.0', proxy: { '/api': process.env.AICAP_API_PROXY || 'http://127.0.0.1:8000' } },
})

/** @type {import('next').NextConfig} */
const isStandalone = process.env.NEXT_OUTPUT_MODE === 'standalone'

const nextConfig = {
  // Default to static HTML export ('out/') for $0/mo static hosting (Cloudflare Pages / GitHub Pages / Vercel).
  // Set NEXT_OUTPUT_MODE=standalone for containerized server builds (dashboard/Dockerfile).
  output: isStandalone ? 'standalone' : 'export',

  // Static export does not run Next.js's built-in image optimizer server.
  images: {
    unoptimized: true,
  },

  // Silence Turbopack warning when custom webpack config is present in Next.js 16+
  turbopack: {},

  webpack: (config, { isServer }) => {
    // Treat optional/peer dependencies of use-wallet as external so webpack does not fail on missing imports
    config.externals = [...(config.externals || []), {
      '@agoralabs-sh/avm-web-provider': 'commonjs @agoralabs-sh/avm-web-provider',
      '@walletconnect/modal': 'commonjs @walletconnect/modal',
      '@walletconnect/sign-client': 'commonjs @walletconnect/sign-client',
      'lute-connect': 'commonjs lute-connect',
      '@walletconnect/types': 'commonjs @walletconnect/types'
    }]

    if (!isServer) {
      try {
        const { webpackFallback } = require('@txnlab/use-wallet-react')
        config.resolve.fallback = {
          ...config.resolve.fallback,
          ...webpackFallback,
          '@agoralabs-sh/avm-web-provider': false,
          '@walletconnect/modal': false,
          '@walletconnect/sign-client': false,
          'lute-connect': false,
          '@walletconnect/types': false,
        }
      } catch {
        // use-wallet not yet installed, skip
      }
    }
    return config
  },
}

module.exports = nextConfig

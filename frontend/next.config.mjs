/** @type {import('next').NextConfig} */
// Production builds must use the default ".next" distDir. Dev/E2E runs
// MUST set NEXT_DIST_DIR to a dedicated directory (e.g. ".next-e2e") so a
// `next dev` server never overwrites the production build artifacts that
// the live `next start` service depends on.
const distDir = process.env.NEXT_DIST_DIR || ".next";

const nextConfig = {
  distDir,
  reactStrictMode: true,
  async rewrites() {
    return [
      {
        source: '/api/v1/:path*',
        destination: 'http://127.0.0.1:8090/api/v1/:path*',
      },
      {
        source: '/media/images/:path*',
        destination: 'http://127.0.0.1:8090/media/images/:path*',
      },
      {
        source: '/health',
        destination: 'http://127.0.0.1:8090/health',
      },
    ];
  },
};

export default nextConfig;

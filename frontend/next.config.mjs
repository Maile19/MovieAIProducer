/** @type {import('next').NextConfig} */
// Production builds must use the default ".next" distDir. Dev/E2E runs
// MUST set NEXT_DIST_DIR to a dedicated directory (e.g. ".next-e2e") so a
// `next dev` server never overwrites the production build artifacts that
// the live `next start` service depends on.
const distDir = process.env.NEXT_DIST_DIR || ".next";
const apiOrigin = (
  process.env.INTERNAL_API_URL ||
  process.env.NEXT_PUBLIC_API_URL ||
  "http://127.0.0.1:8090"
).replace(/\/+$/, "");

const nextConfig = {
  distDir,
  reactStrictMode: true,
  async rewrites() {
    return [
      {
        source: '/api/v1/:path*',
        destination: `${apiOrigin}/api/v1/:path*`,
      },
      {
        source: '/api/flow/:path*',
        destination: `${apiOrigin}/api/flow/:path*`,
      },
      {
        source: '/media/images/:path*',
        destination: `${apiOrigin}/media/images/:path*`,
      },
      {
        source: '/health',
        destination: `${apiOrigin}/health`,
      },
    ];
  },
};

export default nextConfig;

/** @type {import('next').NextConfig} */
const nextConfig = {
  // The Docker stack and the browser tests also open the dev server through 127.0.0.1.
  allowedDevOrigins: ["127.0.0.1"],
  agentRules: false,
  experimental: { serverActions: { bodySizeLimit: "12mb" }, agentUpgrade: false },
  async headers() {
    return ["/forgot-password", "/reset-password", "/accept-invitation"].map((source) => ({ source, headers: [
      { key: "Referrer-Policy", value: "no-referrer" },
      { key: "X-Robots-Tag", value: "noindex, nofollow" },
      { key: "Cache-Control", value: "no-store" },
    ] }));
  },
};

export default nextConfig;


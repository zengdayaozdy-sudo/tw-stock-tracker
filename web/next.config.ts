import type { NextConfig } from "next";

const translationFiles = [".translation/**/*", "node_modules/onnxruntime-node/bin/napi-v3/linux/x64/*"];

const nextConfig: NextConfig = {
  serverExternalPackages: ["@huggingface/transformers", "onnxruntime-node"],
  outputFileTracingIncludes: {
    "/": translationFiles,
    "/api/mcp": translationFiles,
    "/api/mcp/*": translationFiles,
  },
  outputFileTracingExcludes: {
    "/*": ["win32", "darwin", "linux/arm64"].map(os =>
      `node_modules/onnxruntime-node/bin/napi-v3/${os}/**/*`),
  },
  poweredByHeader: false,
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          { key: "X-Frame-Options", value: "DENY" },
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "Referrer-Policy", value: "same-origin" },
          { key: "X-Robots-Tag", value: "noindex, nofollow" },
        ],
      },
    ];
  },
};

export default nextConfig;

import assert from "node:assert/strict";
import { describe, it } from "node:test";
import serverMetadata from "../../server.json" with { type: "json" };
import { GET } from "../app/.well-known/mcp/server-card.json/route.ts";
import config from "../next.config.ts";

describe("MCP server card", () => {
  it("keeps discovery public without credentials alongside web security headers", async () => {
    const rules = await config.headers?.();
    assert.deepEqual(rules?.find(({ source }) => source === "/:path*")?.headers, [
      { key: "X-Content-Type-Options", value: "nosniff" },
      { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
    ]);
    const response = GET();
    assert.equal(response.headers.get("Access-Control-Allow-Origin"), "*");
    assert.equal(response.headers.get("Access-Control-Allow-Credentials"), null);
    assert.equal(response.headers.get("Set-Cookie"), null);
  });

  it("serves the package metadata and both remote endpoints", async () => {
    const response = GET();
    const card = await response.json();

    assert.equal(response.status, 200);
    assert.equal(response.headers.get("Access-Control-Allow-Origin"), "*");
    assert.equal(card.$schema, "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json");
    assert.equal(card.name, serverMetadata.name);
    assert.equal(card.version, serverMetadata.version);
    assert.deepEqual(
      card.remotes.map((remote: { url: string }) => remote.url),
      [`${serverMetadata.websiteUrl}/mcp`, `${serverMetadata.websiteUrl}/mcp/open-data`],
    );
    assert.deepEqual(
      card.remotes.map((remote: { headers: unknown }) => remote.headers),
      [
        [
          {
            name: "Authorization",
            description: "Bearer Voa key (sk_voa_...).",
            isRequired: true,
            isSecret: true,
          },
        ],
        [
          {
            name: "Authorization",
            description: "Bearer token: OAuth access token or Voa key (sk_voa_...).",
            isRequired: true,
            isSecret: true,
          },
        ],
      ],
    );
  });
});

import assert from "node:assert/strict";
import { describe, it } from "node:test";
import serverMetadata from "../../server.json" with { type: "json" };
import { GET } from "../app/.well-known/mcp/server-card.json/route.ts";

describe("MCP server card", () => {
  it("serves the package metadata and both remote endpoints", async () => {
    const response = GET();
    const card = await response.json();

    assert.equal(response.status, 200);
    assert.equal(card.$schema, "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json");
    assert.equal(card.name, serverMetadata.name);
    assert.equal(card.version, serverMetadata.version);
    assert.deepEqual(
      card.remotes.map((remote: { url: string }) => remote.url),
      [`${serverMetadata.websiteUrl}/mcp`, `${serverMetadata.websiteUrl}/mcp/open-data`],
    );
    for (const remote of card.remotes) {
      assert.deepEqual(remote.headers, [
        {
          name: "Authorization",
          description: "Bearer token: OAuth access token or Voa key (sk_voa_...).",
          isRequired: true,
          isSecret: true,
        },
      ]);
    }
  });
});

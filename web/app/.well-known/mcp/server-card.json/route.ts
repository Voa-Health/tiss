import serverMetadata from "../../../../../server.json" with { type: "json" };

const schemaUrl = "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json";

export const dynamic = "force-static";

export function GET() {
  const baseUrl = serverMetadata.websiteUrl;
  return Response.json(
    {
      $schema: schemaUrl,
      name: serverMetadata.name,
      version: serverMetadata.version,
      title: "Voa TISS MCP Server",
      description: serverMetadata.description,
      websiteUrl: baseUrl,
      repository: serverMetadata.repository,
      remotes: [
        {
          type: "streamable-http",
          url: `${baseUrl}/mcp`,
          headers: [
            {
              name: "Authorization",
              description: "Bearer Voa key (sk_voa_...).",
              isRequired: true,
              isSecret: true,
            },
          ],
        },
        {
          type: "streamable-http",
          url: `${baseUrl}/mcp/open-data`,
          headers: [
            {
              name: "Authorization",
              description: "Bearer token: OAuth access token or Voa key (sk_voa_...).",
              isRequired: true,
              isSecret: true,
            },
          ],
        },
      ],
    },
    { headers: { "Access-Control-Allow-Origin": "*" } },
  );
}

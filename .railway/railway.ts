// Replaces railway.json (Railway's Config as Code, deprecated; 30 Nov 2026).
// Railway does not read this file on deploy: run `railway config plan` then
// `railway config apply` from the repo (SDK installed here in .railway/ so the
// Python app gets no package.json). Variables stay on Railway (unmanaged).
import { defineRailway, github, project, service } from "railway/iac";
// This repository manages only its own resources in the environment. Other
// repositories export their own partial name.
// See https://docs.railway.com/infrastructure-as-code#multi-repo-projects
export const partial = "mcp-ga";
export default defineRailway(() => {
  const mcpGa = service("mcp-ga", {
    source: github("meditodigital/mcp-ga", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "RAILPACK" },
    replicas: { "us-west2": 1 },
  });

  return project("medito-gsc-ga4", {
    variables: { managed: false },
    resources: [mcpGa],
  });
});

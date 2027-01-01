"""Conventional Vercel ASGI entrypoint for the mock-only review candidate."""

from analytics_mcp.vercel_app import app as preview_app

app = preview_app

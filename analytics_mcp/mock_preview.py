"""Synthetic MCP fixtures. No live coordinator, credentials, or API dependency.

Tool names and core inputs match the stdio server. Outputs deliberately use an
explicit mock envelope and fixed sample data, not live GA response schemas.
"""

import json

from mcp import types
from mcp.server.lowlevel import Server

_PROPERTY = {"anyOf": [{"type": "integer"}, {"type": "string"}]}
_STRINGS = {"type": "array", "items": {"type": "string"}}
_OBJECTS = {"type": "array", "items": {"type": "object"}}
_REPORT = {"dimensions": _STRINGS, "metrics": _STRINGS}
_FILTERS = {
    "dimension_filter": {"type": "object"},
    "metric_filter": {"type": "object"},
    "order_bys": _OBJECTS,
    "limit": {"type": "integer"},
    "offset": {"type": "integer"},
    "return_property_quota": {"type": "boolean"},
}
_DATE_REPORT = {**_REPORT, "date_ranges": _OBJECTS}
_DEFINITIONS = {
    "get_account_summaries": ({}, [], {"accounts": [{"name": "Synthetic account"}]}),
    "list_google_ads_links": ({}, ["property_id"], {"links": []}),
    "get_property_details": ({}, ["property_id"], {"displayName": "Synthetic property"}),
    "list_property_annotations": ({}, ["property_id"], {"annotations": []}),
    "get_custom_dimensions_and_metrics": (
        {}, ["property_id"], {"dimensions": [], "metrics": []}
    ),
    "run_report": (
        {**_DATE_REPORT, **_FILTERS, "currency_code": {"type": "string"}},
        ["property_id", "date_ranges", "dimensions", "metrics"],
        {"rows": [{"dimension": "Synthetic campaign", "sessions": 42}]},
    ),
    "run_realtime_report": (
        {**_REPORT, **_FILTERS},
        ["property_id", "dimensions", "metrics"],
        {"activeUsers": 3},
    ),
    "run_funnel_report": (
        {
            "funnel_steps": _OBJECTS,
            "date_ranges": _OBJECTS,
            "funnel_breakdown": {"type": "object"},
            "funnel_next_action": {"type": "object"},
            "segments": _OBJECTS,
            "return_property_quota": {"type": "boolean"},
        },
        ["property_id", "funnel_steps"],
        {"steps": [{"name": "Synthetic visit", "users": 20}]},
    ),
    "run_conversions_report": (
        {
            **_DATE_REPORT, **_FILTERS,
            "conversion_spec": {"type": "object"},
            "currency_code": {"type": "string"},
        },
        ["property_id", "date_ranges", "dimensions", "metrics", "conversion_spec"],
        {"conversions": 2},
    ),
}


def create_mock_server():
    server = Server(name="Google Analytics MCP — MOCK PREVIEW")

    @server.list_tools()
    async def list_tools():
        return [
            types.Tool(
                name=name,
                description=f"MOCK ONLY: {name}; fixed synthetic fixture, not real analytics.",
                inputSchema={
                    "type": "object",
                    "properties": (
                        {"property_id": _PROPERTY, **fields}
                        if "property_id" in required else fields
                    ),
                    "required": required,
                    "additionalProperties": False,
                },
            )
            for name, (fields, required, _) in _DEFINITIONS.items()
        ]

    @server.call_tool()
    async def call_tool(name, arguments):
        # The SDK checks input schemas. Never interpret parameters as credentials,
        # URLs, queries, or real property identifiers; no user input is echoed.
        if name not in _DEFINITIONS:
            raise ValueError("Unknown mock tool")
        return [
            types.TextContent(
                type="text",
                text=json.dumps(
                    {
                        "data_mode": "mock",
                        "synthetic": True,
                        "notice": "Fixed synthetic fixture; not real Google Analytics data.",
                        "tool": name,
                        "data": _DEFINITIONS[name][2],
                    }
                ),
            )
        ]

    return server

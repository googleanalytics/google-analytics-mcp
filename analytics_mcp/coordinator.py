# Copyright 2025 Google LLC All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Module declaring the singleton MCP server.

The singleton allows other modules to register their tools with the same MCP
server.
"""

# MCP Server Imports
import json
import sys
from json import tool
from mcp import types as mcp_types  # Use alias to avoid conflict
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.lowlevel import Server

# ADK Tool Imports
from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.mcp_tool.conversion_utils import adk_to_mcp_tool_type
from google.api_core import exceptions as google_exceptions

from analytics_mcp.tools.admin.info import (
    get_account_summaries,
    list_google_ads_links,
    get_property_details,
    list_property_annotations,
    create_property_annotation,
)
from analytics_mcp.tools.admin.config import (
    create_custom_dimension,
    create_key_event,
    list_key_events,
)
from analytics_mcp.tools.client import (
    set_allow_write,
    set_require_request_credentials,
    use_request_access_token,
)
from analytics_mcp.tools.reporting.core import (
    run_report,
    _run_report_description,
)
from analytics_mcp.tools.reporting.realtime import (
    run_realtime_report,
    _run_realtime_report_description,
)
from analytics_mcp.tools.reporting.metadata import (
    get_custom_dimensions_and_metrics,
)
from analytics_mcp.tools.reporting.funnel import (
    run_funnel_report,
    _run_funnel_report_description,
)
from analytics_mcp.tools.reporting.conversions import (
    run_conversions_report,
    _run_conversions_report_description,
)
from analytics_mcp.tools.reporting.report_tasks import (
    run_report_task,
    _run_report_task_description,
)

run_report_with_description = FunctionTool(run_report)
run_report_with_description.description = _run_report_description()
run_realtime_report_with_description = FunctionTool(run_realtime_report)
run_realtime_report_with_description.description = (
    _run_realtime_report_description()
)
run_funnel_report_with_description = FunctionTool(run_funnel_report)
run_funnel_report_with_description.description = (
    _run_funnel_report_description()
)
run_conversions_report_with_description = FunctionTool(run_conversions_report)
run_conversions_report_with_description.description = (
    _run_conversions_report_description()
)
run_report_task_with_description = FunctionTool(run_report_task)
run_report_task_with_description.description = _run_report_task_description()

# Instantiate the read-only ADK tools
read_only_tools = [
    FunctionTool(get_account_summaries),
    FunctionTool(list_google_ads_links),
    FunctionTool(get_property_details),
    FunctionTool(list_property_annotations),
    FunctionTool(list_key_events),
    FunctionTool(get_custom_dimensions_and_metrics),
    run_report_with_description,
    run_report_task_with_description,
    run_realtime_report_with_description,
    run_funnel_report_with_description,
    run_conversions_report_with_description,
]

# Instantiate the write ADK tools (only enabled when --allow-write is set)
write_tools = [
    FunctionTool(create_property_annotation),
    FunctionTool(create_custom_dimension),
    FunctionTool(create_key_event),
]

_READ_ONLY_TOOL_NAMES = {t.name for t in read_only_tools}
_WRITE_TOOL_NAMES = {t.name for t in write_tools}
_WRITE_PERMISSION_DENIED_HINT = (
    " Hint: Write tools require the"
    " 'https://www.googleapis.com/auth/analytics.edit' OAuth scope and at least"
    " the Marketer or Editor role on the Google Analytics property. If using"
    " Application Default Credentials (ADC), re-authenticate with: gcloud auth"
    " application-default login --scopes="
    "https://www.googleapis.com/auth/analytics.readonly,"
    "https://www.googleapis.com/auth/analytics.edit,"
    "https://www.googleapis.com/auth/cloud-platform"
    " --client-id-file=YOUR_CLIENT_JSON_FILE"
)


def sanitize_mcp_schema_properties(node: dict) -> None:
    """Ensure additionalProperties is a boolean value to satisfy certain MCP clients.

    This addresses issues with clients like Claude Desktop that fail when
    additionalProperties is a schema object instead of a boolean.
    """
    if not isinstance(node, dict):
        return

    # Check and update the current node
    if "additionalProperties" in node:
        val = node["additionalProperties"]
        if not isinstance(val, bool):
            node["additionalProperties"] = True

    # Traverse children
    for key, child in node.items():
        if isinstance(child, dict):
            sanitize_mcp_schema_properties(child)
        elif isinstance(child, list):
            for element in child:
                if isinstance(element, dict):
                    sanitize_mcp_schema_properties(element)


def _prepare_mcp_tools(
    adk_tools: list[FunctionTool],
) -> list[mcp_types.Tool]:
    """Converts ADK tools to MCP tools and sanitizes their schemas."""
    converted_tools = [adk_to_mcp_tool_type(t) for t in adk_tools]

    # Update the input_schema for tools that do not have parameters.
    # TODO: This is a bug in the ADK and can be removed once it is fixed.
    # https://github.com/google/adk-python/issues/948
    for mcp_tool in converted_tools:
        # Check if input_schema is empty
        if mcp_tool.input_schema == {}:
            mcp_tool.input_schema = {"type": "object", "properties": {}}
        # Fix union type hints generating spurious "type": "null"
        for prop in mcp_tool.input_schema.get("properties", {}).values():
            if "anyOf" in prop and prop.get("type") == "null":
                del prop["type"]

        # Ensure additionalProperties is compatible with all MCP clients
        sanitize_mcp_schema_properties(mcp_tool.input_schema)

        # Attach MCP ToolAnnotations so hosts know which tools are read-only
        if mcp_tool.name in _READ_ONLY_TOOL_NAMES:
            mcp_tool.annotations = mcp_types.ToolAnnotations(
                read_only_hint=True,
                destructive_hint=False,
                open_world_hint=True,
            )
        else:
            mcp_tool.annotations = mcp_types.ToolAnnotations(
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=False,
                open_world_hint=True,
            )

        # Explicitly mark required fields for reporting tools to guide the LLM
        if mcp_tool.name == "run_report":
            mcp_tool.input_schema["required"] = [
                "property_id",
                "date_ranges",
                "dimensions",
                "metrics",
            ]
        elif mcp_tool.name == "run_realtime_report":
            mcp_tool.input_schema["required"] = [
                "property_id",
                "dimensions",
                "metrics",
            ]
        elif mcp_tool.name == "run_conversions_report":
            mcp_tool.input_schema["required"] = [
                "property_id",
                "date_ranges",
                "dimensions",
                "metrics",
                "conversion_spec",
            ]
        elif mcp_tool.name == "run_report_task":
            mcp_tool.input_schema["required"] = [
                "property_id",
                "date_ranges",
                "dimensions",
                "metrics",
            ]
        elif mcp_tool.name == "create_property_annotation":
            mcp_tool.input_schema["required"] = [
                "property_id",
                "title",
                "start_date",
            ]
        elif mcp_tool.name == "create_custom_dimension":
            mcp_tool.input_schema["required"] = [
                "property_id",
                "parameter_name",
            ]
        elif mcp_tool.name == "create_key_event":
            mcp_tool.input_schema["required"] = ["property_id", "event_name"]

    return converted_tools


_READ_ONLY_MCP_TOOLS = _prepare_mcp_tools(read_only_tools)
_WRITE_MCP_TOOLS = _prepare_mcp_tools(write_tools)


def _extract_bearer_token(ctx) -> str | None:
    """Extracts an OAuth2 Bearer token from the MCP request context if present."""
    # Path 1: When built-in MCP OAuth (--oauth) is enabled, the MCP SDK's
    # AuthContextMiddleware validates the opaque MCP token and stores the
    # resulting GoogleAccessToken in a ContextVar accessible via
    # get_access_token(). Resolve the upstream Google access token kept
    # server-side so raw Google tokens never leave the server.
    auth_token = get_access_token()
    if auth_token:
        upstream_token = getattr(auth_token, "google_access_token", None)
        if upstream_token:
            return upstream_token
        if auth_token.token:
            return auth_token.token

    # Path 2: In pass-through HTTP mode (--transport=http without --oauth),
    # an upstream agent framework (e.g. Google ADK) handles OAuth and forwards
    # the user's token in the raw HTTP Authorization header. In stdio mode,
    # ctx.request is None, so this returns None cleanly.
    request = getattr(ctx, "request", None)
    headers = getattr(request, "headers", None)
    if headers is None:
        return None

    # Check both lowercase (ASGI/Starlette Headers) and capitalized (plain dict
    # test doubles) header keys, then parse RFC 6750 "Bearer <token>" syntax.
    auth_header = headers.get("authorization") or headers.get("Authorization")
    if not isinstance(auth_header, str):
        return None

    parts = auth_header.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
        return parts[1].strip()
    return None


def create_server(
    allow_write: bool = False,
    require_request_credentials: bool = False,
) -> Server:
    """Creates and configures an MCP Server instance."""
    set_allow_write(allow_write)
    set_require_request_credentials(require_request_credentials)
    active_tools = list(read_only_tools)
    active_mcp_tools = list(_READ_ONLY_MCP_TOOLS)
    if allow_write:
        active_tools.extend(write_tools)
        active_mcp_tools.extend(_WRITE_MCP_TOOLS)
    active_tool_map = {t.name: t for t in active_tools}

    async def list_tools(
        ctx=None,
        params: mcp_types.PaginatedRequestParams | None = None,
    ) -> mcp_types.ListToolsResult:
        return mcp_types.ListToolsResult(tools=active_mcp_tools)

    async def call_mcp_tool(
        ctx,
        params: mcp_types.CallToolRequestParams,
    ) -> mcp_types.CallToolResult:
        name = params.name
        arguments = params.arguments or {}
        if name in active_tool_map:
            adk_tool = active_tool_map[name]
            bearer_token = _extract_bearer_token(ctx)
            if require_request_credentials and not bearer_token:
                error_text = json.dumps(
                    {
                        "error": (
                            f"Failed to execute tool '{name}': Missing OAuth "
                            "access token. Provide an 'Authorization: Bearer "
                            "<token>' header or enable OAuth on the server."
                        )
                    }
                )
                return mcp_types.CallToolResult(
                    content=[
                        mcp_types.TextContent(type="text", text=error_text)
                    ],
                    is_error=True,
                )

            cred_ctx = use_request_access_token(
                bearer_token,
                allow_write=allow_write,
                require_request_credentials=require_request_credentials,
            )
            try:
                with cred_ctx:
                    adk_tool_response = await adk_tool.run_async(
                        args=arguments,
                        tool_context=None,
                    )
                # Serialize the ADK tool response to JSON for MCP response
                response_text = json.dumps(adk_tool_response, indent=2)
                # MCP expects a CallToolResult with mcp_types.Content parts
                return mcp_types.CallToolResult(
                    content=[
                        mcp_types.TextContent(type="text", text=response_text)
                    ]
                )

            except Exception as e:
                print(
                    f"MCP Server: Error executing ADK tool '{name}': {e}",
                    file=sys.stderr,
                )
                error_msg = f"Failed to execute tool '{name}': {str(e)}"
                if name in _WRITE_TOOL_NAMES and isinstance(
                    e, google_exceptions.Forbidden
                ):
                    error_msg += _WRITE_PERMISSION_DENIED_HINT
                # Return an error message in MCP format
                error_text = json.dumps({"error": error_msg})
                return mcp_types.CallToolResult(
                    content=[
                        mcp_types.TextContent(type="text", text=error_text)
                    ],
                    is_error=True,
                )

        if name in _WRITE_TOOL_NAMES:
            error_text = json.dumps(
                {
                    "error": (
                        f"Tool '{name}' is a write tool and is disabled by"
                        " default. Start the server with the --allow-write flag"
                        " to enable write tools."
                    )
                }
            )
        else:
            error_text = json.dumps(
                {"error": f"Tool '{name}' not implemented by this server."}
            )
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text=error_text)],
            is_error=True,
        )

    return Server(
        name="Google Analytics MCP Server",
        on_list_tools=list_tools,
        on_call_tool=call_mcp_tool,
    )

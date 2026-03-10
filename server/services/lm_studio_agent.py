"""LM Studio Agent — replaces claude-agent-sdk for local POC.

Uses the OpenAI SDK to call LM Studio (running at localhost:1234) with
Databricks tools exposed as OpenAI function definitions. Implements the
same agentic loop and SSE event contract as the original agent.py so
the router and frontend require no changes.

SSE events emitted (matching frontend contract):
  {"type": "text_delta", "text": "..."}
  {"type": "tool_use", "tool_id": "...", "tool_name": "...", "tool_input": {...}}
  {"type": "tool_result", "tool_use_id": "...", "content": "...", "is_error": false}
  {"type": "result", "session_id": null, "duration_ms": ..., "is_error": false, "num_turns": ...}
  {"type": "error", "error": "..."}
  {"type": "keepalive", ...}
"""

import json
import logging
import os
import time
import traceback
from typing import AsyncIterator

from openai import AsyncOpenAI

from databricks_tools_core.auth import set_databricks_auth, clear_databricks_auth
from databricks_tools_core.sql.sql import execute_sql
from databricks_tools_core.sql.warehouse import list_warehouses
from databricks_tools_core.unity_catalog.tables import list_tables, get_table
from databricks_tools_core.unity_catalog.catalogs import list_catalogs
from databricks_tools_core.unity_catalog.schemas import list_schemas
from databricks_tools_core.compute.execution import execute_databricks_command, list_clusters
from databricks_tools_core.jobs.jobs import list_jobs
from databricks_tools_core.unity_catalog.volume_files import list_volume_files

logger = logging.getLogger(__name__)

# Maximum agentic turns before bailing out
MAX_TURNS = 20

# ---------------------------------------------------------------------------
# Tool definitions (OpenAI function format)
# ---------------------------------------------------------------------------

TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "execute_sql",
            "description": "Execute a SQL query on a Databricks SQL Warehouse and return the results.",
            "parameters": {
                "type": "object",
                "properties": {
                    "sql_query": {"type": "string", "description": "SQL query to execute"},
                    "warehouse_id": {"type": "string", "description": "Optional warehouse ID. Auto-selected if omitted."},
                    "catalog": {"type": "string", "description": "Optional default catalog context"},
                    "schema": {"type": "string", "description": "Optional default schema context"},
                },
                "required": ["sql_query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_tables",
            "description": "List all tables in a Unity Catalog schema.",
            "parameters": {
                "type": "object",
                "properties": {
                    "catalog_name": {"type": "string", "description": "Catalog name"},
                    "schema_name": {"type": "string", "description": "Schema name"},
                },
                "required": ["catalog_name", "schema_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_table_details",
            "description": "Get detailed metadata about a specific Unity Catalog table.",
            "parameters": {
                "type": "object",
                "properties": {
                    "full_table_name": {
                        "type": "string",
                        "description": "Fully qualified table name: catalog.schema.table",
                    }
                },
                "required": ["full_table_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_catalogs",
            "description": "List all Unity Catalogs available in the workspace.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_schemas",
            "description": "List all schemas in a Unity Catalog.",
            "parameters": {
                "type": "object",
                "properties": {
                    "catalog_name": {"type": "string", "description": "Catalog name"}
                },
                "required": ["catalog_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_warehouses",
            "description": "List Databricks SQL warehouses available in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "Max warehouses to return (default 20)"}
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "execute_code",
            "description": "Execute Python or SQL code on a Databricks cluster via the Execution Context API.",
            "parameters": {
                "type": "object",
                "properties": {
                    "cluster_id": {"type": "string", "description": "Databricks cluster ID"},
                    "code": {"type": "string", "description": "Code to execute"},
                    "language": {
                        "type": "string",
                        "enum": ["python", "sql", "scala", "r"],
                        "description": "Language (default: python)",
                    },
                },
                "required": ["cluster_id", "code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_clusters",
            "description": "List Databricks clusters available in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filter_running": {
                        "type": "boolean",
                        "description": "If true, only return running clusters",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_jobs",
            "description": "List Databricks Jobs in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "Max jobs to return (default 20)"}
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_volume_files",
            "description": "List files and directories inside a Unity Catalog Volume path.",
            "parameters": {
                "type": "object",
                "properties": {
                    "volume_path": {
                        "type": "string",
                        "description": "Volume path, e.g. /Volumes/catalog/schema/volume/",
                    },
                    "max_results": {"type": "integer", "description": "Max entries to return"},
                },
                "required": ["volume_path"],
            },
        },
    },
]


# ---------------------------------------------------------------------------
# Tool dispatcher
# ---------------------------------------------------------------------------

def _dispatch_tool(name: str, args: dict) -> str:
    """Execute a tool call and return the result as a JSON string."""
    try:
        if name == "execute_sql":
            rows = execute_sql(
                sql_query=args["sql_query"],
                warehouse_id=args.get("warehouse_id"),
                catalog=args.get("catalog"),
                schema=args.get("schema"),
            )
            return json.dumps(rows, default=str)

        elif name == "list_tables":
            tables = list_tables(args["catalog_name"], args["schema_name"])
            return json.dumps(
                [
                    {
                        "name": t.name,
                        "full_name": t.full_name,
                        "table_type": str(t.table_type) if t.table_type else None,
                        "comment": t.comment,
                    }
                    for t in tables
                ],
                default=str,
            )

        elif name == "get_table_details":
            t = get_table(args["full_table_name"])
            columns = []
            if t.columns:
                columns = [
                    {
                        "name": c.name,
                        "type_text": c.type_text,
                        "comment": c.comment,
                    }
                    for c in t.columns
                ]
            return json.dumps(
                {
                    "name": t.name,
                    "full_name": t.full_name,
                    "table_type": str(t.table_type) if t.table_type else None,
                    "comment": t.comment,
                    "columns": columns,
                },
                default=str,
            )

        elif name == "list_catalogs":
            catalogs = list_catalogs()
            return json.dumps(
                [{"name": c.name, "comment": c.comment} for c in catalogs],
                default=str,
            )

        elif name == "list_schemas":
            schemas = list_schemas(args["catalog_name"])
            return json.dumps(
                [{"name": s.name, "full_name": s.full_name, "comment": s.comment} for s in schemas],
                default=str,
            )

        elif name == "list_warehouses":
            warehouses = list_warehouses(limit=args.get("limit", 20))
            return json.dumps(warehouses, default=str)

        elif name == "execute_code":
            result = execute_databricks_command(
                cluster_id=args["cluster_id"],
                code=args["code"],
                language=args.get("language", "python"),
            )
            return json.dumps(
                {"status": result.status, "output": result.output, "error": result.error},
                default=str,
            )

        elif name == "list_clusters":
            clusters = list_clusters(filter_running=args.get("filter_running", False))
            return json.dumps(
                [
                    {
                        "cluster_id": c.cluster_id,
                        "cluster_name": c.cluster_name,
                        "state": str(c.state) if c.state else None,
                    }
                    for c in clusters
                ],
                default=str,
            )

        elif name == "list_jobs":
            jobs = list_jobs(limit=args.get("limit", 20))
            return json.dumps(jobs, default=str)

        elif name == "manage_volume_files":
            files = list_volume_files(
                volume_path=args["volume_path"],
                max_results=args.get("max_results"),
            )
            return json.dumps(
                [
                    {
                        "path": f.path,
                        "is_dir": f.is_dir,
                        "file_size": f.file_size,
                        "last_modified": f.last_modified,
                    }
                    for f in files
                ],
                default=str,
            )

        else:
            return json.dumps({"error": f"Unknown tool: {name}"})

    except Exception as e:
        logger.error(f"Tool {name} failed: {e}", exc_info=True)
        return json.dumps({"error": str(e)})


# ---------------------------------------------------------------------------
# System prompt builder
# ---------------------------------------------------------------------------

def _build_system_prompt(
    default_catalog: str | None,
    default_schema: str | None,
    warehouse_id: str | None,
    cluster_id: str | None,
) -> str:
    ctx_parts = []
    if default_catalog:
        ctx_parts.append(f"Default catalog: {default_catalog}")
    if default_schema:
        ctx_parts.append(f"Default schema: {default_schema}")
    if warehouse_id:
        ctx_parts.append(f"Default SQL warehouse ID: {warehouse_id}")
    if cluster_id:
        ctx_parts.append(f"Default cluster ID: {cluster_id}")

    ctx_block = "\n".join(ctx_parts) if ctx_parts else "No defaults configured."

    return f"""You are a Databricks data assistant with access to Unity Catalog, SQL warehouses, clusters, and jobs.

Workspace context:
{ctx_block}

Use the available tools to answer the user's question. Prefer execute_sql for data queries.
When listing tables, use list_tables with the catalog and schema. Always present results clearly.
"""


# ---------------------------------------------------------------------------
# Main streaming function
# ---------------------------------------------------------------------------

async def stream_agent_response(
    project_id: str,
    message: str,
    session_id: str | None = None,
    cluster_id: str | None = None,
    default_catalog: str | None = None,
    default_schema: str | None = None,
    warehouse_id: str | None = None,
    databricks_host: str | None = None,
    databricks_token: str | None = None,
    is_cancelled_fn: callable = None,
    **kwargs,  # absorb unused params (fmapi_*, mlflow, workspace_folder, etc.)
) -> AsyncIterator[dict]:
    """Stream LM Studio agent response with Databricks tool support.

    Matches the SSE event contract of the original claude-agent-sdk implementation.
    Unused parameters are absorbed via **kwargs for drop-in compatibility.
    """
    lm_studio_url = os.environ.get("LM_STUDIO_URL", "http://localhost:1234/v1")
    model = os.environ.get("LM_STUDIO_MODEL", "openai/gpt-oss-20b")
    cancel_check = is_cancelled_fn if is_cancelled_fn else lambda: False

    logger.info(f"LM Studio agent starting: project={project_id}, model={model}, message={message[:80]}...")

    set_databricks_auth(databricks_host, databricks_token)

    start_ms = time.time() * 1000
    num_turns = 0

    try:
        client = AsyncOpenAI(base_url=lm_studio_url, api_key="lm-studio")

        system_prompt = _build_system_prompt(
            default_catalog=default_catalog,
            default_schema=default_schema,
            warehouse_id=warehouse_id,
            cluster_id=cluster_id,
        )

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": message},
        ]

        for turn in range(MAX_TURNS):
            if cancel_check():
                logger.info("Agent cancelled before turn %d", turn)
                yield {"type": "cancelled"}
                return

            num_turns += 1
            logger.info(f"[LM Studio] Turn {turn + 1}/{MAX_TURNS}")

            # ----------------------------------------------------------------
            # Stream one completion from LM Studio
            # ----------------------------------------------------------------
            accumulated_text = ""
            tool_calls_acc: dict[int, dict] = {}  # index -> partial tool call

            stream = await client.chat.completions.create(
                model=model,
                messages=messages,
                tools=TOOL_DEFINITIONS,
                tool_choice="auto",
                stream=True,
            )

            finish_reason = None
            async for chunk in stream:
                if cancel_check():
                    yield {"type": "cancelled"}
                    return

                choice = chunk.choices[0] if chunk.choices else None
                if choice is None:
                    continue

                finish_reason = choice.finish_reason
                delta = choice.delta

                # Text content
                if delta.content:
                    accumulated_text += delta.content
                    yield {"type": "text_delta", "text": delta.content}

                # Tool call fragments
                if delta.tool_calls:
                    for tc in delta.tool_calls:
                        idx = tc.index
                        if idx not in tool_calls_acc:
                            tool_calls_acc[idx] = {
                                "id": tc.id or "",
                                "name": "",
                                "arguments": "",
                            }
                        if tc.id:
                            tool_calls_acc[idx]["id"] = tc.id
                        if tc.function:
                            if tc.function.name:
                                tool_calls_acc[idx]["name"] += tc.function.name
                            if tc.function.arguments:
                                tool_calls_acc[idx]["arguments"] += tc.function.arguments

            # ----------------------------------------------------------------
            # After stream: handle tool calls or end loop
            # ----------------------------------------------------------------
            if tool_calls_acc:
                # Add assistant message with tool calls to history
                assistant_msg = {"role": "assistant", "content": accumulated_text or None, "tool_calls": []}
                tool_results_msgs = []

                for idx in sorted(tool_calls_acc.keys()):
                    tc = tool_calls_acc[idx]
                    tool_id = tc["id"] or f"call_{idx}"
                    tool_name = tc["name"]

                    # Parse arguments
                    try:
                        tool_input = json.loads(tc["arguments"]) if tc["arguments"] else {}
                    except json.JSONDecodeError:
                        tool_input = {"raw": tc["arguments"]}

                    # Emit tool_use event
                    yield {
                        "type": "tool_use",
                        "tool_id": tool_id,
                        "tool_name": tool_name,
                        "tool_input": tool_input,
                    }

                    # Execute tool (synchronous — runs in event loop, acceptable for POC)
                    logger.info(f"[LM Studio] Executing tool: {tool_name}({list(tool_input.keys())})")
                    result_content = _dispatch_tool(tool_name, tool_input)
                    is_error = result_content.startswith('{"error":')

                    # Emit tool_result event
                    yield {
                        "type": "tool_result",
                        "tool_use_id": tool_id,
                        "content": result_content,
                        "is_error": is_error,
                    }

                    # Build OpenAI tool message
                    assistant_msg["tool_calls"].append({
                        "id": tool_id,
                        "type": "function",
                        "function": {"name": tool_name, "arguments": tc["arguments"]},
                    })
                    tool_results_msgs.append({
                        "role": "tool",
                        "tool_call_id": tool_id,
                        "content": result_content,
                    })

                messages.append(assistant_msg)
                messages.extend(tool_results_msgs)
                # Continue agentic loop

            else:
                # No tool calls — done
                if accumulated_text:
                    messages.append({"role": "assistant", "content": accumulated_text})
                break

        duration_ms = int(time.time() * 1000 - start_ms)
        yield {
            "type": "result",
            "session_id": None,
            "duration_ms": duration_ms,
            "is_error": False,
            "num_turns": num_turns,
        }

    except Exception as e:
        error_msg = f"LM Studio agent error: {e}"
        logger.error(error_msg)
        logger.error(traceback.format_exc())
        yield {"type": "error", "error": str(e)}

    finally:
        clear_databricks_auth()

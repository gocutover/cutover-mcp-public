from typing import Any

from cutover_mcp.app import mcp
from cutover_mcp.clients.api import api_path, client_mgr
from cutover_mcp.tools.annotations import READ_ONLY, writes


@mcp.tool(annotations=READ_ONLY)
async def get_workspace_by_id(workspace_id: str) -> dict[str, Any]:
    """
    Fetch details for a specific workspace by its ID.

    :param workspace_id: The unique identifier for the workspace.
    :return: A dictionary containing the workspace details.
    """
    client = await client_mgr.get_client()
    return await client.request("GET", api_path("core/workspaces/{}", workspace_id))


@mcp.tool(annotations=READ_ONLY)
async def query_workspaces(query: str) -> dict[str, Any]:
    """
    Search for workspaces by name or query string.

    :param query: The search string to filter workspaces by.
    :return: A dictionary containing a list of workspaces matching the query.
    """
    client = await client_mgr.get_client()
    params = {"query": query}
    return await client.request("GET", "core/workspaces", params=params)


@mcp.tool(annotations=READ_ONLY)
async def list_workspaces(limit: int = 50, offset: int = 0) -> dict:
    """
    List all workspaces.

    :param limit: The maximum number of workspaces to return.
    :param offset: The number of workspaces to skip from the beginning.
    :return: A dictionary containing a list of workspaces.
    """
    client = await client_mgr.get_client()
    params = {"page[limit]": limit, "page[offset]": offset}
    return await client.request("GET", "core/workspaces", params=params)


@mcp.tool(annotations=writes(destructive=False, idempotent=False))
async def create_workspace(name: str, key: str, description: str = "") -> dict:
    """
    Create a new account/workspace.

    :param name: The name of the new workspace/account.
    :param key: Required, shortened version of the workspace/account name.
    :param description: An optional description for the workspace/account.
    :return: A dictionary representing the newly created workspace/account.
    """
    client = await client_mgr.get_client()
    payload = {
        "data": {
            "type": "workspace",
            "attributes": {
                "name": name,
                "description": description,
                "key": key,
            },
        },
    }

    return await client.request("POST", "core/workspaces", json_data=payload)

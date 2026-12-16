from typing import Any, Literal

from cutover_mcp.app import mcp
from cutover_mcp.clients.api import api_path, client_mgr
from cutover_mcp.models import (
    Assignee,
    CustomFieldValueInput,
    Recipient,
    TaskLink,
    TaskResponse,
    inject_return_schema,
    serialize_custom_field_values,
)
from cutover_mcp.tools.annotations import writes


@mcp.tool(annotations=writes(destructive=False, idempotent=False))
@inject_return_schema
async def add_task_to_runbook(
    runbook_id: str,
    name: str,
    description: str = "",
    task_type_id: str | None = None,
    stream_id: str | None = None,
    predecessors: list[str] | None = None,
    duration: int | None = None,
    task_links: list[TaskLink] | None = None,
    message: str | None = None,
    recipients: list[Recipient] | None = None,
    assignees: list[Assignee] | None = None,
    custom_field_values: list[CustomFieldValueInput] | None = None,
    start_fixed: str | None = None,
    end_fixed: str | None = None,
    level: Literal["level_1", "level_2", "level_3"] | None = None,
    auto_start: bool | None = None,
    auto_finish: bool | None = None,
) -> TaskResponse:
    """
    Add a new task to an existing runbook.

    :param runbook_id: The ID of the runbook to add the task to.
    :param name: The name of the new task.
    :param description: An optional description for the task.
    :param task_type_id: Task type ID from ``list_task_types``, which also lists integration-backed
        types (Jenkins, ServiceNow, custom integrations, AI agent tasks, ...); never ask the user
        for the id.
    :param stream_id: The ID of the stream to assign the task to (can be a substream).
    :param predecessors: A list of task IDs that are predecessors to this task.
    :param duration: Planned duration in seconds.
    :param task_links: Links from this task to other resources. Use ``link_type="runbook"`` to link
        a task to a template runbook — the target must be a template and must have ≥1 task, and
        the task's ``task_type_id`` must be the tenant's ``linked`` task type (from
        ``list_task_types``, the entry with ``key == "linked"``) or the link is silently dropped.
        If the parent runbook isn't a template, the response's ``task_links[].id`` references a
        freshly-spawned copy of the template, not the template itself, and the task's name is
        overwritten with the target's name. Use ``link_type="snippet"`` to attach one or more
        snippets.
    :param message: For an Email/SMS/Call comms task type, the message body. For an agentic task
        type, the initial prompt: the instructions the AI agent receives when the task starts.
        Always set it for comms and agentic tasks; if the user did not supply one, draft it from
        the task name, description and the runbook context.
    :param recipients: List of recipients for a comms task (Email/SMS/Call).
    :param assignees: List of assignees to add to the task. Only users and teams that are already
        participants on the runbook can be assigned; non-participants are silently ignored by the API.
    :param custom_field_values: Custom field values to set. Identify each field by
        custom_field_id, using the id returned by list_custom_fields with scope="task":
        {"custom_field_id": "123", "value": ...}. A field's internal ``name`` can be used instead of
        the id, but its ``display_name`` cannot. For select_menu and radiobox fields, pass the option
        name; for checkboxes, pass a list of option names. Pass "" to clear a field. If the API
        reports 'Custom field "" was not found' for a valid id, the field is most likely not
        available for the task's type. Values in the response are listed by ``name``, with
        custom_field_id set to null.
    :param start_fixed: ISO 8601 timestamp fixing the task's start time.
    :param end_fixed: ISO 8601 timestamp fixing the task's end time.
    :param level: The task's level (default level_3).
    :param auto_start: Whether the task should start automatically once its predecessors complete.
    :param auto_finish: Whether the task should complete automatically once started.
    :return: A TaskResponse object representing the newly created task.

    JSON Schema of Return Object:
    ```json
    {return_schema}
    ```

    """
    client = await client_mgr.get_client()
    attributes = {"name": name, "description": description}
    if duration is not None:
        attributes["duration"] = duration
    if task_links is not None:
        attributes["task_links"] = [tl.model_dump() for tl in task_links]
    if message is not None:
        attributes["message"] = message
    if custom_field_values is not None:
        attributes["custom_field_values"] = serialize_custom_field_values(custom_field_values)
    if start_fixed is not None:
        attributes["start_fixed"] = start_fixed
    if end_fixed is not None:
        attributes["end_fixed"] = end_fixed
    if level is not None:
        attributes["level"] = level
    if auto_start is not None:
        attributes["auto_start"] = auto_start
    if auto_finish is not None:
        attributes["auto_finish"] = auto_finish

    payload: dict = {"data": {"type": "task", "attributes": attributes}}

    relationships = {}

    if task_type_id is not None:
        relationships["task_type"] = {"data": {"id": task_type_id, "type": "task_type"}}

    if stream_id is not None:
        relationships["stream"] = {"data": {"id": stream_id, "type": "stream"}}

    if predecessors is not None:
        predecessor_data = [{"id": pred_id, "type": "task"} for pred_id in predecessors]
        relationships["predecessors"] = {"data": predecessor_data}

    if recipients is not None:
        relationships["recipients"] = {"data": [r.model_dump() for r in recipients]}

    if assignees is not None:
        relationships["assignees"] = {"data": [a.model_dump() for a in assignees]}

    if relationships:
        payload["data"]["relationships"] = relationships

    response = await client.request("POST", api_path("core/runbooks/{}/tasks", runbook_id), json_data=payload)
    return TaskResponse(**response)


@mcp.tool(annotations=writes(destructive=False, idempotent=True))
@inject_return_schema
async def update_runbook_task(
    runbook_id: str,
    task_id: str,
    name: str | None = None,
    description: str | None = None,
    predecessors: list[str] | None = None,
    task_type_id: str | None = None,
    stream_id: str | None = None,
    duration: int | None = None,
    custom_field_values: list[CustomFieldValueInput] | None = None,
    assignees: list[Assignee] | None = None,
    delete_excluded_assignees: bool = False,
    task_links: list[TaskLink] | None = None,
    message: str | None = None,
    recipients: list[Recipient] | None = None,
    start_fixed: str | None = None,
    end_fixed: str | None = None,
    level: Literal["level_1", "level_2", "level_3"] | None = None,
    auto_start: bool | None = None,
    auto_finish: bool | None = None,
) -> TaskResponse:
    """
    Update an existing task in a runbook (including dependencies, description, stream, duration, etc.).

    :param runbook_id: The ID of the runbook containing the task.
    :param task_id: The ID of the task to update.
    :param name: The new name for the task.
    :param description: The new description for the task.
    :param predecessors: A list of task IDs that are predecessors to this task.
    :param task_type_id: Task type ID from ``list_task_types`` (integration-backed and agentic types
        included) to change what kind of task this is.
    :param stream_id: The ID of the stream to assign the task to (can be a substream).
    :param duration: Planned duration in seconds.
    :param custom_field_values: Custom field values to update. Identify each field by
        custom_field_id, using the id returned by list_custom_fields with scope="task":
        {"custom_field_id": "123", "value": ...}. A field's internal ``name`` can be used instead of
        the id, but its ``display_name`` cannot. For select_menu and radiobox fields, pass the option
        name; for checkboxes, pass a list of option names. Pass "" to clear a field. If the API
        reports 'Custom field "" was not found' for a valid id, the field is most likely not
        available for the task's type. Values in the response are listed by ``name``, with
        custom_field_id set to null.
    :param assignees: List of assignees to add to the task. Only users and teams that are already
        participants on the runbook can be assigned; non-participants are silently ignored by the API.
        By default these are added without removing existing assignees; set delete_excluded_assignees=True
        to replace the full list instead.
    :param delete_excluded_assignees: When False (default), adds the given assignees without removing existing
        ones. When True, replaces the full assignee list with only the assignees provided.
    :param task_links: Replaces the task's links to other resources. Use ``link_type="runbook"`` to link
        a task to a template runbook — the target must be a template runbook and must have ≥1 task. Use
        ``link_type="snippet"`` to attach one or more snippets. Pass an empty list to clear all links.
    :param message: For an Email/SMS/Call comms task, the message body. For an agentic task, the
        initial prompt the AI agent receives when the task starts: when the user asks to set,
        change or rewrite an agentic task's prompt or instructions, update this field.
    :param recipients: List of recipients for a comms task (Email/SMS/Call).
    :param start_fixed: ISO 8601 timestamp fixing the task's start time.
    :param end_fixed: ISO 8601 timestamp fixing the task's end time.
    :param level: The task's level (default level_3).
    :param auto_start: Whether the task should start automatically once its predecessors complete.
    :param auto_finish: Whether the task should complete automatically once started.
    :return: A TaskResponse object representing the updated task.

    JSON Schema of Return Object:
    ```json
    {return_schema}
    ```
    """
    client = await client_mgr.get_client()
    attributes: dict = {}
    if name is not None:
        attributes["name"] = name
    if description is not None:
        attributes["description"] = description
    if duration is not None:
        attributes["duration"] = duration
    if custom_field_values is not None:
        attributes["custom_field_values"] = serialize_custom_field_values(custom_field_values)
    if task_links is not None:
        attributes["task_links"] = [tl.model_dump() for tl in task_links]
    if message is not None:
        attributes["message"] = message
    if start_fixed is not None:
        attributes["start_fixed"] = start_fixed
    if end_fixed is not None:
        attributes["end_fixed"] = end_fixed
    if level is not None:
        attributes["level"] = level
    if auto_start is not None:
        attributes["auto_start"] = auto_start
    if auto_finish is not None:
        attributes["auto_finish"] = auto_finish

    payload: dict = {"data": {"type": "task", "id": task_id, "attributes": attributes}}

    relationships = {}

    if predecessors is not None:
        predecessor_data = [{"id": pred_id, "type": "task"} for pred_id in predecessors]
        relationships["predecessors"] = {"data": predecessor_data}

    if task_type_id is not None:
        relationships["task_type"] = {"data": {"id": task_type_id, "type": "task_type"}}

    if stream_id is not None:
        relationships["stream"] = {"data": {"id": stream_id, "type": "stream"}}

    if recipients is not None:
        relationships["recipients"] = {"data": [r.model_dump() for r in recipients]}

    if assignees is not None:
        relationships["assignees"] = {"data": [a.model_dump() for a in assignees]}
        payload["meta"] = {"delete_excluded_assignees": delete_excluded_assignees}

    if relationships:
        payload["data"]["relationships"] = relationships

    response = await client.request(
        "PATCH", api_path("core/runbooks/{}/tasks/{}", runbook_id, task_id), json_data=payload
    )
    return TaskResponse(**response)


@mcp.tool(annotations=writes(destructive=True, idempotent=False, open_world=True))
async def start_task(runbook_id: str, task_id: str) -> TaskResponse:
    """
    Start a specific task in a runbook.

    :param runbook_id: The ID of the runbook containing the task.
    :param task_id: The ID of the task to start.
    :return: A TaskResponse object representing the started task.
    """
    client = await client_mgr.get_client()
    response = await client.request("PATCH", api_path("core/runbooks/{}/tasks/{}/start", runbook_id, task_id))
    return TaskResponse(**response)


@mcp.tool(annotations=writes(destructive=True, idempotent=False, open_world=True))
async def complete_task(runbook_id: str, task_id: str) -> TaskResponse:
    """
    Complete a specific task in a runbook.

    :param runbook_id: The ID of the runbook containing the task.
    :param task_id: The ID of the task to complete.
    :return: A TaskResponse object representing the completed task.
    """
    client = await client_mgr.get_client()
    response = await client.request("PATCH", api_path("core/runbooks/{}/tasks/{}/finish", runbook_id, task_id))
    return TaskResponse(**response)


@mcp.tool(annotations=writes(destructive=True, idempotent=False, open_world=True))
async def skip_task(runbook_id: str, task_id: str, comment: str) -> dict[str, Any]:
    """
    Skip a specific task in a runbook.

    :param runbook_id: The ID of the runbook containing the task.
    :param task_id: The ID of the task to skip.
    :param comment: The reason for skipping the task. Required by the API and added as a
        comment on the runbook.
    :return: An acknowledgement dictionary. Unlike start/complete, the skip endpoint does
        not return the task object.
    """
    client = await client_mgr.get_client()
    payload = {"meta": {"comment": comment}}
    return await client.request(
        "PATCH", api_path("core/runbooks/{}/tasks/{}/skip", runbook_id, task_id), json_data=payload
    )


@mcp.tool(annotations=writes(destructive=True, idempotent=True))
async def delete_task(runbook_id: str, task_id: str) -> dict[str, Any]:
    """
    Delete a single task from a runbook.

    :param runbook_id: The ID of the runbook containing the task.
    :param task_id: The ID of the task to delete.
    :return: An empty dictionary on successful deletion.
    """
    client = await client_mgr.get_client()
    return await client.request("DELETE", api_path("core/runbooks/{}/tasks/{}", runbook_id, task_id))

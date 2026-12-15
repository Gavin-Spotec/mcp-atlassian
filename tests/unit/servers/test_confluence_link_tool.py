"""MCP-facing contract for the Confluence linking tool."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastmcp import Client, FastMCP

from mcp_atlassian.exceptions import ScopeViolationError
from mcp_atlassian.servers.context import MainAppContext
from mcp_atlassian.servers.jira import jira_mcp


@pytest.fixture
def clients():
    jira = Mock()
    jira.config.is_cloud = True
    jira.config.projects_filter = None
    jira.ensure_confluence_link.return_value = {"verified": True, "action": "created"}
    confluence = Mock()
    confluence.config.is_cloud = True
    confluence.config.spaces_filter = None
    confluence.config.url = "https://test.atlassian.net/wiki"
    confluence.get_page_content.return_value = SimpleNamespace(
        id="123", title="Real page title", type="page", status="current"
    )
    return jira, confluence


@asynccontextmanager
async def connection(clients, read_only=False):
    @asynccontextmanager
    async def lifespan(server):
        yield {
            "app_lifespan_context": MainAppContext(
                full_jira_config=clients[0].config,
                full_confluence_config=clients[1].config,
                read_only=read_only,
            )
        }

    server = FastMCP("test", lifespan=lifespan)
    server.mount(jira_mcp, namespace="jira")
    with (
        patch(
            "mcp_atlassian.servers.jira.get_jira_fetcher",
            AsyncMock(return_value=clients[0]),
        ) as get_jira,
        patch(
            "mcp_atlassian.servers.jira.get_confluence_fetcher",
            AsyncMock(return_value=clients[1]),
        ) as get_confluence,
    ):
        async with Client(server) as client:
            yield client, get_jira, get_confluence


ARGS = {
    "issue_key": "TEST-1",
    "confluence_page_url": "https://test.atlassian.net/wiki/spaces/T/pages/123/Page",
}


@pytest.mark.anyio
async def test_public_tool_uses_current_request_clients_and_real_title(clients):
    async with connection(clients) as (client, get_jira, get_confluence):
        tools = {tool.name: tool for tool in await client.list_tools()}
        tool = tools["jira_ensure_confluence_link"]
        assert tool.annotations.idempotentHint is True
        result = await client.call_tool("jira_ensure_confluence_link", ARGS)
        assert json.loads(result.content[0].text)["verified"] is True
        get_jira.assert_awaited_once()
        get_confluence.assert_awaited_once()
    clients[0].ensure_confluence_link.assert_called_once_with(
        "TEST-1", "https://test.atlassian.net/wiki", "123", "Real page title"
    )


@pytest.mark.anyio
async def test_read_only_blocks_before_resolving_clients(clients):
    async with connection(clients, read_only=True) as (
        client,
        get_jira,
        get_confluence,
    ):
        result = await client.call_tool(
            "jira_ensure_confluence_link", ARGS, raise_on_error=False
        )
        assert result.is_error
        get_jira.assert_not_awaited()
        get_confluence.assert_not_awaited()
    clients[0].ensure_confluence_link.assert_not_called()


@pytest.mark.anyio
async def test_link_checks_both_allowlists(clients: tuple[Mock, Mock]) -> None:
    jira, confluence = clients
    jira.config.projects_filter = "TEST"
    confluence.config.spaces_filter = "T"
    async with connection(clients) as (client, _, get_confluence):
        await client.call_tool("jira_ensure_confluence_link", ARGS)
        get_confluence.assert_awaited_once()
    jira.ensure_issue_allowed.assert_called_once_with("TEST-1")
    confluence.ensure_content_allowed.assert_called_once_with("123")
    jira.ensure_confluence_link.assert_called_once()


@pytest.mark.anyio
async def test_forbidden_space_blocks_page_read_and_link(
    clients: tuple[Mock, Mock],
) -> None:
    jira, confluence = clients
    confluence.config.spaces_filter = "OTHER"
    confluence.ensure_content_allowed.side_effect = ScopeViolationError("Denied")
    async with connection(clients) as (client, _, __):
        result = await client.call_tool(
            "jira_ensure_confluence_link", ARGS, raise_on_error=False
        )
        assert result.is_error
    confluence.ensure_content_allowed.assert_called_once_with("123")
    confluence.get_page_content.assert_not_called()
    jira.ensure_confluence_link.assert_not_called()


@pytest.mark.anyio
async def test_foreign_url_never_reads_page_or_writes_link(clients):
    async with connection(clients) as (client, _, __):
        result = await client.call_tool(
            "jira_ensure_confluence_link",
            dict(ARGS, confluence_page_url="https://evil.test/wiki/spaces/T/pages/123"),
            raise_on_error=False,
        )
        assert result.is_error
    clients[1].get_page_content.assert_not_called()
    clients[0].ensure_confluence_link.assert_not_called()


@pytest.mark.parametrize(
    "field,value", [("status", "draft"), ("type", "blogpost"), ("id", "456")]
)
@pytest.mark.anyio
async def test_unpublished_or_wrong_page_is_rejected(clients, field, value):
    setattr(clients[1].get_page_content.return_value, field, value)
    async with connection(clients) as (client, _, __):
        result = await client.call_tool(
            "jira_ensure_confluence_link", ARGS, raise_on_error=False
        )
        assert result.is_error
    clients[0].ensure_confluence_link.assert_not_called()

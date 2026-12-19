import asyncio
import hmac
from contextlib import asynccontextmanager
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from starlette.responses import Response

from .board import TERMINAL
from .delivery import policy
from .design import design_reason

PM_INSTRUCTIONS = ("Derive criteria from the user's goal. Submit once per goal using a stable request_key. "
                   "Wait once or twice. If still running, return the ticket ID; report progress on request. "
                   "Report the branch, reviewed SHA, evidence, PR URL and merge SHA if available. "
                   "Only merged confirms a merge. For blocked or stalled report the reason.")

def application(board, projects, token, gate=None):
    designers = sorted(name for name, cfg in projects.items() if cfg.get("designer"))
    instructions = PM_INSTRUCTIONS
    if designers:
        instructions += (f" Projects with a UI designer: {', '.join(designers)}. "
                         "For these projects infer whether the task needs user-visible design changes. "
                         "Use design='required' for implicit UI work and 'skip' for backend-only work. "
                         "Otherwise leave design='auto'. Include existing UI constraints in the brief.")
    api = FastMCP("Development Factory", stateless_http=True, json_response=True, instructions=instructions)

    if gate is not None:
        @api.tool()
        def factory_capacity() -> dict[str, Any]:
            """Check host resource thresholds and reasons why queued work must wait."""
            return gate()

    @api.tool()
    def factory_projects() -> list[str]:
        """List project aliases available on this runner."""
        return sorted(projects)

    @api.tool()
    def factory_submit(goal: str, criteria: list[str], request_key: str, project: str = "",
                       priority: int = 0, planning: bool = False,
                       design: Literal["auto", "required", "skip"] = "auto") -> dict[str, Any]:
        """Queue a goal with observable criteria. Omit project for a single project.

        auto detects UI work from the goal and criteria on designer-enabled projects.
        For those projects use required for implicit user-facing layout or interaction
        changes and skip for tasks explicitly leaving the UI unchanged.
        """
        if not project and len(projects) == 1:
            project = next(iter(projects))
        if project not in projects:
            raise ValueError("Select an alias from factory_projects")
        delivery, target = policy(projects[project])
        return board.submit(project, goal, criteria, request_key, priority, planning,
                            delivery=delivery, target=target,
                            design_reason=design_reason(projects[project], goal, criteria, design))

    @api.tool()
    def factory_status(ticket: str) -> dict[str, Any]:
        """Read the original brief, revision, review evidence and event history."""
        return board.status(ticket)

    @api.tool()
    async def factory_wait(ticket: str, seconds: int = 15) -> dict[str, Any]:
        """Wait up to 20 seconds. Return the ticket ID to the owner if two waits are insufficient."""
        if not 0 <= seconds <= 20:
            raise ValueError("seconds must be between 0 and 20")
        for remaining in range(seconds, -1, -1):
            status = board.status(ticket)
            terminal = status["state"] in TERMINAL
            if terminal or remaining == 0:
                return {"terminal": terminal, "ticket": status}
            await asyncio.sleep(1)

    @api.tool()
    def factory_withdraw(ticket: str) -> dict[str, Any]:
        """Withdraw a queued, blocked or stalled ticket."""
        return board.withdraw(ticket)

    @api.tool()
    def factory_retry(ticket: str, attempt: int, note: str = "") -> dict[str, Any]:
        """After inspecting a stopped attempt, queue a fresh attempt. Use attempt from factory_status."""
        return board.retry(ticket, attempt, note)

    @api.tool()
    def factory_digest() -> list[dict]:
        """List the most recent 50 tickets across clients."""
        return board.digest()

    app = api.streamable_http_app()
    expected = ("Bearer " + token).encode("ascii")

    async def authenticated(scope, receive, send):
        if scope["type"] == "http":
            header = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(header, expected):
                response = Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
                return await response(scope, receive, send)
        await app(scope, receive, send)

    return authenticated


@asynccontextmanager
async def connect(url, token):
    target = urlsplit(url)
    if target.scheme != "https" and not (target.scheme == "http" and
                                         target.hostname in {"127.0.0.1", "localhost", "::1"}):
        raise ValueError("Use HTTPS for a remote factory")
    async with httpx.AsyncClient(headers={"Authorization": "Bearer " + token},
                                 follow_redirects=False, timeout=30) as client:
        async with streamable_http_client(url, http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session


async def bridge(url, token):
    async with connect(url, token) as upstream:
        server = Server("Development Factory", instructions=PM_INSTRUCTIONS)

        @server.list_tools()
        async def list_tools():
            return (await upstream.list_tools()).tools

        @server.call_tool()
        async def call_tool(name, arguments):
            return await upstream.call_tool(name, arguments)

        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())

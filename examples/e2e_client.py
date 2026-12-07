"""A minimal A2A client for the e2e journey.

Uses the official a2a-sdk client against a running sidecar:

    python examples/e2e_client.py http://127.0.0.1:8080/a2a/a2a-demo "hello"

It resolves the agent card, sends one blocking message and one streaming
message over both protocol bindings (JSONRPC and HTTP+JSON) and prints what
the agent answered.
"""

import asyncio
import sys

import httpx
from a2a.client import A2ACardResolver, Client, ClientCallContext, ClientConfig, ClientFactory
from a2a.helpers import new_text_message
from a2a.types import Role, SendMessageRequest, TaskState

#: The sidecar speaks A2A v1.0 - the header is required on v1 calls.
CALL_CONTEXT = ClientCallContext(service_parameters={"A2A-Version": "1.0"})

#: The protocol bindings the example exercises; an empty list implies JSON-RPC only.
BINDINGS = ("JSONRPC", "HTTP+JSON")


def _request(text: str) -> SendMessageRequest:
    """A user message the sidecar accepts."""
    return SendMessageRequest(message=new_text_message(text, role=Role.ROLE_USER))


async def _agent_client(url: str, *, streaming: bool, binding: str) -> Client:
    """A client for the agent at ``url``.

    The card of a container advertises its internal url - the client talks to
    the published one the caller gave.
    """
    async with httpx.AsyncClient() as http_client:
        card = await A2ACardResolver(http_client, url).get_agent_card()
    for interface in card.supported_interfaces:
        interface.url = f"{url.rstrip('/')}/"
    return ClientFactory(ClientConfig(streaming=streaming, supported_protocol_bindings=[binding])).create(card)


async def blocking_send(url: str, text: str, binding: str) -> None:
    """Send one message and wait for the completed task."""
    client = await _agent_client(url, streaming=False, binding=binding)
    async with client:
        async for response in client.send_message(_request(text), context=CALL_CONTEXT):
            task = response.task
            print(f"task {task.id}: {TaskState.Name(task.status.state)}")
            artifacts = list(task.artifacts)
            if artifacts:
                for part in artifacts[-1].parts:
                    if part.HasField("text"):
                        print(f"reply: {part.text}")


async def streaming_send(url: str, text: str, binding: str) -> None:
    """Send one message and follow the status updates of the stream."""
    client = await _agent_client(url, streaming=True, binding=binding)
    async with client:
        async for response in client.send_message(_request(text), context=CALL_CONTEXT):
            if response.HasField("status_update"):
                print(f"status: {TaskState.Name(response.status_update.status.state)}")
            elif response.HasField("artifact_update"):
                for part in response.artifact_update.artifact.parts:
                    if part.HasField("text"):
                        print(f"artifact: {part.text}")


async def main() -> int:
    """Resolve the card, then send one blocking and one streaming message per binding."""
    if len(sys.argv) < 3:
        print(f"usage: {sys.argv[0]} <agent-url> <text>", file=sys.stderr)
        return 2
    url, text = sys.argv[1], sys.argv[2]
    for binding in BINDINGS:
        print(f"== {binding} ==")
        print("== blocking ==")
        await blocking_send(url, text, binding)
        print("== streaming ==")
        await streaming_send(url, text, binding)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

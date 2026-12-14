import asyncio
import copy
import os
from unittest.mock import patch

import discord
import pytest

from bridge_capabilities import Capabilities, ToolListRequest, example
from bridge_http import CapabilityError
from test_bridge import Author, Bridge, Channel, Client, Message
from test_capabilities import A, C, OWNER, config_for

OTHER = 202


def lookup_tool(config):
    return copy.deepcopy(config["capabilities"]["tools"]["lookup"])


def listing_config():
    config = config_for()
    tools = config["capabilities"]["tools"]
    fetch = lookup_tool(config)
    fetch["input_schema"] = {
        "type": "object",
        "properties": {
            "url": {"type": "string"},
            "limit": {"type": "integer"},
            "raw": {"type": "boolean"},
        },
        "required": ["url"],
        "additionalProperties": False,
    }
    tools["fetch"] = fetch
    claude_only = lookup_tool(config)
    claude_only["bot_ids"] = [A]
    tools["claude_only"] = claude_only
    others_only = lookup_tool(config)
    others_only["user_ids"] = [OTHER]
    tools["others_only"] = others_only
    return config


def owner_with_dm(recipient_id=OWNER):
    author = Author()
    resolved = Channel(401)
    resolved.type = discord.ChannelType.private
    resolved.recipient = Author(recipient_id)

    async def create_dm():
        return resolved

    author.dm = resolved
    author.create_dm = create_dm
    return author


@pytest.mark.parametrize(
    "schema,expected",
    [
        (
            {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
            '`/mcp tool {"query": "<string>"}`',
        ),
        (
            {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "x": {"type": "number"},
                    "flag": {"type": "boolean"},
                    "items": {"type": "array"},
                    "data": {"type": "object"},
                    "none": {"type": "null"},
                    "any": {},
                },
                "required": ["n", "x", "flag", "items", "data", "none", "any"],
            },
            '`/mcp tool {"n": <integer>, "x": <number>, "flag": <true|false>, '
            '"items": [...], "data": {...}, "none": null, "any": <value>}`',
        ),
        (
            {"type": "object", "properties": {"q": {"type": "string"}, "page": {}}},
            "`/mcp tool {}` optional: `q`, `page`",
        ),
        ({"type": "object"}, "`/mcp tool {}`"),
    ],
)
def test_examples_show_argument_names_and_types_only(schema, expected):
    assert example("tool", schema) == expected


@pytest.mark.parametrize("alias", ["list", "List", "LIST", "web", "Web"])
def test_config_rejects_reserved_aliases(alias):
    config = config_for()
    tools = config["capabilities"]["tools"]
    tools[alias] = tools.pop("lookup")
    config["capabilities"].pop("search")
    with pytest.raises(ValueError, match="^Invalid capabilities configuration$"):
        Capabilities(config, print)


@pytest.mark.parametrize("command", ["/mcp list", "/mcp LIST", "/MCP List", "/mcp  list "])
def test_owner_list_command_is_parsed_without_arguments(command):
    logs = []
    caps = Capabilities(listing_config(), logs.append)
    request = caps.authorize(command, Message(1, command, Channel()), C)
    assert request == ToolListRequest(OWNER, C)
    assert logs == ["Capability mcp list authorization=allowed outcome=admitted"]


def test_list_with_extra_words_is_an_unknown_tool():
    caps = Capabilities(listing_config(), print)
    with pytest.raises(CapabilityError, match="^Unknown MCP tool$"):
        caps.authorize("/mcp list everything", Message(1, "", Channel()), C)


def test_only_the_owner_can_list():
    logs = []
    caps = Capabilities(listing_config(), logs.append)
    message = Message(1, "/mcp list", Channel(), Author(OTHER))
    with pytest.raises(CapabilityError, match="^Only the owner can list MCP tools$"):
        caps.authorize("/mcp list", message, C)
    assert logs == ["Capability command authorization=denied outcome=not_dispatched"]


def test_bot_authors_and_disabled_capabilities_cannot_list():
    caps = Capabilities(listing_config(), print)
    bot_message = Message(1, "/mcp list", Channel(), Author(A, True))
    assert caps.authorize("/mcp list", bot_message, C) is None
    config = listing_config()
    config["capabilities"]["enabled"] = False
    disabled = Capabilities(config, print)
    with pytest.raises(CapabilityError, match="^Capability access denied$"):
        disabled.authorize("/mcp list", Message(2, "/mcp list", Channel()), C)


def test_listing_is_filtered_by_user_and_bot():
    caps = Capabilities(listing_config(), print)
    assert caps.tool_list(ToolListRequest(OWNER, C)) == (
        "MCP tools you can use on this bot:\n"
        '`/mcp fetch {"url": "<string>"}` optional: `limit`, `raw`\n'
        '`/mcp lookup {"query": "<string>"}`'
    )
    claude = caps.tool_list(ToolListRequest(OWNER, A))
    assert "`/mcp claude_only" in claude and "others_only" not in claude
    assert caps.tool_list(ToolListRequest(OTHER, C)) == (
        'MCP tools you can use on this bot:\n`/mcp others_only {"query": "<string>"}`'
    )
    assert caps.tool_list(ToolListRequest(999, C)) == (
        "No MCP tools are available to you on this bot."
    )


def test_listing_never_contacts_servers_or_reveals_internals():
    logs = []
    caps = Capabilities(listing_config(), logs.append)

    async def contact(*args, **kwargs):
        raise AssertionError("server contacted")

    async def scenario():
        with (
            patch.object(caps, "refresh_credentials", contact),
            patch.object(caps.connections, "call", contact),
        ):
            return await caps.execute(ToolListRequest(OWNER, C), None)

    text = asyncio.run(scenario())
    assert text.startswith("MCP tools you can use on this bot:")
    for internal in ("read_example", "fixture", "https://", "scope", "public"):
        assert internal not in text
    assert logs == ["Capability mcp list authorization=allowed outcome=completed"]


def test_listing_redacts_configured_credentials():
    config = listing_config()
    config["capabilities"]["connections"]["servers"]["fixture"]["authentication"] = {
        "type": "bearer",
        "credential": {"source": "environment", "name": "BOTBRIDGE_MCP_LIST_FIXTURE"},
    }
    with patch.dict(os.environ, {"BOTBRIDGE_MCP_LIST_FIXTURE": "lookup"}):
        caps = Capabilities(config, print)
        text = asyncio.run(caps.execute(ToolListRequest(OWNER, C), None))
    assert "/mcp lookup" not in text and "/mcp [REDACTED CREDENTIAL]" in text


def run_bridge(tmp_path, message, provider_calls, logs):
    async def provider(*args, **kwargs):
        provider_calls.append(args)
        return "unexpected provider"

    async def scenario():
        bridge = Bridge(
            Client(C), C, provider, logs.append, tmp_path, tmp_path, config=listing_config()
        )
        await bridge.handle(message)
        assert not bridge.lock.locked() and bridge.pending == 0

    asyncio.run(scenario())


def test_owner_list_is_delivered_privately_without_a_provider(tmp_path):
    author, public, calls, logs = owner_with_dm(), Channel(), [], []
    run_bridge(tmp_path, Message(1, "<@101> /mcp list", public, author), calls, logs)
    private = [sent.content for sent, _ in author.dm.sent]
    shown = [sent.content for sent, _ in public.sent]
    assert private[0] == "Bridge: accepted private MCP tool list request 1."
    assert private[1].startswith("MCP tools you can use on this bot:\n`/mcp fetch")
    assert "MCP tools you can use" not in "\n".join(shown)
    assert shown[-1] == "Bridge: MCP tool list result delivered privately to the owner."
    assert not calls
    assert "Request 1 completed" in logs[-1] and "private=True" in logs[-1]


def test_non_owner_list_is_refused_in_the_channel(tmp_path):
    public, calls, logs = Channel(), [], []
    run_bridge(tmp_path, Message(1, "<@101> /mcp list", public, Author(OTHER)), calls, logs)
    assert [sent.content for sent, _ in public.sent] == [
        "Bridge: capability request denied; check configuration and command arguments."
    ]
    assert not calls


def test_list_is_withheld_when_the_private_destination_is_wrong(tmp_path):
    author, public, calls, logs = owner_with_dm(OTHER), Channel(), [], []
    run_bridge(tmp_path, Message(1, "<@101> /mcp list", public, author), calls, logs)
    everything = "\n".join(sent.content for sent, _ in [*author.dm.sent, *public.sent])
    assert "MCP tools you can use" not in everything
    assert public.sent[-1][0].content == (
        "Bridge: request failed; details are recorded locally. Please try again."
    )
    assert "Request 1 failed: CapabilityError (denied)" in logs
    assert not calls

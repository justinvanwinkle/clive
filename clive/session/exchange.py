from functools import partial

from clive.providers.stream import check_cancelled
from clive.providers.stream import consume_stream
from clive.session.history import message_item
from clive.session.journal import freeze


def consume_response(response, observer, cancel):
    return consume_stream(
        response,
        accept=observer.accept,
        check=partial(check_cancelled, cancel),
        scope=observer,
    )


class PreparedExchange:
    def __init__(
        self,
        client,
        items,
        *,
        tools=None,
        instructions=None,
        ephemeral_tail=0,
        response_format=None,
    ):
        self._client = client
        self._items = freeze(list(items))
        self._tools = freeze(tools)
        self._instructions = instructions
        self._ephemeral_tail = ephemeral_tail
        self._response_format = freeze(response_format)

    @property
    def items(self):
        return self._items

    @property
    def tools(self):
        return self._tools

    def stream(self, cancel):
        options = {}
        if self._tools is not None:
            options["tools"] = self._tools
        if self._instructions is not None:
            options["instructions"] = self._instructions
        if self._response_format is not None:
            options["response_format"] = self._response_format
        if self._ephemeral_tail and self._client.supports_ephemeral_tail:
            options["ephemeral_tail"] = self._ephemeral_tail
        return self._client.stream_response(
            self._items, cancel=cancel, **options
        )

    def cache_probe(self, cancel):
        return self._client.stream_response(
            self._items,
            tools=self._tools,
            cancel=cancel,
            max_tokens=1,
            cache_ttl="1h",
            instructions=self._instructions,
            ephemeral_tail=self._ephemeral_tail,
        )


def prepare_exchange(
    client,
    catalog,
    subagent,
    background,
    ai_name,
    input_items,
    *,
    instructions=None,
    response_format=None,
    ephemeral_tail=0,
):
    items = list(input_items)
    tools = list(catalog.responses_tools()) or None
    if tools is not None and background is not None:
        reminder = background.reminder(ai_name)
        if reminder is not None:
            items.append(message_item("developer", reminder))
            ephemeral_tail += 1
    exchange = PreparedExchange(
        client,
        items,
        tools=tools,
        instructions=instructions,
        ephemeral_tail=ephemeral_tail,
        response_format=response_format,
    )
    if tools is not None and subagent is not None:
        subagent.capture(client, exchange.items)
    return exchange

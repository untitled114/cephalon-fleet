"""Discord's side of a service's posts, for tests (no discord.py)."""

from collections.abc import Sequence

from amir.publishing.cards import Card
from amir.publishing.gate import ChannelKey, MessageMissing, SendResult


class FakeChannel:
    """Discord's side: what was sent (`messages`), what each message shows now (`shown`) and what
    was edited. It finds a message by the identity it shows, as the real sender does. Each call
    raises its error while one is set, as an injected fault; `lands` is how many failing sends
    reach the channel all the same. It is the one channel the service may use."""

    def __init__(self, key: ChannelKey = ChannelKey.NEWS) -> None:
        self.key = key
        self.messages: list[tuple[int, list[Card]]] = []
        self.shown: dict[int, list[Card]] = {}
        self.edits: list[tuple[int, Card]] = []
        self.edited: list[tuple[int, list[Card]]] = []
        self.attempts = self.edit_attempts = self.lookups = 0
        self.error: Exception | None = None
        self.edit_error: Exception | None = None
        self.lookup_error: Exception | None = None
        self.lands = 0

    def all_raise(self, error: Exception | None) -> None:
        """Discord is down altogether (None: up again)."""
        self.error = self.edit_error = self.lookup_error = error

    async def send(
        self,
        channel: ChannelKey,
        *,
        cards: Sequence[Card] = (),
        text: str | None = None,
        role_ping_id: int | None = None,
    ) -> SendResult:
        self.attempts += 1
        assert channel is self.key
        assert text is None and role_ping_id is None
        if self.error is not None and self.lands == 0:
            raise self.error
        message_id = 1000 + len(self.messages)
        self.messages.append((message_id, list(cards)))
        self.shown[message_id] = list(cards)
        if self.error is not None:
            self.lands -= 1
            raise self.error
        return SendResult("sent", message_id)

    async def edit(
        self, channel: ChannelKey, message_id: int, *, cards: Sequence[Card]
    ) -> SendResult:
        self.edit_attempts += 1
        assert channel is self.key
        if self.edit_error is not None:
            raise self.edit_error
        if message_id not in self.shown:
            raise MessageMissing("404 Unknown Message")
        self.shown[message_id] = list(cards)
        self.edits.append((message_id, cards[0]))  # the post's own card
        self.edited.append((message_id, list(cards)))  # every card of the message
        return SendResult("sent", message_id)

    async def find_recent(
        self, channel: ChannelKey, identities: set[tuple[str, str, str]], limit: int = 50
    ) -> int | None:
        self.lookups += 1
        assert channel is self.key
        if self.lookup_error is not None:
            raise self.lookup_error
        for message_id, _ in reversed(self.messages[-limit:]):
            if any(card.identity() in identities for card in self.shown.get(message_id, [])):
                return message_id
        return None

    def titles(self) -> list[str]:
        """The titles of what was sent, as it was sent."""
        return [card.title for _, cards in self.messages for card in cards]

    def titles_now(self) -> list[str]:
        """The titles the channel shows."""
        return [card.title for cards in self.shown.values() for card in cards]

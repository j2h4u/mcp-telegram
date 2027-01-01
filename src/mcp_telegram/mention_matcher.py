"""Which search profiles one message matches: a pure calculation."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from enum import StrEnum

# Raise it when the same vocabulary can give another result: the whole history is then checked again.
_MATCHER_VERSION = 3


class MentionKind(StrEnum):
    EXACT = "exact"  # means the profile beyond doubt
    POSSIBLE = "possible"  # an ambiguous term


@dataclass(frozen=True, slots=True)
class MentionSignal:
    """One named way in which a message can mention a profile."""

    name: str
    account: bool = False  # also match the connected account's id, "@username" and "t.me/username"
    exact: tuple[str, ...] = ()
    ambiguous: tuple[str, ...] = ()  # counts only near strong evidence of the same profile
    forwards: tuple[int, ...] = ()  # a message forwarded from one of these peers is an exact finding


@dataclass(frozen=True, slots=True)
class MentionProfile:
    """One subject to search for."""

    id: str
    title: str | None = None
    signals: tuple[MentionSignal, ...] = ()
    exclude: tuple[int, ...] = ()  # dialogs and senders whose messages are no finding of this profile

    @property
    def account(self) -> bool:
        return any(signal.account for signal in self.signals)


@dataclass(frozen=True, slots=True)
class Mention:
    profile_id: str
    signal: str
    kind: MentionKind
    term: str


@dataclass(frozen=True, slots=True)
class MentionVocabulary:
    profiles: tuple[MentionProfile, ...]
    account_id: int
    username: str | None

    @property
    def fingerprint(self) -> str:
        """Titles are left out: they change no finding."""
        terms = sorted(
            (
                p.id,
                sorted(p.exclude),
                sorted((s.name, s.account, s.exact, s.ambiguous, sorted(s.forwards)) for s in p.signals),
            )
            for p in self.profiles
        )
        return hashlib.sha256(
            json.dumps([_MATCHER_VERSION, self.account_id, self.username, terms]).encode()
        ).hexdigest()


def fold_term(text: str) -> str:
    """The form in which terms and texts are compared."""
    return unicodedata.normalize("NFKC", text).casefold()


class _CompiledProfile:
    """The terms of all signals in one pattern, so that one place in a text belongs to one signal:
    the leftmost match, then the longest. No word character may surround a match."""

    def __init__(self, profile: MentionProfile, account_id: int, username: str | None) -> None:
        self._id = profile.id
        self._exclude = frozenset(profile.exclude)
        self._account: tuple[str, Mention] | None = None
        self._terms: dict[str, Mention] = {}
        self._forwards = {
            source: Mention(profile.id, signal.name, MentionKind.EXACT, str(source))
            for signal in profile.signals
            for source in signal.forwards
        }
        for signal in profile.signals:
            self._add(signal.name, MentionKind.EXACT, signal.exact)
            self._add(signal.name, MentionKind.POSSIBLE, signal.ambiguous)
        # Last, so that the account's own forms win over an equal listed term.
        for signal in profile.signals:
            if signal.account:
                found = Mention(profile.id, signal.name, MentionKind.EXACT, str(account_id))
                self._account = (str(account_id), found)
                forms = (f"@{username}", f"t.me/{username}") if username else ()
                self._add(signal.name, MentionKind.EXACT, forms)
        alternatives = "|".join(map(re.escape, sorted(self._terms, key=len, reverse=True)))
        self._pattern = re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)") if alternatives else None

    def _add(self, signal: str, kind: MentionKind, terms: Iterable[str]) -> None:
        for term in terms:
            self._terms[fold_term(term)] = Mention(self._id, signal, kind, term)

    def _places(
        self, texts: Iterable[str], account_ids: Iterable[str], forwarded_from: int | None
    ) -> Iterator[Mention]:
        if self._pattern is not None:
            for text in texts:
                for match in self._pattern.finditer(text):
                    yield self._terms[match.group()]
        if self._account is not None:
            account_id, found = self._account
            yield from (found for value in account_ids if value == account_id)
        if forwarded_from in self._forwards:
            yield self._forwards[forwarded_from]

    def match(
        self,
        texts: Iterable[str],
        account_ids: Iterable[str],
        peers: tuple[int | None, ...],
        forwarded_from: int | None,
    ) -> Iterable[Mention]:
        """At most one finding per signal; possible ones only when no signal has an exact one."""
        if not self._exclude.isdisjoint(peers):
            return ()
        found: dict[str, Mention] = {}
        for place in self._places(texts, account_ids, forwarded_from):
            if place.signal not in found or (
                place.kind is MentionKind.EXACT and found[place.signal].kind is MentionKind.POSSIBLE
            ):
                found[place.signal] = place
        exact = [mention for mention in found.values() if mention.kind is MentionKind.EXACT]
        return exact or found.values()


class MentionMatcher:
    def __init__(self, vocabulary: MentionVocabulary) -> None:
        self._profiles = [
            _CompiledProfile(profile, vocabulary.account_id, vocabulary.username) for profile in vocabulary.profiles
        ]

    def match(
        self,
        text: str | None,
        entities: tuple[tuple[str, str | None], ...],
        peers: tuple[int | None, ...] = (),
        forwarded_from: int | None = None,
    ) -> tuple[Mention, ...]:
        """``entities`` are the (type, value) pairs the text does not show; ``peers`` are the dialog and sender."""
        texts = [fold_term(text or "")]
        texts += [fold_term(value or "") for kind, value in entities if kind == "text_url"]
        account_ids = [value or "" for kind, value in entities if kind == "mention_name"]
        return tuple(
            found for profile in self._profiles for found in profile.match(texts, account_ids, peers, forwarded_from)
        )

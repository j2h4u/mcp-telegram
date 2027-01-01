"""Which search profiles one message matches: a pure calculation."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

# Raise it when the same vocabulary can give another result: the whole history is then checked again.
_MATCHER_VERSION = 1


class MentionKind(StrEnum):
    EXACT = "exact"  # means the profile beyond doubt
    POSSIBLE = "possible"  # an ambiguous term


@dataclass(frozen=True, slots=True)
class MentionProfile:
    """One subject to search for."""

    id: str
    title: str | None = None
    account: bool = False  # also match the connected account's username and id
    exact: tuple[str, ...] = ()
    ambiguous: tuple[str, ...] = ()  # counts only near strong evidence of the same profile


@dataclass(frozen=True, slots=True)
class Mention:
    profile_id: str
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
        terms = sorted((p.id, p.account, p.exact, p.ambiguous) for p in self.profiles)
        return hashlib.sha256(
            json.dumps([_MATCHER_VERSION, self.account_id, self.username, terms]).encode()
        ).hexdigest()


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


class _Terms:
    """Terms that match only where no word character surrounds them."""

    def __init__(self, terms: Iterable[str]) -> None:
        self._originals = {_fold(term): term for term in terms}
        alternatives = "|".join(map(re.escape, sorted(self._originals, key=len, reverse=True)))
        self._pattern = re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)") if alternatives else None

    def find(self, folded: str) -> str | None:
        found = None if self._pattern is None else self._pattern.search(folded)
        return None if found is None else self._originals[found.group()]


class _CompiledProfile:
    def __init__(self, profile: MentionProfile, account_id: int, username: str | None) -> None:
        self._id = profile.id
        self._account = str(account_id) if profile.account else None
        own = (username,) if profile.account and username else ()
        self._exact = _Terms((*profile.exact, *own))
        self._possible = _Terms(profile.ambiguous)

    def match(self, folded: str, entities: tuple[tuple[str, str], ...]) -> Mention | None:
        term = self._exact.find(folded) or self._linked(entities)
        if term is not None:
            return Mention(self._id, MentionKind.EXACT, term)
        term = self._possible.find(folded)
        return None if term is None else Mention(self._id, MentionKind.POSSIBLE, term)

    def _linked(self, entities: tuple[tuple[str, str], ...]) -> str | None:
        for kind, value in entities:
            if kind == "mention_name" and value == self._account:
                return self._account
            if kind == "text_url" and (term := self._exact.find(value)) is not None:
                return term
        return None


class MentionMatcher:
    def __init__(self, vocabulary: MentionVocabulary) -> None:
        self._profiles = [
            _CompiledProfile(profile, vocabulary.account_id, vocabulary.username) for profile in vocabulary.profiles
        ]

    def match(self, text: str | None, entities: tuple[tuple[str, str | None], ...]) -> tuple[Mention, ...]:
        """At most one finding per profile. ``entities`` are the (type, value) pairs the text does not show."""
        folded = _fold(text or "")
        linked = tuple((kind, _fold(value or "")) for kind, value in entities)
        return tuple(found for profile in self._profiles if (found := profile.match(folded, linked)) is not None)

"""Job sources: each module turns one site (or library) into `Posting`s."""

from __future__ import annotations

from dataclasses import dataclass, field

from jobhunt.db import Posting


@dataclass
class SearchResult:
    postings: list[Posting] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # in Portuguese, one per failed call
    calls: int = 0

    def merge(self, other: SearchResult) -> SearchResult:
        return SearchResult(self.postings + other.postings, self.problems + other.problems,
                            self.calls + other.calls)

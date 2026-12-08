"""Storage ports used by knowledge-learning orchestration.

The domain layer depends on these call contracts, not SQLite connections or SQL.
Adapters may implement them with the legacy SQLite Repo or another database.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol


class LearningRepository(Protocol):
    def learn_source_rows(self, sec_uid: str) -> list[dict[str, Any]]: ...

    def set_chapter_for_videos(
        self, sec_uid: str, aweme_ids: list[str], chapter: str | None
    ) -> int: ...

    def mark_unclassified(self, sec_uid: str, covered: list[str]) -> int: ...

    def commit(self) -> None: ...

    def points_for(self, sec_uid: str, status: str | None = "active") -> list[dict[str, Any]]: ...

    def merge_point_group(
        self,
        sec_uid: str,
        member_ids: Sequence[int | str],
        *,
        anchor_aweme_id: str,
        chapter: str | None,
        category: str,
        content: str,
        quote: str,
        difficulty: str | None,
        source_label: str,
        model: str,
    ) -> None: ...

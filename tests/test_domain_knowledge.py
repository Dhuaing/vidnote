"""Boundary and unit tests for pure domain services under ``vidnote.domain`` (T1.3)."""

from __future__ import annotations

import ast
from pathlib import Path

from vidnote.domain.knowledge import (
    assign_chapters,
    build_kb_view,
    extract_points_for_video,
    merge_points,
    plan_toc,
    render_manual,
)
from vidnote.domain.provenance import triage_points
from vidnote.models import OcrFrame, PointDraft

_FORBIDDEN_IMPORTS = frozenset(
    {
        "fastapi",
        "sqlite3",
        "sqlalchemy",
        "pathlib",
        "os",
        "tempfile",
        "vidnote.config",
        "vidnote.db.repo",
        "vidnote.adapters",
        "vidnote.api",
        "vidnote.cli",
    }
)


class _MemCache:
    def __init__(self) -> None:
        self.data: dict[str, object] = {}
        self.deleted: list[str] = []

    def get(self, key: str):
        return self.data.get(key)

    def set(self, key: str, value) -> None:
        self.data[key] = value

    def delete(self, key: str) -> None:
        self.deleted.append(key)
        self.data.pop(key, None)


class _StubLLM:
    def __init__(self, responses: list[tuple[object, str]]) -> None:
        self._responses = list(responses)
        self.calls: list[dict] = []

    def chat_structured(self, messages, schema, *, purpose, required_nonempty=()):
        self.calls.append({"messages": messages, "schema": schema, "purpose": purpose})
        return self._responses.pop(0)


def test_domain_package_has_no_io_or_framework_imports() -> None:
    domain_dir = Path(__file__).resolve().parents[1] / "src" / "vidnote" / "domain"
    py_files = sorted(domain_dir.glob("*.py"))
    assert py_files, "expected python modules in src/vidnote/domain"
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    for forbidden in _FORBIDDEN_IMPORTS:
                        assert not alias.name.startswith(forbidden), (
                            f"{path.name} imports forbidden module {alias.name}"
                        )
            elif isinstance(node, ast.ImportFrom) and node.module:
                for forbidden in _FORBIDDEN_IMPORTS:
                    assert not node.module.startswith(forbidden), (
                        f"{path.name} imports forbidden module {node.module}"
                    )


def test_triage_points_limits_normalizes_and_locates() -> None:
    drafts = [
        PointDraft(category="A", content="方法一", quote="先做打压测试", difficulty="未知"),
        PointDraft(category="B", content="方法二", quote="这段转写里根本没有", difficulty="高级"),
        PointDraft(category="C", content="总结三", quote="", difficulty="入门"),
    ] + [PointDraft(category="A", content=f"多余{i}", quote="") for i in range(10)]

    triaged = triage_points(
        drafts,
        "开场先说结论，先做打压测试再封槽。",
        [{"start": 0.0, "text": "开场先说结论"}, {"start": 4.5, "text": "先做打压测试再封槽"}],
        aweme_id="a1",
    )
    assert len(triaged) == 8
    assert triaged[0].status == "active"
    assert triaged[0].source_t == 4.5
    assert triaged[0].difficulty == "进阶"
    assert triaged[1].status == "unverified"
    assert triaged[1].source_t is None
    assert triaged[1].difficulty == "高级"
    assert triaged[2].status == "active"
    assert triaged[2].difficulty == "入门"


def test_extract_points_uses_cache_port_without_filesystem() -> None:
    cache = _MemCache()
    llm = _StubLLM(
        [
            (
                {
                    "points": [
                        {"category": "A", "difficulty": "入门", "content": "测试打压", "quote": "打压"},
                    ]
                },
                "json_object",
            ),
        ]
    )
    row = {"aweme_id": "a1", "description": "水电验收", "hashtags": '["装修"]'}
    ocrs = [OcrFrame(t=1.0, text="0.8MPa", conf=0.9)]
    identity = {"model": "m", "base_url": "u", "mode": "json_object"}

    status1, pts1, hit1 = extract_points_for_video(
        llm, row, "打压要保压三十分钟", ocrs, sec_uid="sec-1", model_identity=identity, cache=cache
    )
    assert status1 == "structured" and len(pts1) == 1 and hit1 is False
    assert len(llm.calls) == 1

    status2, pts2, hit2 = extract_points_for_video(
        llm, row, "打压要保压三十分钟", ocrs, sec_uid="sec-1", model_identity=identity, cache=cache
    )
    assert status2 == "structured" and len(pts2) == 1 and hit2 is True
    assert len(llm.calls) == 1


def test_merge_points_supports_uuid_ids_with_integer_prompt_aliases() -> None:
    class _MemLearningRepo:
        def __init__(self) -> None:
            self.merged_calls: list[tuple] = []
            self.committed = 0
            self.points = [
                {
                    "id": "uuid-111",
                    "aweme_id": "a1",
                    "chapter": "水电",
                    "category": "B",
                    "source_label": "V1",
                    "content": "腻子没干刷漆会裂",
                    "quote": "腻子没干",
                    "difficulty": "入门",
                    "status": "active",
                    "merged_at": None,
                },
                {
                    "id": "uuid-222",
                    "aweme_id": "a2",
                    "chapter": "水电",
                    "category": "B",
                    "source_label": "V2",
                    "content": "未干透上漆必开裂",
                    "quote": "未干透",
                    "difficulty": "入门",
                    "status": "active",
                    "merged_at": None,
                },
            ]

        def learn_source_rows(self, sec_uid: str):
            return [{"aweme_id": "a1", "theme": "装修", "description": "第一条"}, {"aweme_id": "a2", "theme": "装修", "description": "第二条"}]

        def set_chapter_for_videos(self, sec_uid: str, aweme_ids: list[str], chapter: str | None) -> int:
            for p in self.points:
                if p["aweme_id"] in aweme_ids:
                    p["chapter"] = chapter
            return len(aweme_ids)

        def mark_unclassified(self, sec_uid: str, covered: list[str]) -> int:
            return 0

        def commit(self) -> None:
            self.committed += 1

        def points_for(self, sec_uid: str, status: str | None = "active"):
            return [p for p in self.points if status is None or p["status"] == status]

        def merge_point_group(self, sec_uid, member_ids, **kwargs) -> None:
            self.merged_calls.append((sec_uid, list(member_ids), kwargs))

    repo = _MemLearningRepo()
    cache = _MemCache()
    llm = _StubLLM(
        [
            (
                {
                    "title": "装修实战手册",
                    "chapters": [{"title": "第一章 水电施工", "weight": "重", "goal": "掌握验收", "videos": "V1~V2"}],
                },
                "json_object",
            ),
            (
                {
                    "groups": [
                        {"ids": [1, 2], "category": "B", "content": "腻子干透再刷漆", "quote": "腻子没干"}
                    ]
                },
                "json_object",
            ),
        ]
    )

    rows = repo.learn_source_rows("sec-1")
    plan = plan_toc(llm, rows, sec_uid="sec-1", cache=cache)
    assert plan and plan["chapters"][0]["title"] == "水电施工"
    assign_chapters(repo, "sec-1", plan, rows)
    assert repo.points[0]["chapter"] == "水电施工"

    stats = merge_points(
        llm,
        repo,
        "sec-1",
        model_name="deepseek-flash",
        model_identity={"model": "deepseek-flash"},
        cache=cache,
    )
    assert stats["merged"] == 2 and stats["new"] == 1
    assert repo.merged_calls[0][1] == ["uuid-111", "uuid-222"]
    assert repo.merged_calls[0][2]["source_label"] == "V1,V2"

    # Volatile updated_at timestamps must not bust the semantic merge cache.
    for p in repo.points:
        p["updated_at"] = "2099-01-01T00:00:00Z"
    calls_before = len(llm.calls)
    merge_points(
        llm,
        repo,
        "sec-1",
        model_name="deepseek-flash",
        model_identity={"model": "deepseek-flash"},
        cache=cache,
    )
    assert len(llm.calls) == calls_before

    kb = build_kb_view(repo.points_for("sec-1"), plan)
    assert kb["title"] == "装修实战手册"
    assert kb["chapters"][0]["count"] == 2
    md = render_manual(repo.points_for("sec-1"), plan)
    assert "## 第一章 水电施工【重】" in md

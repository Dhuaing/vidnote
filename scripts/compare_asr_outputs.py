"""Compare local Whisper transcript with cloud ASR text (character-level similarity)."""
import argparse
import json
import re
import unicodedata
from pathlib import Path


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").lower()
    return re.sub(r"[\s\W_]+", "", text, flags=re.UNICODE)


def levenshtein(left: str, right: str) -> int:
    if len(left) < len(right):
        left, right = right, left
    previous = list(range(len(right) + 1))
    for i, ch in enumerate(left, start=1):
        current = [i]
        for j, other in enumerate(right, start=1):
            current.append(min(
                previous[j] + 1,
                current[j - 1] + 1,
                previous[j - 1] + (ch != other),
            ))
        previous = current
    return previous[-1]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--local-json", required=True)
    parser.add_argument("--cloud-text", required=True)
    parser.add_argument("--label", default="")
    parser.add_argument("--out", default="", help="append a markdown comparison section")
    args = parser.parse_args()

    local = json.loads(Path(args.local_json).read_text("utf-8"))["full_text"]
    cloud = Path(args.cloud_text).read_text("utf-8")
    left, right = normalize(local), normalize(cloud)
    distance = levenshtein(left, right)
    similarity = 1 - distance / max(len(left), len(right), 1)
    summary = {
        "label": args.label,
        "local_chars": len(local),
        "cloud_chars": len(cloud),
        "normalized_chars": [len(left), len(right)],
        "edit_distance": distance,
        "similarity": round(similarity, 4),
        "local_head": local[:60],
        "cloud_head": cloud[:60],
    }
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    if args.out:
        with Path(args.out).open("a", encoding="utf-8") as handle:
            handle.write(
                f"### {args.label}\n\n"
                f"- 本地 {len(local)} 字 / 云端 {len(cloud)} 字；"
                f"归一化后编辑距离 {distance}，字符相似度 **{similarity:.3f}**\n\n"
                f"**本地（Whisper small/int8）**\n\n> {local[:400]}\n\n"
                f"**云端（qwen3-asr-flash）**\n\n> {cloud[:400]}\n\n"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# /// script
# requires-python = ">=3.10"
# dependencies = ["markitdown[docx,xlsx,xls,pptx,pdf]>=0.1.2"]
# ///
"""raw/ の原本を converted/ の Markdown に変換し、manifest.json を更新する。

uv run scripts/convert.py                              変換して未処理の一覧を表示
uv run scripts/convert.py --mark-ingested raw/a.docx   Wiki への反映完了を記録
uv run scripts/convert.py --forget raw/a.docx          削除済みの原本を台帳から外す
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "raw"
MANIFEST = ROOT / "manifest.json"
OFFICE = {".docx", ".xlsx", ".xls", ".pptx", ".pdf"}
TEXT = {".txt", ".md", ".csv"}
IGNORED = {".gitkeep", "thumbs.db", "desktop.ini", ".ds_store"}
MIN_CHARS_PER_PAGE = 50  # これ未満の PDF はスキャンとみなす

LABELS = {
    "new": "新規(未取り込み)",
    "changed": "改訂あり(再取り込みが必要)",
    "needs_review": "要確認(内容を十分に抽出できない)",
    "duplicate": "重複(別の原本と同一内容)",
    "missing": "原本なし(削除または移動)",
}


def rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load() -> dict[str, dict]:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def save(manifest: dict[str, dict]) -> None:
    text = json.dumps(dict(sorted(manifest.items())), ensure_ascii=False, indent=2)
    MANIFEST.write_text(text + "\n", encoding="utf-8", newline="\n")


def raw_files() -> list[Path]:
    return sorted(
        p for p in RAW.rglob("*")
        if p.is_file() and p.name.lower() not in IGNORED and not p.name.startswith("~$")
    )


def pdf_pages(path: Path) -> int:
    from pdfminer.pdfpage import PDFPage

    with path.open("rb") as f:
        return sum(1 for _ in PDFPage.get_pages(f))


def extract(path: Path) -> tuple[str | None, str | None]:
    """(変換後の本文, 要確認の理由) を返す。本文が None なら原本を直接読む。"""
    ext = path.suffix.lower()
    if ext in TEXT:
        data = path.read_bytes()
        try:
            data.decode("utf-8")
            return None, None
        except UnicodeDecodeError:
            pass
        try:
            return data.decode("cp932"), None  # Shift_JIS は UTF-8 の写しを作る
        except UnicodeDecodeError:
            return None, "文字コードを判別できません。UTF-8 で保存し直してください"
    if ext not in OFFICE:
        return None, f"未対応の形式です({ext or '拡張子なし'})。docx、xlsx、pptx、PDF などで保存し直してください"

    from markitdown import MarkItDown

    try:
        text = MarkItDown().convert(str(path)).text_content.strip()
        pages = pdf_pages(path) if ext == ".pdf" else 1
    except Exception as e:  # 1 件の失敗で残りの原本を止めない
        return None, f"変換に失敗しました: {type(e).__name__}"
    chars = len("".join(text.split()))
    if chars == 0:
        return None, "文字を抽出できません。スキャンまたは画像だけの可能性があります"
    if ext == ".pdf" and chars < MIN_CHARS_PER_PAGE * pages:
        return text, f"抽出できた文字が少なすぎます({pages}ページで{chars}文字)。スキャンの可能性があります"
    return text, None


def write_converted(source: str, text: str) -> str:
    out = ROOT / "converted" / (source.removeprefix("raw/") + ".md")
    out.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(line.rstrip() for line in text.splitlines())
    out.write_text(f"<!-- 自動生成: 編集しない。原本: {source} -->\n\n{body}\n",
                   encoding="utf-8", newline="\n")
    return rel(out)


def drop_converted(entry: dict) -> None:
    if entry.get("converted"):
        (ROOT / entry["converted"]).unlink(missing_ok=True)


def scan(manifest: dict[str, dict]) -> None:
    files = {rel(p): p for p in raw_files()}
    hashes = {name: digest(p) for name, p in files.items()}

    for name in files:
        manifest.setdefault(name, {})

    # 取り込み済みの原本を優先して、同一内容の代表を決める
    originals: dict[str, str] = {}
    for name in sorted(files, key=lambda n: ("ingested_sha256" not in manifest[n], n)):
        originals.setdefault(hashes[name], name)

    for name, path in files.items():
        entry = manifest[name]
        if originals[hashes[name]] != name and entry.get("ingested_sha256") != hashes[name]:
            drop_converted(entry)  # 重複の変換結果は持たない
            entry.pop("converted", None)
            entry.pop("reason", None)
            entry["sha256"] = hashes[name]
            continue
        stale = entry.get("sha256") != hashes[name] or "converted" not in entry
        lost = entry.get("converted") and not (ROOT / entry["converted"]).exists()
        if stale or lost:
            text, reason = extract(path)
            drop_converted(entry)
            entry["sha256"] = hashes[name]
            entry["converted"] = write_converted(name, text) if text is not None else None
            entry["reason"] = reason

    for name, entry in manifest.items():
        entry.pop("duplicate_of", None)
        entry.pop("moved_from", None)
        done = entry.get("ingested_sha256")
        if name not in files:
            entry["status"] = "missing"
        elif done == entry["sha256"]:
            entry["status"] = "ingested"
        elif originals[hashes[name]] != name:
            entry["status"] = "duplicate"
            entry["duplicate_of"] = originals[hashes[name]]
        elif entry.get("reason"):
            entry["status"] = "needs_review"
        else:
            entry["status"] = "changed" if done else "new"

    gone = {e["sha256"]: n for n, e in manifest.items() if e["status"] == "missing"}
    for entry in manifest.values():
        if entry["status"] == "new" and entry["sha256"] in gone:
            entry["moved_from"] = gone[entry["sha256"]]


def normalize(arg: str) -> str:
    path = Path(arg)
    path = path if path.is_absolute() else ROOT / path
    try:
        return rel(path.resolve())
    except ValueError:
        return arg


def report(manifest: dict[str, dict]) -> None:
    for status, label in LABELS.items():
        items = [(n, e) for n, e in manifest.items() if e["status"] == status]
        if not items:
            continue
        print(f"\n## {label}: {len(items)}件")
        for name, entry in sorted(items):
            print(f"- {name}")
            if status in ("new", "changed", "needs_review"):
                print(f"    読むファイル: {entry['converted'] or name}")
            if status == "needs_review":
                print(f"    理由: {entry['reason']}")
            if "duplicate_of" in entry:
                print(f"    同一内容: {entry['duplicate_of']}")
            if "moved_from" in entry:
                print(f"    移動元と思われる原本: {entry['moved_from']}")
    done = sum(e["status"] == "ingested" for e in manifest.values())
    print(f"\n取り込み済み: {done}件 / 全{len(manifest)}件")


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="原本を変換し、manifest.json を更新する")
    parser.add_argument("--mark-ingested", nargs="+", metavar="RAW", default=[],
                        help="Wiki への反映が終わった原本を記録する")
    parser.add_argument("--forget", nargs="+", metavar="RAW", default=[],
                        help="削除済みの原本を台帳から外す")
    args = parser.parse_args()

    manifest = load()
    before = {name: entry.get("sha256") for name, entry in manifest.items()}
    scan(manifest)

    errors = []
    for name in map(normalize, args.mark_ingested):
        entry = manifest.get(name)
        if entry is None or entry["status"] == "missing":
            errors.append(f"原本がありません: {name}")
        elif name in before and before[name] != entry["sha256"]:
            errors.append(f"確認後に原本が変更されています。読み直してください: {name}")
        else:
            entry["ingested_sha256"] = entry["sha256"]
    for name in map(normalize, args.forget):
        entry = manifest.get(name)
        if entry is None or entry["status"] != "missing":
            errors.append(f"原本が残っているか、台帳にありません: {name}")
        else:
            drop_converted(entry)
            del manifest[name]

    scan(manifest)
    save(manifest)
    report(manifest)
    for message in errors:
        print(f"エラー: {message}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())

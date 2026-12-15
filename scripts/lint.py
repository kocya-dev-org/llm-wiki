# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml>=6"]
# ///
"""wiki/ を検査する。検査だけを行い、ファイルは変更しない。

uv run scripts/lint.py      エラーがあれば終了コード 1
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sys
import unicodedata
from pathlib import Path
from urllib.parse import unquote

import yaml

ROOT = Path(__file__).resolve().parent.parent
WIKI = ROOT / "wiki"
INDEX = WIKI / "index.md"
MAX_LINES = 200
STALE_DAYS = 365
LINK = re.compile(r"!?\[[^\]]*\]\((?:<([^>]+)>|((?:[^()\s]|\([^()]*\))+))(?:\s+\"[^\"]*\")?\)")
IGNORED_TEXT = re.compile(r"<!--.*?-->|^```.*?^```|`[^`\n]+`", re.S | re.M)

errors: list[str] = []
warnings: list[str] = []


def rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def key(text: str) -> str:
    """全角・半角、大文字・小文字、空白の違いを無視して比較する。"""
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def parse(path: Path) -> tuple[dict, str]:
    text = path.read_text(encoding="utf-8-sig")
    match = re.match(r"---\r?\n(.*?)\r?\n---\r?\n(.*)", text, re.S)
    if not match:
        errors.append(f"{rel(path)}: frontmatter がありません")
        return {}, text
    try:
        meta = yaml.safe_load(match[1])
    except yaml.YAMLError as e:
        errors.append(f"{rel(path)}: frontmatter を読めません({e.__class__.__name__})")
        return {}, match[2]
    return (meta if isinstance(meta, dict) else {}), match[2]


def links(path: Path, text: str) -> list[Path]:
    """相対リンクの参照先を返し、リンク切れを記録する。"""
    found = []
    for m in LINK.finditer(IGNORED_TEXT.sub("", text)):
        target = unquote(m[1] or m[2]).split("#")[0]
        if not target or re.match(r"[a-zA-Z][a-zA-Z0-9+.-]+:", target):
            continue
        dest = (path.parent / target).resolve()
        if dest.exists():
            found.append(dest)
        else:
            errors.append(f"{rel(path)}: リンク切れ: {target}")
    return found


def strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)


def check_meta(name: str, meta: dict) -> None:
    for field in ("title", "summary"):
        if not isinstance(meta.get(field), str) or not meta[field].strip():
            errors.append(f"{name}: {field} がありません")
    if not strings(meta.get("aliases")):
        errors.append(f"{name}: aliases は文字列のリストで書いてください(なければ [])")
    if not strings(meta.get("sources")) or not meta["sources"]:
        errors.append(f"{name}: sources に出典が必要です")
    updated = meta.get("updated")
    if type(updated) is not dt.date:
        errors.append(f"{name}: updated を YYYY-MM-DD で書いてください")
    elif (dt.date.today() - updated).days > STALE_DAYS:
        warnings.append(f"{name}: 更新から1年を超えています({updated})。現在も正しいか確認してください")


def index_line(path: Path, meta: dict) -> str:
    target = path.relative_to(WIKI).as_posix()
    target = f"<{target}>" if re.search(r"[\s()]", target) else target
    aliases = f"(別名: {', '.join(meta['aliases'])})" if meta["aliases"] else ""
    return f"- [{meta['title']}]({target}) — {meta['summary']}{aliases}"


def check_index(pages: dict[Path, dict]) -> None:
    text = INDEX.read_text(encoding="utf-8-sig")
    lines = [line.rstrip() for line in IGNORED_TEXT.sub("", text).splitlines()]
    listed = links(INDEX, text)
    for path, meta in pages.items():
        count = listed.count(path.resolve())
        if count > 1:
            errors.append(f"wiki/index.md: 同じページが{count}回載っています: {rel(path)}")
        if not (isinstance(meta.get("title"), str) and isinstance(meta.get("summary"), str)
                and strings(meta.get("aliases"))):
            continue  # frontmatter のエラーを先に直す
        expected = index_line(path, meta)
        if expected not in lines:
            problem = "ページと内容が違います" if count else "ページが載っていません"
            errors.append(f"wiki/index.md: {problem}: {rel(path)}\n    正しい行: {expected}")


def check_names(pages: dict[Path, dict]) -> None:
    owners: dict[str, list[tuple[str, str]]] = {}
    for path, meta in pages.items():
        aliases = meta["aliases"] if strings(meta.get("aliases")) else []
        for name in [meta.get("title"), *aliases]:
            if isinstance(name, str):
                owners.setdefault(key(name), []).append((name, rel(path)))
    for uses in owners.values():
        if len(uses) > 1:
            places = "、".join(sorted({p for _, p in uses}))
            errors.append(f"タイトル・別名の重複「{uses[0][0]}」: {places}")


def check_sources(pages: dict[Path, dict], cited: dict[Path, list[Path]]) -> None:
    manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
    used = set()
    for path, meta in pages.items():
        sources = meta["sources"] if strings(meta.get("sources")) else []
        used.update(sources)
        for source in sources:
            if not source.startswith("raw/") or not (ROOT / source).is_file():
                errors.append(f"{rel(path)}: 出典の原本がありません: {source}")
        for dest in cited[path]:
            if dest.is_relative_to(ROOT / "raw") and rel(dest) not in sources:
                errors.append(f"{rel(path)}: 本文の出典が sources にありません: {rel(dest)}")

    ignored = {".gitkeep", "thumbs.db", "desktop.ini", ".ds_store"}
    files = {rel(p): p for p in (ROOT / "raw").rglob("*")
             if p.is_file() and p.name.lower() not in ignored and not p.name.startswith("~$")}
    for name, path in sorted(files.items()):
        entry = manifest.get(name, {})
        done = entry.get("ingested_sha256")
        if entry.get("status") == "duplicate":
            warnings.append(f"{name}: {entry['duplicate_of']} と同一内容です")
        elif done is None:
            warnings.append(f"{name}: 未取り込みです")
        elif done != hashlib.sha256(path.read_bytes()).hexdigest():
            warnings.append(f"{name}: 取り込み後に改訂されています")
        elif name not in used:
            warnings.append(f"{name}: 取り込み済みですが、出典にしているページがありません")
    for name in sorted(manifest.keys() - files.keys()):
        warnings.append(f"{name}: 台帳にありますが、原本がありません")


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    pages: dict[Path, dict] = {}
    cited: dict[Path, list[Path]] = {}
    for path in sorted(WIKI.rglob("*.md")):
        if path.parent == WIKI:
            if path != INDEX and not re.fullmatch(r"log(-\d{4})?\.md", path.name):
                errors.append(f"{rel(path)}: procedures/ か reference/ に置いてください")
            continue
        meta, body = parse(path)
        pages[path] = meta
        check_meta(rel(path), meta)
        cited[path] = links(path, body)
        count = len(path.read_text(encoding="utf-8-sig").splitlines())
        if count > MAX_LINES:
            warnings.append(f"{rel(path)}: {count}行あります({MAX_LINES}行まで)。分割を検討してください")

    inbound = {dest for path, dests in cited.items() for dest in dests if dest != path.resolve()}
    for path in pages:
        if path.resolve() not in inbound:
            warnings.append(f"{rel(path)}: 他のページからリンクされていません")

    check_index(pages)
    check_names(pages)
    check_sources(pages, cited)

    for label, items in (("エラー", errors), ("警告", warnings)):
        if items:
            print(f"## {label}: {len(items)}件")
            print("\n".join(f"- {item}" for item in items) + "\n")
    print(f"ページ数: {len(pages)} / エラー: {len(errors)} / 警告: {len(warnings)}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())

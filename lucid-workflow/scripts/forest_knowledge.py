"""Project knowledge. Markdown is authoritative. Indexes are disposable and process-local."""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections import defaultdict
from functools import lru_cache
from pathlib import Path, PurePosixPath
from threading import Lock

from yaml_common import atomic_write_text, file_lock, normalize_project_path


ROOT = ".doc-forest/.doc-forest"
MAX_ENTRIES = 16
MAX_CHARS = 4096
MAX_FILE_BYTES = 512 * 1024
MARKER = "<!-- lucid:"
KINDS = {
    "context": "ctx", "scenario": "scn", "adr": "adr", "spec": "spec",
    "architecture": "arch", "glossary": "term", "runbook": "run",
}
ID = re.compile(r"(" + "|".join(KINDS.values()) + r")-[0-9a-f]{16}")
INTENT = {
    "spec": re.compile(r"规格|功能要求|验收标准|\bspecs?\b"),
    "architecture": re.compile(r"架构|模块边界|数据流|\barchitecture\b"),
    "glossary": re.compile(r"术语|含义|什么意思|是什么|\b(glossary|define|meaning)\b"),
    "runbook": re.compile(r"操作手册|排障|操作步骤|回滚|\b(runbook|rollback|troubleshoot)\b"),
    "adr": re.compile(r"决策|为什么|\b(adr|why)\b"),
    "scenario": re.compile(r"场景|复现|\bscenarios?\b"),
}
HEADER = re.compile(r"^<!-- lucid:(.+) -->\n## ([^\n]+)\n", re.M)
REVISION_PREFIX = re.compile(r"^(?:(?:commit|提交)[:：]?\s*)?[0-9a-f]{7,64}\s+", re.I)
HISTORY_QUERY = re.compile(r"追溯|变更历史|提交记录|(?:最近|上次)(?:的)?(?:变更|修改|提交)|\b(?:git log|history|last change)\b", re.I)


def _reference_only(kind: str, content: str, paths: list[str]) -> bool:
    """Require an exact path match. A citation followed by an explanation is durable."""
    if kind != "context" or not paths:
        return False
    body = REVISION_PREFIX.sub("", content.strip(), count=1)
    return sorted(body.split("\n")) == sorted(paths)


def _relative(name: str) -> str:
    normalized = normalize_project_path(name)
    if any(ord(char) < 32 for char in name) or any(
        ":" in part or part.endswith((" ", ".")) or part.casefold() in (".git", ".doc-forest")
        for part in normalized.split("/")
    ):
        raise ValueError("无效的知识目录或关联路径")
    return normalized


def _check_entry(data: dict) -> None:
    kind = data.get("kind")
    key = data.get("id")
    if not isinstance(kind, str) or kind not in KINDS or not isinstance(key, str) or not (
        ID.fullmatch(key) and key.startswith(KINDS[kind] + "-")
    ):
        raise ValueError("无效的知识类型或 ID")
    paths = data.get("related_paths", [])
    if not isinstance(paths, list) or any(_relative(path) != path for path in paths):
        raise ValueError("无效关联路径")
    if "supersedes" in data and (kind != "adr" or not isinstance(data["supersedes"], str)
                                 or not ID.fullmatch(data["supersedes"])):
        raise ValueError("只有 ADR 可以替代历史决策")


def _unique_fields(pairs: list[tuple]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("知识记录元数据含重复字段")
    return fields


def _parse(text: str, path: str) -> list[dict]:
    headers = list(HEADER.finditer(text))
    if not headers or headers[0].start() or text.count(MARKER) != len(headers):
        raise ValueError(f"{path} 含有无法识别的知识记录")
    entries = []
    for i, match in enumerate(headers):
        end = headers[i + 1].start() if i + 1 < len(headers) else len(text)
        body = text[match.end():end].strip("\n")
        title = match[2]
        meta = json.loads(match[1], object_pairs_hook=_unique_fields)
        if (not isinstance(meta, dict) or set(meta) - {"id", "kind", "related_paths", "supersedes"}
                or not title.strip() or not body.strip()):
            raise ValueError(f"{path} 知识记录格式错误")
        _check_entry(meta)
        revision = hashlib.sha256(text[match.start():end].rstrip("\n").encode()).hexdigest()
        entries.append(dict(meta, title=title, content=body, path=path, revision=revision,
                            line=text.count("\n", 0, match.start()) + 2))
    return entries


def _scan(directory: Path):
    # Never treat an unmanaged file or a link as a writable knowledge document.
    with os.scandir(directory) as children:
        for item in children:
            if item.is_symlink():
                raise ValueError(f"知识目录不允许符号链接 {item.name}")
            if item.is_dir(follow_symlinks=False):
                yield from _scan(Path(item.path))
            elif item.is_file(follow_symlinks=False) and item.name.endswith(".md"):
                stat = item.stat(follow_symlinks=False)
                if stat.st_size > MAX_FILE_BYTES:
                    raise ValueError(f"请拆分过大的知识文件 {item.name}")
                yield (item.path, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
            elif not (item.name.startswith(".") and item.name.endswith(".tmp")):
                raise ValueError(f"未知知识文件 {item.name}")


@lru_cache(maxsize=1024)
def _document(root: Path, signature: tuple):
    path = Path(signature[0])
    text = path.read_text(encoding="utf-8")
    entries = _parse(text, path.relative_to(root).as_posix())
    terms = [_terms(row["title"] + " " + row["content"]) for row in entries]
    return text, entries, terms


def _terms(text: str) -> set[str]:
    terms = set()
    for token in re.findall(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]{2,}", text.casefold()):
        if token[0].isascii():
            terms.add(token)
        else:
            terms.update(token[i:i + 2] for i in range(len(token) - 1))
    return terms - {"修改", "修复", "实现", "处理", "更新", "支持", "问题", "功能", "检查",
                    "查询", "调整", "代码", "文件", "需要", "当前", "用户", "fix", "the", "and", "for"}


class Index:
    def __init__(self, root: Path, signatures: tuple):
        self.files = {}
        self.rows = {}
        self.replaced = {}
        self.paths = defaultdict(set)
        self.words = defaultdict(set)
        self.titles = defaultdict(set)
        self.references = set()
        for signature in signatures:
            text, entries, terms = _document(root, signature)
            self.files[Path(signature[0])] = (text, entries)
            for row, words in zip(entries, terms):
                key = row["id"]
                if key in self.rows:
                    raise ValueError(f"重复知识 ID {key}")
                self.rows[key] = row
                if _reference_only(row["kind"], row["content"], row.get("related_paths", [])):
                    self.references.add(key)
                self.titles[row["title"].casefold()].add(key)
                if "supersedes" in row:
                    old = row["supersedes"]
                    if old in self.replaced:
                        raise ValueError(f"重复替代 {old}")
                    self.replaced[old] = key
                for path in row.get("related_paths", []):
                    self.paths[path].add(key)
                for word in words:
                    self.words[word].add(key)
        self._validate_chain()

    def _validate_chain(self):
        checked = set()
        for old in self.replaced:
            if old not in self.rows or self.rows[old]["kind"] != "adr":
                raise ValueError(f"找不到被替代的 ADR {old}")
            chain = set()
            while old in self.replaced and old not in checked:
                if old in chain:
                    raise ValueError(f"ADR 循环替代 {old}")
                chain.add(old)
                old = self.replaced[old]
            checked.update(chain)


@lru_cache(maxsize=4)
def _snapshot(root: Path, signatures: tuple) -> Index:
    return Index(root, signatures)


def index(root: Path) -> Index:
    base = root / ROOT
    if base.parent.is_symlink() or base.is_symlink():
        raise ValueError("知识根目录不允许符号链接")
    signatures = tuple(sorted(_scan(base))) if base.exists() else ()
    return _snapshot(root, signatures)


def read(root: Path, entry_id: str) -> dict:
    catalog = index(root)
    if entry_id not in catalog.rows:
        raise ValueError(f"未知知识 ID {entry_id}")
    row = dict(catalog.rows[entry_id])
    if entry_id in catalog.replaced:
        row["superseded_by"] = catalog.replaced[entry_id]
    return row


def _destination(catalog: Index, folder: Path, kind: str, key: str, size: int) -> Path:
    if kind == "adr":
        return folder / f"{key}.md"
    # Roll over at a complete entry boundary. No rewriting or moving older documents.
    stem = kind + "s" if kind in {"spec", "scenario", "runbook"} else kind
    number = 1
    while True:
        path = folder / (f"{stem}.md" if number == 1 else f"{stem}-{number}.md")
        if path not in catalog.files:
            return path
        text, rows = catalog.files[path]
        if len(rows) < MAX_ENTRIES and len(text) + size <= MAX_CHARS:
            return path
        number += 1


def upsert(root: Path, lock: Path, kind: str, title: str, content: str, *,
           topic: str = "", related_paths: list[str] | None = None, entry_id: str = "",
           revision: str = "", supersedes: str = "", keep_reference: bool = False) -> dict:
    if kind not in KINDS or not title.strip() or not content.strip() or "\n" in title or "\r" in title:
        raise ValueError("需要有效类型、单行标题和非空正文")
    if MARKER in title or MARKER in content:
        raise ValueError("正文不能包含保留的记录标记")
    title = title.strip()
    content = content.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if len(title) > 120:
        raise ValueError("标题最多 120 字")
    if topic:
        _relative(topic)
    paths = sorted(set(_relative(p) for p in related_paths or []))
    if not entry_id and not revision and not supersedes and not keep_reference and _reference_only(kind, content, paths):
        return {"skipped": "reference_only"}
    with file_lock(lock):
        catalog = index(root)
        old = catalog.rows.get(entry_id)
        if entry_id and (not old or old["revision"] != revision):
            raise ValueError("revision_mismatch 请重新读取知识条目")
        if not entry_id and revision:
            raise ValueError("revision 需要 entry_id")
        if old and (kind != old["kind"] or kind == "adr" or topic or supersedes):
            raise ValueError("更新保留类型与位置，ADR 请新增替代记录")
        if old:
            if related_paths is None:
                paths = old.get("related_paths", [])
            if not keep_reference and _reference_only(kind, content, paths):
                return {"skipped": "reference_only"}
            if (title, content, paths) == (old["title"], old["content"], old.get("related_paths", [])):
                return dict(old)
        if not topic and paths:
            parents = [p if (root / p).is_dir() else str(PurePosixPath(p).parent) for p in paths]
            topic = os.path.commonpath(parents).replace("\\", "/")
            if topic == ".":
                topic = ""
        folder = root / ROOT / topic
        if kind == "adr":
            folder /= "adr"
        key = entry_id or KINDS[kind] + "-" + uuid.uuid4().hex[:16]
        meta = {"kind": kind, "id": key}
        if paths:
            meta["related_paths"] = paths
        if supersedes:
            meta["supersedes"] = supersedes
        _check_entry(meta)
        if not old:
            for row in catalog.rows.values():
                if (row["kind"] == kind and row["title"] == title and row["content"] == content
                        and row.get("related_paths", []) == paths and row.get("supersedes", "") == supersedes
                        and (root / row["path"]).parent == folder and row["id"] not in catalog.replaced):
                    return dict(row)
            if supersedes and (supersedes in catalog.replaced or
                               catalog.rows.get(supersedes, {}).get("kind") != "adr"):
                raise ValueError("被替代的 ADR 不存在或已有替代记录")
        header = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
        block = f"{MARKER}{header} -->\n## {title}\n{content}\n"
        path = root / old["path"] if old else _destination(catalog, folder, kind, key, len(block))
        original, rows = catalog.files.get(path, ("", []))
        if old:
            matches = list(HEADER.finditer(original))
            i = next(i for i, item in enumerate(rows) if item["id"] == key)
            tail = original[matches[i + 1].start():] if i + 1 < len(rows) else ""
            updated = original[:matches[i].start()] + block + ("\n" if tail else "") + tail
        else:
            updated = (original.rstrip("\n") + "\n\n" if original else "") + block
        if len(updated.encode()) > MAX_FILE_BYTES:
            raise ValueError("知识文档过大，请按主题拆分")
        parsed = _parse(updated, path.relative_to(root).as_posix())
        if {r["id"]: r["revision"] for r in parsed if r["id"] != key} != {
            r["id"]: r["revision"] for r in rows if r["id"] != key
        }:
            raise ValueError("相邻知识记录发生变化")
        if path.is_symlink() or path.resolve() != path.absolute() or (
            path.read_text(encoding="utf-8") if path.exists() else ""
        ) != original:
            raise ValueError("知识文件已变动，请重新读取")
        if original != updated:
            atomic_write_text(path, updated)
        return next(row for row in parsed if row["id"] == key)


COSMETIC = re.compile(
    r"(?:(?:仅|只|单纯)?(?:修复|修改|修正|调整)?(?:拼写|格式化|缩进|错别字)"
    r"|(?:仅|只|单纯)(?:修复|修改|修正|调整).+的(?:拼写|缩进|错别字)"
    r"|fix typos?|format only)[。.!！]?", re.I)


class DeliveryHistory:
    """Bounded, process-local delivery state for one project/session/task."""

    def __init__(self):
        self._lock = Lock()
        self._seen: dict[str, str] = {}

    def remember(self, row: dict) -> None:
        with self._lock:
            self._record(row)

    def _record(self, row: dict) -> None:
        self._seen.pop(row["id"], None)
        self._seen[row["id"]] = row["revision"]
        if len(self._seen) > 1024:
            self._seen.pop(next(iter(self._seen)))

    def page(self, ranked, rows, offset, limit, explicit):
        # Offsets refer to the original ranking, even after earlier pages were delivered.
        with self._lock:
            page = []
            for pos in range(offset, len(ranked)):
                key = ranked[pos][1]
                row = rows[key]
                if key not in explicit and self._seen.get(key) == row["revision"]:
                    continue
                if len(page) == limit:
                    return page, pos
                page.append(key)
                self._record(row)
            return page, None


def search(root: Path, task: str, keywords: list[str], anchors: list[str], locations: list[dict],
           limit: int = 3, offset: int = 0, kind: str = "", history: DeliveryHistory | None = None,
           source_hints: set[str] | None = None, *, automatic: bool = False) -> dict:
    """Rank matching entries, never inject the entire document or its ancestors."""
    if kind and kind not in KINDS:
        raise ValueError("未知的知识类型")
    if not 0 <= limit <= 10 or offset < 0:
        raise ValueError("知识条数应为 0 到 10，偏移量不能为负")
    if not limit or COSMETIC.fullmatch(task.strip()):
        return {}
    try:
        catalog = index(root)
    except (OSError, ValueError) as exc:
        return {"knowledge_error": str(exc)}
    if not catalog.rows:
        return {}
    query = " ".join([task, *keywords]).casefold()
    preferred = {name for name, pattern in INTENT.items() if pattern.search(query)}
    want_history = not automatic or bool(HISTORY_QUERY.search(task))
    explicit = {m[0] for m in ID.finditer(query)}
    terms = _terms(query)
    matches = defaultdict(set)
    exact_titles = catalog.titles.get(task.strip().casefold(), ())
    for key in exact_titles:
        matches[key] = set()
    for term in terms:
        for key in catalog.words.get(term, ()):
            matches[key].add(term)
    linked = {}
    inherited_context = set()
    sources = [item["path"] for item in locations[:3] if item["role"] == "source"]
    primary = set(anchors or sources[:1])
    # A matching title may identify the source even when a test ranks first.
    if automatic and not anchors and not explicit:
        for key in matches:
            if key in catalog.replaced or key in catalog.references:
                continue
            row = catalog.rows[key]
            title = row["title"].casefold()
            if len(title) >= 2 and title in query:
                primary.update(row.get("related_paths", []))
    for path in anchors + sources:
        for depth, part in enumerate([path, *(str(p) for p in PurePosixPath(path).parents)]):
            for key in catalog.paths.get(part, ()):
                # Only context is inherited solely by directory membership.
                inherited = catalog.rows[key]["kind"] == "context"
                if depth and not inherited and key not in matches:
                    continue
                if depth and inherited and path in primary:
                    inherited_context.add(key)
                weight = (45 if path in anchors else 30) if not depth else 15
                linked[key] = max(linked.get(key, 0), weight)
    ranked = []
    match = {}
    fallback = []
    reference_paths = set()
    history_scores = {}
    matched_topic = False
    candidates = explicit if explicit else matches.keys() | linked.keys()
    for key in candidates:
        if key not in catalog.rows:
            continue
        if key in catalog.replaced and key not in explicit:
            continue
        row = catalog.rows[key]
        if kind and row["kind"] != kind:
            continue
        title = row["title"].casefold()
        exact = key in exact_titles or (len(title) >= 2 and title in query)
        if key in catalog.references and not (want_history or key in explicit or key in exact_titles):
            # A whole topic can still locate code without returning the old Git citation.
            if not anchors and len(title) >= 4 and title in task.casefold():
                reference_paths.update(row["related_paths"])
            elif not anchors and not locations and not explicit:
                # Use existing titles as a last resort. Never inject commit bodies.
                overlap = (_terms(title) & terms) - {"开发", "合并", "新增", "优化", "bug", "feat"}
                if len(overlap) >= 2:
                    for path in row["related_paths"]:
                        history_scores[path] = max(history_scores.get(path, 0), len(overlap))
            continue
        shared = len(matches[key])
        hits = _terms(title) & terms
        title_hits = len(hits)
        # Two overlapping Chinese bigrams in prose can describe just one fragment.
        if automatic and not title_hits and shared == 2:
            a, b = matches[key]
            if not a.isascii() and not b.isascii():
                for left, right in ((a, b), (b, a)):
                    fragment = left + right[1:]
                    if left[-1] == right[0] and fragment in query and fragment in row["content"]:
                        shared = 1
        direct = not primary.isdisjoint(row.get("related_paths", []))
        # A lone title fragment must identify a single active topic, even across bodies.
        distinct = (automatic and direct and shared == 1 and title_hits and
                    all(other == key or other in catalog.replaced or other in catalog.references
                        for other in catalog.words[next(iter(hits))]))
        strong = exact or shared >= 2 or (title_hits and len(terms) == 1) or distinct
        # Incidental overlap across modules is weak evidence for injecting background.
        if (not want_history and row["kind"] == "context" and key not in linked and not exact
                and key not in explicit and shared * 2 <= len(terms)):
            continue
        if strong or key in explicit:
            matched_topic = True
        match[key] = ("id" if key in explicit else "title" if exact else "terms" if strong
                      else "context" if key in inherited_context else "path")
        if not (strong or key in explicit or key in inherited_context):
            # A symbol-only lookup can still identify one unambiguous topic.
            # Do not fill spare slots with unrelated notes on the same file.
            if (key in linked and (kind or row["kind"] not in {"glossary", "runbook"})
                    and direct):
                fallback.append(key)
            continue
        score = (1000 * (key in explicit) + 180 * exact + linked.get(key, 0)
                 + 12 * title_hits + min(shared, 10) + 60 * (row["kind"] in preferred))
        ranked.append((-score, key))
    if not matched_topic and fallback:
        if len({catalog.rows[key]["title"].casefold() for key in fallback}) == 1:
            ranked.extend((-linked[key], key) for key in fallback)
    if source_hints is not None and not ranked and len(reference_paths) <= limit:
        if not reference_paths and history_scores:
            best = max(history_scores.values())
            winners = [path for path, score in history_scores.items() if score == best]
            if len(winners) == 1:
                reference_paths.update(winners)
        source_hints.update(reference_paths)
    if not ranked:
        return {}
    ranked.sort()
    if history is not None:
        page, next_offset = history.page(ranked, catalog.rows, offset, limit, explicit)
    else:
        page = [key for _, key in ranked[offset:offset + limit]]
        next_offset = offset + limit if offset + limit < len(ranked) else None
    # Follow the delivered page. If everything was already read, retain its navigation.
    if source_hints is not None and not anchors:
        for key in page or [key for _, key in ranked[offset:offset + limit]]:
            if match[key] in {"id", "title"}:
                source_hints.update(catalog.rows[key].get("related_paths", ()))
    if not page:
        return {}
    output = []
    for key in page:
        row = catalog.rows[key]
        hit = {field: row[field] for field in ("id", "kind", "path", "line", "title")}
        hit["match"] = match[key]
        if key in catalog.replaced:
            hit["superseded_by"] = catalog.replaced[key]
        body = row["content"]
        hit["truncated"] = len(body) > 320
        if hit["truncated"]:
            if row["kind"] == "runbook":
                # Never present steps without their preconditions or rollback instructions.
                output.append(hit)
                continue
            folded = body.casefold()
            # Choose a window at the longest matching phrase, even near the end.
            phrases = {word.casefold() for word in [task, *keywords, *terms] if word}
            ordered = sorted(phrases, key=lambda word: (-len(word), word))
            start = next((folded.find(word) for word in ordered if word in folded), 0)
            start = max(0, min(start - 60, len(body) - 320))
            body = body[start:start + 320]
        hit["content"] = body
        output.append(hit)
    report = {"knowledge": output}
    if next_offset is not None:
        report["knowledge_next"] = next_offset
    return report

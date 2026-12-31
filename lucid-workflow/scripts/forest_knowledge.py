"""Project knowledge. Markdown is authoritative. Indexes are disposable and process-local."""

from __future__ import annotations

import hashlib
import json
from bisect import bisect_left
import os
import re
import stat
import tempfile
import unicodedata
import uuid
from collections import defaultdict
from contextlib import nullcontext
from functools import lru_cache
from pathlib import Path, PurePosixPath
from threading import Lock

import workflow_schema
from yaml_common import atomic_write_text, file_lock


ROOT = ".doc-forest/.doc-forest"
MAX_ENTRIES = 16
MAX_CHARS = 4096
SNIPPET_CHARS = 320
MAX_FILE_BYTES = 512 * 1024
_WINDOWS = os.name == "nt"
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
    normalized = workflow_schema.normalize_project_path(name)
    if any(ord(char) < 32 for char in name) or any(
        ":" in part or part.endswith((" ", ".")) or part.casefold() in (".git", ".doc-forest")
        for part in normalized.split("/")
    ):
        raise ValueError("无效的知识目录或关联路径")
    return normalized


def _changed_path(name: str) -> str:
    """Accept any project-relative Git path, including names that are only legal on POSIX."""
    if (not isinstance(name, str) or not name or name.startswith("/")
            or any(ord(char) < 32 for char in name) or (_WINDOWS and "\\" in name)):
        raise ValueError(f"无效的改动路径: {name!r}")
    parts = name.split("/")
    folded = [part.casefold() for part in parts]
    if (any(part in ("", ".", "..") for part in parts) or ".git" in folded
            or re.fullmatch(r"[a-z]:", folded[0])
            or (_WINDOWS and (any(":" in part for part in parts)
                              or any(part.endswith((" ", ".")) for part in parts)))):
        raise ValueError(f"无效的改动路径: {name!r}")
    return "/".join(parts)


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


_IRREGULAR_PLURALS = {
    "aches": "ache", "analyses": "analysis", "aliases": "alias", "apis": "api", "biases": "bias",
    "bonuses": "bonus", "brownies": "brownie", "buses": "bus", "caches": "cache", "calories": "calorie",
    "campuses": "campus", "circuses": "circus", "clis": "cli", "coaches": "coach", "cookies": "cookie",
    "crises": "crisis", "diagnoses": "diagnosis", "focuses": "focus", "gases": "gas",
    "hippies": "hippie", "hypotheses": "hypothesis", "kiwis": "kiwi", "lenses": "lens",
    "movies": "movie", "newbies": "newbie", "news": "news", "niches": "niche",
    "parentheses": "parenthesis", "quizzes": "quiz", "rookies": "rookie", "selfies": "selfie",
    "series": "series", "skis": "ski", "species": "species", "statuses": "status",
    "surpluses": "surplus", "taxis": "taxi", "theses": "thesis", "veggies": "veggie",
    "viruses": "virus", "zombies": "zombie",
}
_INVARIANT_WORDS = {"has", "was", "does", "goes"}


_IRREGULAR_SINGULARS = {singular: plural for plural, singular in _IRREGULAR_PLURALS.items()}


def _singular(term: str) -> str:
    """Match English plurals in both directions, e.g. quota and quotas, policy and policies."""
    if not term.isascii() or len(term) <= 2:
        return term
    if term in _INVARIANT_WORDS:
        return term
    if term in _IRREGULAR_PLURALS:
        return _IRREGULAR_PLURALS[term]
    if term in _IRREGULAR_SINGULARS:
        return term
    if term.endswith(("sses", "xes", "ches", "shes", "zzes")):
        return term[:-2]
    if term.endswith("ies"):
        return term[:-1] if len(term) == 4 else term[:-3] + "y"
    if term.endswith("s") and not term.endswith(("ss", "us", "is")):
        return term[:-1]
    return term


def _plural(term: str) -> str:
    if term in _IRREGULAR_SINGULARS:
        return _IRREGULAR_SINGULARS[term]
    if term.endswith("y") and len(term) > 1 and term[-2] not in "aeiou":
        return term[:-1] + "ies"
    if term.endswith(("s", "x", "z", "ch", "sh")):
        return term + "es"
    return term + "s"


_CASE_PROBE_NAMES = (".doc-forest.yml", ".doc-forest", "AGENTS.md", "README.md")


def _probe_cased_entry(path: Path) -> bool | None:
    """Compare a known existing entry with its case-swapped spelling; None when not comparable."""
    name = path.name
    index = next((i for i, char in enumerate(name)
                  if char.isalpha() and len(char.swapcase()) == 1 and char.swapcase() != char), None)
    if index is None:
        return None
    swapped = name[:index] + name[index].swapcase() + name[index + 1:]
    try:
        entry_stat = os.lstat(path)
    except OSError:
        return None
    try:
        other_stat = os.lstat(path.with_name(swapped))
    except FileNotFoundError:
        # The original entry exists but its case-swapped spelling does not.
        return False
    except OSError:
        return None
    return os.path.samestat(other_stat, entry_stat)


def _probe_case_insensitive(directory: Path) -> bool | None:
    """Return True when directory is case-insensitive, False when case-sensitive, None if unprobeable."""
    # Check project markers directly so a directory with many entries never needs a temp file.
    for name in _CASE_PROBE_NAMES:
        probed = _probe_cased_entry(directory / name)
        if probed is not None:
            return probed
    stack = [directory]
    checked = 0
    while stack and checked < 64:
        current = stack.pop()
        try:
            iterator = os.scandir(current)
        except OSError:
            continue
        with iterator:
            while checked < 64:
                try:
                    entry = next(iterator)
                except StopIteration:
                    break
                except OSError:
                    break
                checked += 1
                try:
                    probed = _probe_cased_entry(Path(entry.path))
                    if probed is not None:
                        return probed
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                except OSError:
                    continue
    # No cased entry was available to compare (for example an empty or unreadable directory);
    # try a temporary probe in the same directory, which may be a nearest existing ancestor.
    try:
        handle, name = tempfile.mkstemp(prefix=".LucidProbe", suffix=".tmp", dir=directory)
    except OSError:
        return None
    probe = Path(name)
    try:
        os.close(handle)
        other = probe.with_name(probe.name.swapcase())
        return other.exists() and os.path.samefile(other, probe)
    except OSError:
        return None
    finally:
        try:
            probe.unlink()
        except OSError:
            pass


@lru_cache(maxsize=64)
def _case_insensitive(root: str) -> bool:
    path = Path(root).resolve()
    existing = next((item for item in (path, *path.parents) if item.is_dir()), None)
    if existing is not None:
        probed = _probe_case_insensitive(existing)
        if probed is not None:
            return probed
    return _WINDOWS


def _fold(path: str, fold: bool) -> str:
    return unicodedata.normalize("NFC", path).casefold() if fold else path


class Index:
    def __init__(self, root: Path, signatures: tuple):
        self.files = {}
        self.rows = {}
        self.replaced = {}
        self.paths = defaultdict(set)
        self.fold = _case_insensitive(str(root))
        self.words = defaultdict(set)
        self.singulars = defaultdict(set)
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
                    self.singulars[_singular(word)].add(key)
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


def _check_existing_spec(catalog, paths, title, content, distinct_from):
    """Prompt for an optimistic edit, never infer which record to replace."""
    if not paths:
        return
    numeric = re.compile(r"\d+|[一二两三四五六七八九十]+(?:个|条|次|位|项|字节|字符|天|秒)")
    values = numeric.findall(content)
    sources = set(paths)
    candidates = []
    for row in catalog.rows.values():
        if row["kind"] != "spec" or not sources.intersection(row.get("related_paths", ())):
            continue
        previous = numeric.findall(row["content"])
        if row["title"] == title or (previous and values and previous != values):
            if distinct_from.get(row["id"]) != row["revision"]:
                candidates.append(row["id"])
    if candidates:
        raise ValueError(
            f"existing_spec 同一源码已有规格 {', '.join(candidates[:5])}。"
            "先用 knowledge.read(entry_id=…) 核对全文，修改原规则须传 entry_id 和最新 revision，"
            "保留其他内容并省略 topic。仅新增独立规则时传 distinct_from={旧条目ID: 最新revision}，逐项核对。"
        )


def upsert(root: Path, lock: Path, kind: str, title: str, content: str, *,
           topic: str = "", related_paths: list[str] | None = None, entry_id: str = "",
           revision: str = "", supersedes: str = "", keep_reference: bool = False, write_guard=None,
           distinct_from: dict[str, str] | None = None) -> dict:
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
            raise ValueError("revision_mismatch 请重新读取知识条目，使用最新 revision，不能用 entry_id 代替版本。")
        if not entry_id and revision:
            raise ValueError("revision 需要 entry_id")
        if old and (kind != old["kind"] or kind == "adr" or topic or supersedes):
            raise ValueError("更新保留类型与位置，ADR 请新增替代记录")
        if old:
            if related_paths is None:
                paths = old.get("related_paths", [])
            if not keep_reference and _reference_only(kind, content, paths):
                with write_guard or nullcontext():
                    return {"skipped": "reference_only"}
            if (title, content, paths) == (old["title"], old["content"], old.get("related_paths", [])):
                with write_guard or nullcontext():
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
            if kind == "spec" and distinct_from is not None:
                _check_existing_spec(catalog, paths, title, content, distinct_from)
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
            with write_guard or nullcontext():
                atomic_write_text(path, updated)
        return next(row for row in parsed if row["id"] == key)


COSMETIC = re.compile(
    r"(?:(?:仅|只|单纯)?(?:修复|修改|修正|调整)?(?:拼写|格式化|缩进|错别字)"
    r"|(?:仅|只|单纯)(?:修复|修改|修正|调整).+的(?:拼写|缩进|错别字)"
    r"|fix typos?|format only)[。.!！]?", re.I)


_NUM_QUAL = r"(?:up\s+to|at\s+least|at\s+most|no\s+more\s+than|no\s+less\s+than|more\s+than|less\s+than|over|under)"
_CN_CHANGE = (
    r"新增|添加|增加|减少|设定|设为|设成|设到|设至|改为|改成|改到|改至|更改|引入|修改|变更|变更至|变为|变成|变至|转为|转至|"
    r"调整到|调整至|调整为|调整|替换|废弃|移除|删除|修复|重构|更新|确定|采用|切换|降低|提高|提升|下调|降到|降至|升到|升至|"
    r"调到|调至|调成|改动|缩减|延长|缩短|"
    r"优化|改进|升级|迁移|补充|完善|简化|拆分|合并|"
    r"取消|禁用|停用|启用|关闭|开启|撤掉|撤下|下线|"
    r"(?<!默认)(?<!系统)(?<!当前)(?<!原有)(?<!现有)(?<!界面)(?<!页面)(?<!权限)设置(?!项|页|界面|窗口|面板|菜单)"
)
# Python's \b treats CJK characters as word characters, so English keywords need explicit
# ASCII boundaries to match when they sit directly beside Chinese text.
_ASCII_L = r"(?<![a-z0-9_])"
_ASCII_R = r"(?![a-z0-9_])"
_EN_CHANGE = (
    r"add(?:s|ed|ing)?|chang(?:e|es|ed|ing)|replac(?:e|es|ed|ing)|remov(?:e|es|ed|ing)|"
    r"fix(?:es|ed|ing)?|adopt(?:s|ed|ing)?|updat(?:e|es|ed|ing)|set(?:s)?|"
    r"setting(?=\s+(?:(?:the|a|an)\s+)?"
    r"(?!(?:(?:up|down)\s+to\b|(?:at|least|most|more|less|over|under|to)\b))"
    r"(?:[\"'`]?[a-z0-9][a-z0-9_-]*[\"'`]?\s+){1,4}(?:(?:up|down)\s+)?to\s+(?:"
    + _NUM_QUAL + r"\s+)?\d)|"
    r"rais(?:e|es|ed|ing)|"
    r"lower(?![-_\s]+(?:bounds?|cases?|ends?|limits?|layers?|levels?)\b(?![^，。；,;\n]*?\bto\s+\d))|"
    r"lower(?:s|ed|ing)(?![a-z0-9_])|"
    r"increas(?:e|es|ed|ing)|reduc(?:e|es|ed|ing)|decreas(?:e|es|ed|ing)|"
    r"extend(?:s|ed|ing)?|shorten(?:s|ed|ing)?|bump(?:s|ed|ing)?|doubl(?:e|es|ed|ing)|halv(?:e|es|ed|ing)|"
    r"tighten(?:s|ed|ing)?|reset(?:s|ting)?|adjust(?:s|ed|ing)?|introduc(?:e|es|ed|ing)|"
    r"deprecat(?:e|es|ed|ing)|delet(?:e|es|ed|ing)|modif(?:y|ies|ied|ication|ications|ying)|"
    r"disable(?:s|d|ing)?|enable(?:s|d|ing)?|turn(?:s|ed|ing)?\s+(?:on|off)|drop(?:s|ped|ping)?|"
    r"cancel(?:s|ed|led|ing|ling)?|switch(?:es|ed|ing)?|discontinu(?:e|es|ed|ing)|sunset(?:s|ting)?|"
    r"optimiz(?:e|es|ed|ing)|improv(?:e|es|ed|ing)|refactor(?:s|ed|ing)?|renam(?:e|es|ed|ing)|"
    r"mov(?:e|es|ed|ing)|merg(?:e|es|ed|ing)|split(?:s|ting)?|migrat(?:e|es|ed|ing)"
)
CHANGE = re.compile(rf"{_CN_CHANGE}|{_ASCII_L}(?:{_EN_CHANGE}){_ASCII_R}", re.I)
DURABLE = {
    "adr": rf"架构决策|技术选型|决策记录|{_ASCII_L}adr{_ASCII_R}",
    "context": r"兼容策略|兼容要求|业务边界|长期约束",
    "architecture": r"模块边界|组件职责|数据流|架构设计",
    "scenario": r"边界场景|关键场景|异常场景|复现场景",
    "spec": r"功能规格|验收标准|业务规则|接口契约|保留期(?:限)?|留存时长|有效期|过期时间|速率限制|配额|"
            r"默认值|重试次数|超时策略|权限规则|计费规则|"
            rf"{_ASCII_L}(?:retentions?|quotas?|rate limits?|expirations?|retr(?:y|ies)|timeouts?|attempts?){_ASCII_R}",
    "glossary": rf"领域术语|术语定义|{_ASCII_L}glossary{_ASCII_R}",
    "runbook": rf"部署流程|回滚流程|操作手册|发布流程|{_ASCII_L}runbook{_ASCII_R}",
}


DIRECTORY_LIMIT = 4096
_CN_NUM_STEP = (r"设为|改为|调整为|变更为|改成|变为|变成|转为|调整到|调整至|调到|调至|改到|改至|调成|"
                r"设置为|设置成|设置到|设置至|设成|设到|设至|变至|变更至|转至")
_NUMBER = r"(?:\d{1,3}(?:[,，]\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
# A concrete before/after constraint is useful even without a named document type.
POLICY_CHANGE = re.compile(
    r"(?:从|由)[^，。；\n]{1,40}(?:改为|调整为|变更为|改成|变为|变成|转为|调整到|调整至|调到|调至|改到|改至|"
    r"调成|设为|设成|设到|设至|设置[为到成至])|"
    r"(?:默认|上限|下限|至少|最多|不得超过)[^，。；\n]{0,16}"
    r"(?:设为|改为|调整为|变更为|调整到|调整至|调到|调至|改到|改至|调成|设置[为到成至])|"
    rf"{_ASCII_L}from\s+{_NUMBER}(?:[a-z%]+|\s+[a-z][a-z_-]*){{0,3}}?\s+to\s+{_NUMBER}", re.I)
NUMBER = re.compile(_NUMBER)
# Change verbs win over qualifier-only phrases, which win over bare 为/到, because the latter may
# introduce a count phrase earlier in the clause.
_NUMERIC_STEP = re.compile(
    rf"(?:(?:从|由)\s*{_NUMBER}[^\d，。；\n]{{0,8}}?(?:{_CN_NUM_STEP})"
    rf"|\bfrom\s+{_NUMBER}(?:[a-z%]+|\s+[a-z][a-z_-]*){{0,3}}?\s+to"
    rf"|(?:{_CN_NUM_STEP})"
    rf"|(?<!according )(?<!due )(?<!next )(?<!related )(?<!prior )(?<!subject )(?<!close )"
    rf"(?<!compared )(?<!similar )(?<!in addition )(?<!as opposed )(?<!in response )(?<!thanks )\bto\b)"
    rf"\s*(?:{_NUM_QUAL}\s+)?({_NUMBER})", re.I)
_NUMERIC_QUAL = re.compile(rf"\b(?:{_NUM_QUAL})\s+({_NUMBER})", re.I)
_NUMERIC_BARE = re.compile(
    rf"(?:(?<![因作行认称视以])为|(?<![遇收达迟等找看听觉得想感受])到|(?<!甚)至)"
    rf"\s*(?:{_NUM_QUAL}\s+)?({_NUMBER})", re.I)
_COUNT_AFTER = re.compile(
    r"^\s*(?:(?:小时|分钟|个|名|位|人|台|套|次|天|条|份|项|种|张|页|秒|年|月|周|岁|元|块|件|篇|行|字)"
    r"|(?:users?|retries|attempts?|days?|hours?|minutes?|seconds?|items?|times?|requests?|entries?|rows?|pages?)\b)",
    re.I)
_COUNT_TAIL = re.compile(
    r"^\s*(?:(?:小时|分钟|个|名|位|人|台|套|次|天|条|份|项|种|张|页|秒|年|月|周|岁|元|块|件|篇|行|字)"
    r"(?:用户|名额|重试|请求|记录|条目|数据|任务|文件|接口|规则|人|天|小时|分钟|秒|次)?"
    r"|(?:users?|retries|attempts?|days?|hours?|minutes?|seconds?|items?|times?|requests?|entries?|rows?|pages?|records?)\b"
    rf"|(?:ms|s|secs?|mins?|hrs?|kb|mb|gb|tb|px|em|rem|hz|khz|mhz|rps|qps|fps){_ASCII_R}"
    r"|%(?![a-z0-9_]))",
    re.I)
_COUNT_AFTER_AT = re.compile(_COUNT_AFTER.pattern[1:], _COUNT_AFTER.flags)
SKIP_DIRS = {".git", ".doc-forest", "__pycache__", ".venv", "node_modules"}


def _numeric_change(clause: str):
    match = _NUMERIC_STEP.search(clause)
    if match:
        return match
    for pattern in (_NUMERIC_QUAL, _NUMERIC_BARE):
        for match in pattern.finditer(clause):
            if not _COUNT_AFTER.match(clause[match.end():]):
                return match
    return None


# JSON-stable marker. None is reserved for a confirmed missing path.
_UNKNOWN_STAMP = "unavailable"


def _source_stamps(root: Path, paths) -> tuple[dict, bool]:
    """Stat exact links and fingerprint only explicitly linked subtrees, never file contents."""
    root = root.resolve()
    stamps, parents, listing = {}, {}, {}
    remaining = DIRECTORY_LIMIT
    incomplete = False
    unknown_spelling = False
    fold: bool | None = None

    def spelling(name: str) -> str | None:
        # A case-only rename keeps inode, size and mtime, so record the on-disk spelling.
        nonlocal unknown_spelling, fold
        if fold is None:
            fold = _case_insensitive(str(root))
        if not fold:
            return name
        current, parts = root, []
        for part in name.split("/"):
            names = listing.get(current)
            if names is None:
                try:
                    entries = os.listdir(current)
                except OSError:
                    unknown_spelling = True
                    return None
                names = listing[current] = (set(entries), {})
                for entry in entries:
                    # Exact names win; normalization only bridges NFD/NFC spellings on disk.
                    names[1].setdefault(_fold(entry, True), entry)
            exact, folded = names
            actual = part if part in exact else folded.get(_fold(part, True))
            if actual is None:
                unknown_spelling = True
                return None
            parts.append(actual)
            current = current / actual
        return "/".join(parts)

    for name in sorted(paths):
        path = root / name
        stamps[name] = _UNKNOWN_STAMP
        try:
            if path.parent not in parents:
                parents[path.parent] = path.parent.resolve() == path.parent
            if not parents[path.parent]:
                incomplete = True
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                stamps[name] = None
                continue
            if stat.S_ISLNK(info.st_mode):
                incomplete = True
                continue
            if stat.S_ISREG(info.st_mode):
                stamps[name] = [info.st_mtime_ns, info.st_size, info.st_ino, spelling(name)]
            elif stat.S_ISDIR(info.st_mode):
                stack, files = [path], []
                truncated = False
                while stack:
                    with os.scandir(stack.pop()) as children:
                        for child in children:
                            if not remaining:
                                incomplete = True
                                truncated = True
                                stack.clear()
                                break
                            remaining -= 1
                            if child.is_dir(follow_symlinks=False) and child.name not in SKIP_DIRS:
                                stack.append(child.path)
                                files.append((child.path,))
                            elif child.is_file(follow_symlinks=False):
                                meta = child.stat(follow_symlinks=False)
                                files.append((child.path, meta.st_mtime_ns, meta.st_size, meta.st_ino))
                if not truncated:
                    stamps[name] = [hashlib.sha256(repr(sorted(files)).encode()).hexdigest(), spelling(name)]
            else:
                incomplete = True
        except (OSError, RuntimeError):
            incomplete = True
    if unknown_spelling:
        incomplete = True
    return stamps, incomplete


def review_baseline(root: Path) -> str:
    catalog = index(root)
    live = catalog.rows.keys() - catalog.replaced.keys()
    entries = {key: (row["revision"], row["title"].casefold(), row.get("related_paths", []))
               for key, row in catalog.rows.items() if key in live}
    # Reference entries stay out of change detection but are fenced for claimed edits.
    references = sorted(key for key in entries if key in catalog.references)
    paths = {path for key, (_, _, links) in entries.items() if key not in catalog.references for path in links}
    stamps, incomplete = _source_stamps(root, paths)
    return json.dumps({"entries": entries, "paths": stamps, "references": references, "incomplete": incomplete},
                      ensure_ascii=False, separators=(",", ":"))


_EN_CONNECTOR = rf"{_ASCII_L}(?:but|and|while|then|however|yet|instead|rather|though){_ASCII_R}"
_CN_CONNECTOR = (
    r"但是|不过|只是|而是|而且|然而|并且|同时(?![代期性])|(?:并行|并发)(?=\s*(?:{0}))|"
    r"(?<!合)并(?![入列存非不集行]|发(?!布))|(?<![并而尚况])且(?![慢])|"
    r"(?<![归偿])还(?![原款清])|(?<![然以反进因故])而(?![且])|(?<!不)但(?![凡])|"
    r"(?:都|也|仍|均)(?=(?:要|会|将|能|可|应|该|需|必须|继续|再|是|有|把|对|给|\s|$|(?:{0})))|"
    rf"(?:只需要|仅仅|只需|仅需|只须|仅须|只|仅)(?=\s*(?:{_CN_CHANGE}))"
).format(_CN_CHANGE)
# Inside an object or passive phrase, 同时/一并/只+动词 are adverbs rather than clause boundaries.
_OBJECT_CONNECTOR = (
    r"而且|然而|并且|(?<!合)(?<!一)并(?![入列存非不集行]|发(?!布))|(?<![并而尚况])且(?![慢])|"
    r"(?<![归偿])还(?![原款清])|(?<![然以反进因故])而(?![且])|(?<!不)但(?![凡])"
)
_BOUNDARY = re.compile(rf"(?:{_CN_CONNECTOR}|{_EN_CONNECTOR}|[)）])", re.I)
_TRAILING = re.compile(rf"(?:{_CN_CONNECTOR}|{_EN_CONNECTOR}|[)）])\s*$", re.I)
_PASSIVE_OBJECT = (
    rf"(?:(?!(?:{_OBJECT_CONNECTOR})|时|后|前|就|情况下|的话|同时)[^，。；,!\n]){{1,20}}?被\s*"
)

_EN_NEG_GAP = (
    r"(?:(?!(?:but|and|while|then|however|yet|instead|rather|though|forget|forgetting|forgot|skip|skipping|skipped|"
    r"omit|omitting|omitted|fail|failing|failed|miss|missing|missed|hesitate|hesitating|only|just)\b)"
    r"[a-z][a-z0-9_-]*\s+){0,4}?"
)
_EN_PASSIVE = r"(?:(?:be|been|being|is|are|was|were|get|gets|got|getting|becoming)\s+)?"

NEGATED = re.compile(
    r"(?:无需|无须|不需要|不要|不必|不用|不能|不会|不应|不得(?!不)|不可|无法|禁止|严禁|请勿|勿"
    r"|没有|没|未曾?|未|避免|不予|防止|杜绝|拒绝|切忌|无意|毋须|无(?!论|奈|妨|线|需|须)"
    r"|(?<![得能要会可])不(?!得|仅|但|只)"
    r"|(?<![特分区类级个识告辨])别(?!忘))"
    r"(?:(?:再次|再|重新|需要|需|有|继续|被|直接|立即|马上|立刻|尽快|随意|擅自|手动|自动|同时|一并|并行|并发|只|仅"
    r"|打算|准备|计划|完成|能|建议|推荐|宜|包含|主张|倾向|必要|须|许|准|允许|同意|支持|加以)\s*)*"
    rf"(?:(?:(?:针对|对|将|把)(?:(?!{_OBJECT_CONNECTOR})[^，。；,!\n]){{1,20}})"
    rf"|(?:(?:在|于|用|以|为了|发现|涉及)(?:(?!{_OBJECT_CONNECTOR}|{_CN_CHANGE})[^，。；,!\n]){{0,20}})"
    rf"|(?:(?:通过)(?:(?!{_OBJECT_CONNECTOR}|{_CN_CHANGE}|时|后|前|就|情况下|的话|同时)[^，。；,!\n]){{0,20}}"
    rf"(?!时|后|前|就|情况下|的话|同时)))?"
    rf"(?:{_PASSIVE_OBJECT})?(?:再次|再|重新|作出|做出|作|做|进行|需要|直接|立即|马上|立刻|同时|一并|并行|并发|只|仅)?"
    r"\s*(?:任何)?\s*"
    rf"(?:{_CN_CHANGE}|{_ASCII_L}(?:{_EN_CHANGE}){_ASCII_R})"
    r"|是否|拟议|待确认"
    r"|\b(?:without\s+(?:(?:any|a|an|the|need(?:s|ed|ing)?|having|being|able|to|be|been|get|gets|got|"
    r"getting|going)\s+)*(?:to\s+)?"
    + rf"(?:{_EN_CHANGE}){_ASCII_R}"
    r"|(?:(?:do|does|did|will|can|would|should|could|must|may|might|shall|is|are|was|were|has|have|had|need)\s+not"
    r"|isn't|aren't|wasn't|weren't|hasn't|haven't|hadn't|needn't|mustn't|shouldn't|couldn't|wouldn't"
    r"|cannot|can't|don't|doesn't|didn't|won't|shan't|nothing|none|nobody|neither|no|not|never|avoid(?:s|ed|ing)?)"
    r"\s+(?:any\s+)?"
    + _EN_NEG_GAP
    + _EN_PASSIVE
    + rf"(?:(?:{_EN_CHANGE}){_ASCII_R}|(?:{_CN_CHANGE})))", re.I)

_SPLIT = re.compile(
    r"([。；;！!：\n]|\.(?=\s|$)|(?<!\d)[，,]|[，,](?!\d)|？|[?](?=\s|$|[^\x00-\x7f])|(?<=[\u4e00-\u9fff])[?])")
_URL_PATH_CHARS = r"A-Za-z0-9._~:/\[\]@!$&'()*+,;=%-"
_URL_BODY_LOOKAHEAD = r"A-Za-z0-9._~:/?#\[\]@!$&'()*+,\u4e00-\u9fff;=%-"
_URL_QUERY_CHARS = r"A-Za-z0-9._~/?#\[\]@!$&'*+;=%-"
_URL_NESTED_PARENS = (
    rf"(?:\([{_URL_QUERY_CHARS[:-1]}\u4e00-\u9fff-]*\)"
    rf"|（[{_URL_QUERY_CHARS[:-1]}\u4e00-\u9fff：-]*）)"
)
_URL_HEAD_RE = re.compile(r"(?:https?://|www\.)", re.I)
_URL_BODY_RUN = re.compile(rf"[{_URL_BODY_LOOKAHEAD}]+")
_URL_PATH_RUN = re.compile(rf"[{_URL_PATH_CHARS}]*")
_URL_PATH_RUN_CJK = re.compile(rf"(?:[{_URL_PATH_CHARS}]|[\u4e00-\u9fff])*")
_URL_FRAGMENT_RE = re.compile(rf"#(?:[{_URL_QUERY_CHARS}]|[\u4e00-\u9fff]|{_URL_NESTED_PARENS})*")
_URL_QUERY_RE = re.compile(
    rf"\?(?:[{_URL_QUERY_CHARS}]|[\u4e00-\u9fff]|:(?=//|\d)|：(?=\d)|{_URL_NESTED_PARENS})*")
_URL_TRAILING = ".,;:!"


def _split_url(token: str) -> tuple[str, str]:
    trimmed = token.rstrip(_URL_TRAILING)
    opens, closes = trimmed.count("("), trimmed.count(")")
    while trimmed.endswith(")") and closes > opens:
        trimmed = trimmed[:-1].rstrip(_URL_TRAILING)
        closes -= 1
    return trimmed, token[len(trimmed):]


def _trim_parens(text: str) -> str:
    opens, closes = text.count("（"), text.count("）")
    while text[:1] == "（" and opens > closes:
        text = text[1:].lstrip()
        opens -= 1
    opens, closes = text.count("("), text.count(")")
    while text[:1] == "(" and opens > closes:
        text = text[1:].lstrip()
        opens -= 1
    opens, closes = text.count("）"), text.count("（")
    while text[-1:] == "）" and opens > closes:
        text = text[:-1].rstrip()
        opens -= 1
    opens, closes = text.count(")"), text.count("(")
    while text[-1:] == ")" and opens > closes:
        text = text[:-1].rstrip()
        opens -= 1
    return text


def _url_query_ahead(text: str) -> bytearray:
    """Mark positions whose contiguous URL body run reaches a ? or # (one linear pass)."""
    marked = bytearray(len(text) + 1)
    for run in _URL_BODY_RUN.finditer(text):
        chunk = run.group(0)
        if "?" in chunk or "#" in chunk:
            marked[run.start():run.end()] = b"\x01" * len(chunk)
    return marked


def _url_token_end(text: str, start: int, marked: bytearray) -> int:
    end = _URL_HEAD_RE.match(text, start).end()
    path = _URL_PATH_RUN_CJK if marked[end] else _URL_PATH_RUN
    end = path.match(text, end).end()
    fragment = _URL_FRAGMENT_RE.match(text, end)
    if fragment:
        end = fragment.end()
    query = _URL_QUERY_RE.match(text, end)
    if query:
        end = query.end()
    return end


def _replace_urls(text: str, replace) -> str:
    marked = _url_query_ahead(text)
    out = []
    pos = 0
    search = 0
    while True:
        head = _URL_HEAD_RE.search(text, search)
        if not head:
            break
        start = head.start()
        end = _url_token_end(text, start, marked)
        out.append(text[pos:start])
        out.append(replace(text[start:end]))
        pos = end
        search = end
    out.append(text[pos:])
    return "".join(out)


def _mask_urls(text: str) -> str:
    return _replace_urls(text, lambda token: " " + _split_url(token)[1])


_CONTRACTION_RULES = (
    (re.compile(r"\bcan't\b", re.I), "can not"),
    (re.compile(r"\bwon't\b", re.I), "will not"),
    (re.compile(r"\bshan't\b", re.I), "shall not"),
    (re.compile(r"\b(do|does|did|is|are|was|were|has|have|had|could|would|should|must|might|need)n't\b", re.I),
     lambda m: m.group(1) + " not"),
    (re.compile(r"\b(it|that|there|he|she|what|who|where|when|how|this)'s\b", re.I), lambda m: m.group(1) + " is"),
    (re.compile(r"\b(we|they|you)'re\b", re.I), lambda m: m.group(1) + " are"),
    (re.compile(r"\b(i)'m\b", re.I), lambda m: m.group(1) + " am"),
    (re.compile(r"\b(i|we|you|they|he|she|it)'ve\b", re.I), lambda m: m.group(1) + " have"),
    (re.compile(r"\b(i|we|you|they|he|she|it)'ll\b", re.I), lambda m: m.group(1) + " will"),
    (re.compile(r"\b(i|we|you|they|he|she|it)'d\b", re.I), lambda m: m.group(1) + " would"),
)


def _expand_contractions(text: str) -> str:
    for pattern, replacement in _CONTRACTION_RULES:
        text = pattern.sub(replacement, text)
    return text


def _affirmed(text: str) -> list[str]:
    text = text.replace("\x00", "\ufffd").replace("\u2019", "'").replace("\u2018", "'")
    parts = []
    urls = []

    def hold(token: str) -> str:
        token, trailing = _split_url(token)
        urls.append(token)
        return f"\x00{len(urls) - 1}\x00" + trailing

    # Mask URLs before expanding contractions so apostrophes inside links stay intact.
    pieces = _SPLIT.split(_expand_contractions(_replace_urls(text, hold)))
    for i in range(0, len(pieces), 2):
        delimiter = pieces[i + 1] if i + 1 < len(pieces) else ""
        piece = pieces[i]
        if delimiter == "?":
            words = piece.split()
            if words and re.search(r"\x00\d+\x00$", words[-1]):
                # The question mark follows a masked URL; keep it as URL punctuation.
                piece += delimiter
                delimiter = ""
        if delimiter in ("?", "？"):
            continue
        cleaned = piece.strip()
        while (match := NEGATED.search(cleaned)) is not None:
            rest = cleaned[match.end():]
            boundary = _BOUNDARY.search(rest)
            tail = rest[boundary.end():].strip() if boundary else ""
            head = cleaned[:match.start()].strip()
            cleaned = f"{head} {tail}".strip() if head and tail else (head or tail)
            cleaned = _TRAILING.sub("", cleaned).strip()
        cleaned = re.sub(r"^(?:无论|不管|不论|任凭)\s*", "", cleaned)
        cleaned = re.sub(rf"^(?:instead|rather|though){_ASCII_R}\s*", "", cleaned, flags=re.I)
        cleaned = _trim_parens(cleaned).strip()
        if cleaned:
            parts.append(re.sub(r"\x00(\d+)\x00",
                                lambda m: urls[int(m.group(1))]
                                if int(m.group(1)) < len(urls) else m.group(0), cleaned))
    return parts


_CN_MODAL = (r"还需要|只需要|应当|应该|必须|需要|已经|还需(?!要)|仍需|只需(?!要)|仅需|只须|仅须|"
             r"将要|将会|须|需(?!要)|应(?!当|该)|要|将(?!要|会)|会")
_CN_MODAL_TOKEN = re.compile(rf"(?:{_CN_MODAL})\s*")
_CN_CHANGE_HEAD = re.compile(rf"(?:被\s*)?(?:{_CN_CHANGE})")


def _strip_cn_modals(clause: str) -> str:
    """Blank modal runs directly before a change verb in one linear pass (no regex backtracking)."""
    out = []
    pos = 0
    length = len(clause)
    while pos < length:
        match = _CN_MODAL_TOKEN.match(clause, pos)
        if match is None:
            out.append(clause[pos])
            pos += 1
            continue
        end = match.end()
        while (following := _CN_MODAL_TOKEN.match(clause, end)) is not None and following.end() > end:
            end = following.end()
        if _CN_CHANGE_HEAD.match(clause, end):
            out.append(" ")
        else:
            out.append(clause[pos:end])
        pos = end
    return "".join(out)
_EN_AUX = (r"should|must|shall|may|might|will|would|can|could|already|be|is|are|was|were|been|being|"
           r"have|has|had|do|does|did|need|needs|needed|required|going|to")
_EN_OPENER = (r"please|ensure|make|sure|confirm|verify|that|after|before|when|if|once|we|you|they|he|she|it|the|"
              r"team|teams|this|that|while|a|an")


_DURABLE_GAP = "\u2063"


def _policy_subjects(clause: str, kind: str, pattern: str):
    # Modals next to the change verb are grammar, not part of the rule subject.
    clause = _strip_cn_modals(clause)
    clause = re.sub(
        rf"{_ASCII_L}(?:(?:{_EN_AUX}|{_EN_OPENER})\s+){1,8}(?=(?:{_EN_CHANGE}){_ASCII_R})", " ", clause, flags=re.I)
    subject = CHANGE.sub(" ", clause)
    # Isolate durable keywords first so temporal/conditional prefixes see a real boundary.
    # An invisible separator splits terms without creating a whitespace boundary that
    # modal/connector stripping would mistake for the start of a new phrase.
    gap = _DURABLE_GAP
    if kind == "spec":
        # Keep a concrete rule separate from its subject, e.g. 事件 + 保留期.
        subject = re.sub(r"功能规格|验收标准|业务规则|接口契约", " ", subject)
        subject = re.sub(pattern, lambda m: gap + m[0].replace("保留期限", "保留期") + gap, subject, flags=re.I)
        subject = re.sub(r"[从由](?=\s*\d)", " ", subject)
    else:
        subject = re.sub(pattern, " ", subject, flags=re.I)
    subject = subject.strip()
    # Leading temporal/conditional clauses, time adverbs and agent roles describe when/who, not the subject.
    boundary = r"(?=[\s" + gap + r"]|把|将|对(?![话象称应接方比])|给(?![出定予])|针对|关于)"
    subject = re.sub(
        r"^(?:\s*(?:在|当|如果|若|要是|一旦|每逢)?[^\s，。；" + gap + r"]{1,16}?"
        r"(?:的时候|情况下|的话|之后|以前|(?<!同|暂|实|随|及|临|平|定|届)时|"
        r"(?<!之|随|稍|最|以|然|落|今|明|前)后|(?<!之|目|当|提|事|此|以|生)前|(?<!规)则))" + boundary,
        " ", subject)
    subject = re.sub(r"^(?:\s*(?:在|于)[^\s，。；" + gap + r"]{1,16}?)" + boundary, " ", subject)
    subject = re.sub(r"^(?:\s*(?:今天|明天|现在|目前|稍后|尽快|上线前|发版后)\s*)+", "", subject)
    subject = re.sub(
        r"^(?:\s*(?:定时任务|系统|程序|服务|平台|用户|管理员|后台|前端|客户端|脚本|任务)"
        r"(?:\s*(?:自动|手动|手工|定时|立即|马上|立刻|尽快|稍后))?)"
        r"(?=\s*(?:把|将|对(?![话象称应接方比])|给(?![出定予])|\s|$))", " ", subject)
    # Strip leading discourse connectors unconditionally; other prefixes need a context lookahead
    # so attached real words such as 同时配额 or 统一配额 keep their original boundaries.
    subject = re.sub(
        r"^(?:\s*(?:而且|然而|而是|并且|但是|不过|只是|不仅|不但|不只|仅仅|无论|不管|不论|任凭|"
        r"(?:我们|咱们|你们|我|你)的?))+", "", subject)
    connectors = (
        r"(?:但是|不过|只是|而是|同时|一并|(?<!合)(?<!一)并(?![入列存非不集行]|发(?!布))|"
        r"(?<![并而尚况])且(?![慢])|(?<![然以反进因故])而(?![且])|(?<!不)但(?![凡]))"
    )
    auxiliary = r"(?:\s*(?:需要|要|必须|应|可|继续|再|发布))+"
    context = (
        r"(?=\s|把|将|对(?![话象称应接方比])|给(?![出定予])|针对|关于|请|帮|麻烦|统一|按要求|按需|"
        r"同时|而且|然而|并且|但是|不过|只是|而是|一并|并行|并发|并|且|还|而|但|需要|要|必须|应当|应该|应|可|继续|再|发布|"
        r"已经|已|须|需|还需|仍需|也要|也可|另外|随后|然后|之后|$)"
    )
    modals = (r"(?:应当|应该|应|须|需|必须|需要|已经|已|还需|仍需|也要|也可|还要|另外|随后|然后|之后|"
              r"只需|仅需|只须|仅须|只|仅|仅仅|不仅|不但|不只|要|并行|并发|自动|手动|手工|定时|立即|马上|立刻|尽快|稍后)"
              + context)
    subject = re.sub(
        r"^(?:\s*(?:"
        r"请帮我(?:把|将)?|请确保|请确认|确保|请将|请把|请先|帮我|帮忙|麻烦(?:您|你)?(?:把|将)?|"
        r"把|将|对(?![话象称应接方比])|给(?![出定予])|针对|关于|"
        r"(?:统一|按要求|按需)" + context + r"|"
        r"(?<![归偿])还(?![原款清])|"
        + modals + r"|" + connectors + auxiliary + r"|" + connectors + context +
        r"))+", "", subject)
    subject = re.sub(
        rf"^(?:\s*{_ASCII_L}(?:{_EN_AUX}|{_EN_OPENER}|but|and|then|however|yet|also|still|instead|rather|though){_ASCII_R}(?=\s))+",
        "", subject, flags=re.I)
    # Trailing agent or prepositional modifiers do not name the rule subject.
    subject = re.sub(r"\s+(?:by|for|in|on|at|with|from)\s+(?:[A-Za-z][A-Za-z_-]*\s*){1,3}$", " ", subject, flags=re.I)
    subject = re.sub(
        r"\s+(?:according|due|related|next|prior|subject|close|compared|similar|in addition|as opposed|"
        r"in response|thanks)\s+to\b.*$", " ", subject, flags=re.I)
    subject = re.sub(
        r"\bwithout(?:\s+(?:any|a|an|the))?(?:\s+[A-Za-z][A-Za-z0-9_-]*){1,4}", " ", subject, flags=re.I)
    # Modals that followed the subject stay behind after the change verb is blanked.
    subject = re.sub(r"(?:应当|应该|必须|需要|已经|还需|仍需|只需|仅需)(?=\s|$|把|将)", " ", subject)
    subject = re.sub(
        rf"{_ASCII_L}(?:{_EN_AUX}){_ASCII_R}", " ", subject, flags=re.I)
    subject = re.sub(r"所有|全部|每个|各个|任一|某些|一切|任意", " ", subject)
    subject = re.sub(r"(?<=[\u4e00-\u9fff])(?<![目有别似])的[\s" + gap + r"]*(?=[\u4e00-\u9fffA-Za-z0-9_])", " ", subject)
    if kind == "adr":
        subject = re.sub(r"(?:[一二两三四五六七八九十]|\d+)项\s*$", "", subject)
        parts = re.split(r"、|和|以及", subject)
        if len(parts) > 1 and all(_terms(part) for part in parts):
            return [(part, part.strip()) for part in parts]
    return [(subject, clause)]


_COORD_CN = re.compile(
    r"(?:(?<!合)(?<!一)并(?![入列存非不集行]|发(?!布))|以及|同时(?![代期性])|(?<![并而尚况])且(?![慢]))")
_COORD_EN = re.compile(rf"{_ASCII_L}and{_ASCII_R}", re.I)


def _split_coordinated(clause: str) -> list[str]:
    """Split coordinated clauses when the right side introduces its own change or numeric step."""
    last_change = -1
    for pattern in (CHANGE, POLICY_CHANGE):
        for match in pattern.finditer(clause):
            last_change = max(last_change, match.start())
    last_numeric = -1
    for match in _NUMERIC_STEP.finditer(clause):
        last_numeric = max(last_numeric, match.start())
    for pattern in (_NUMERIC_QUAL, _NUMERIC_BARE):
        for match in pattern.finditer(clause):
            if not _COUNT_AFTER_AT.match(clause, match.end()):
                last_numeric = max(last_numeric, match.start())
    numbers = [match.start() for match in NUMBER.finditer(clause)]
    candidates = sorted([*_COORD_CN.finditer(clause), *_COORD_EN.finditer(clause)],
                        key=lambda item: item.start())
    parts = []
    start = pos = 0
    split = False
    for match in candidates:
        if match.start() < pos:
            continue
        if last_change >= match.end():
            valid = True
        elif last_numeric >= match.end():
            index = bisect_left(numbers, start)
            valid = index < len(numbers) and numbers[index] < match.start()
        else:
            valid = False
        if not valid:
            continue
        head = clause[start:match.start()].strip()
        if head:
            parts.append(head)
        split = True
        start = pos = match.end()
    if not split:
        return [clause]
    tail = clause[start:].strip()
    if tail:
        parts.append(tail)
    return parts


_PAIRED_TAIL = re.compile(
    rf"(?:\s*(?:、|和|与|及|,|\band\b)\s*(?:{_NUM_QUAL}\s+)?{_NUMBER})+\s*(?:(?:分别|各自|respectively)\s*)?$",
    re.I)
_PAIRED_SPLIT = re.compile(r"\s+and\s+|、|和|与|及", re.I)


def _paired_changes(clause: str) -> list[str]:
    """Pair coordinated subjects with coordinated targets, e.g. A和B分别改为 20 和 30."""
    numeric = _numeric_change(clause)
    if numeric is None:
        return [clause]
    tail = _PAIRED_TAIL.match(clause, numeric.end())
    if not tail or tail.end() != len(clause):
        return [clause]
    numbers = [numeric.group(1), *(match.group(0) for match in NUMBER.finditer(clause, numeric.end(), tail.end()))]
    head = re.sub(r"^(?:分别|各自)\s*", "", clause[:numeric.start()].strip())
    head = re.sub(r"\s*(?:分别|各自)\s*$", "", head).strip()
    parts = [part.strip() for part in _PAIRED_SPLIT.split(head)]
    if len(parts) < 2 or len(parts) != len(numbers) or any(not part for part in parts):
        return [clause]
    prefix = ""
    change = CHANGE.search(parts[0])
    if change is not None:
        # Keep the leading change verb for every paired subject, e.g. Change A and B to 20 and 30.
        prefix = parts[0][:change.end()] + " "
        parts[0] = parts[0][change.end():].strip()
    base = numeric.group(0)
    start, end = numeric.start(1) - numeric.start(), numeric.end(1) - numeric.start()
    return [f"{prefix}{part} {base[:start]}{number}{base[end:]}".strip()
            for part, number in zip(parts, numbers)]


def _policy_signals(clauses: list[str]) -> dict:
    signals = defaultdict(dict)
    expanded = []
    for raw in clauses:
        masked = re.sub(r"(?<=\d)，(?=\d{3})", ",", _mask_urls(raw))
        masked = re.sub(r"[ \t]+", " ", masked)
        for part in _split_coordinated(masked):
            expanded.extend(_paired_changes(part))
    for clause in expanded:
        clause = _strip_cn_modals(clause)
        clause = re.sub(
            rf"{_ASCII_L}(?:(?:{_EN_AUX}|{_EN_OPENER})\s+){1,8}(?=(?:{_EN_CHANGE}){_ASCII_R})", " ", clause, flags=re.I)
        numeric_match = _numeric_change(clause)
        policy = POLICY_CHANGE.search(clause)
        if not (CHANGE.search(clause) or policy):
            continue
        matched = [(kind, pattern) for kind, pattern in DURABLE.items() if re.search(pattern, clause, re.I)]
        if not matched and policy:
            matched = [("spec", DURABLE["spec"])]
        for kind, pattern in matched:
            numeric = numeric_match if kind == "spec" else None
            if numeric:
                topic = (clause[:numeric.start()] + " "
                         + _COUNT_TAIL.sub("", clause[numeric.end():], count=1))
            else:
                topic = clause
            target = numeric[1].replace(",", "").replace("，", "") if numeric else ""
            subjects = _policy_subjects(topic, kind, pattern)
            multi = len(subjects) > 1
            for subject, label in subjects:
                terms = tuple(sorted(
                    term for term in
                    ({_singular(word) for word in _terms(GENERIC.sub(" ", subject))}
                     - _STOP_TERMS) - ENGLISH_FILLER
                    if not term.isdigit()))
                # Only spec subjects and split topics are specific enough to match on the subject;
                # other kinds keep the clause so generic subjects do not match unrelated entries.
                text = subject if _terms(subject) and (kind == "spec" or multi) else clause
                signals[kind].setdefault((terms, target), ((clause if numeric else label)[:80], text))
    return signals


def _stamp_changed(before, current) -> bool:
    """Compare stamps; an unreadable spelling (None) is ignored rather than treated as a rename."""
    if before == _UNKNOWN_STAMP or current == _UNKNOWN_STAMP:
        return False
    if isinstance(before, list) and isinstance(current, list) and len(before) == len(current):
        if len(before) == 4 and (before[3] is None or current[3] is None):
            return before[:3] != current[:3]
        if len(before) == 2 and (before[1] is None or current[1] is None):
            return before[0] != current[0]
    return before != current


def _changed_links(root: Path, catalog: Index, before: dict, changed_paths: list[str] | None,
                   stamps: dict | None = None, partial: bool = False):
    warning = ""
    if changed_paths is None:
        if stamps is None:
            current, scan_partial = _source_stamps(root, before["paths"])
            if partial:
                warning = "knowledge_scan_partial: 完成时项目不可用，已在恢复后补扫，请核对期间的改动。"
            partial = scan_partial
        else:
            current = stamps
        changed = {p for p, stamp in before["paths"].items() if _stamp_changed(stamp, current.get(p))}
        if not warning and (partial or before.get("incomplete")):
            warning = "knowledge_scan_partial: 关联路径经过符号链接、目录超限或不可读，请核对本次改动路径。"
    else:
        normalized = {_changed_path(path) for path in changed_paths}
        changed = {p for p in normalized if ".doc-forest" not in p.casefold().split("/")}
    fold = catalog.fold
    # Use _in_scope so a changed directory also covers entries linked to files inside it.
    linked = {key for key, row in catalog.rows.items() if changed and row.get("related_paths")
              and _in_scope(row["related_paths"], changed, fold)}
    if changed:
        linked.update(key for key, (_, _, links) in before["entries"].items()
                      if links and _in_scope(links, changed, fold))
    return linked, changed, warning


def _matching_entries(catalog: Index, kind: str, terms, paths) -> set[str]:
    if terms:
        groups = sorted((catalog.singulars.get(_singular(term), set()) for term in terms), key=len)
        matches = set.intersection(*groups)
    else:
        # A kind alone is not evidence. Require a shared source scope, in either direction.
        matches = {key for key, row in catalog.rows.items()
                   if paths and row.get("related_paths")
                   and _in_scope(row["related_paths"], paths, catalog.fold)}
    matches.difference_update(catalog.references, catalog.replaced)
    return {key for key in matches if catalog.rows[key]["kind"] == kind
            and _in_scope(catalog.rows[key].get("related_paths", []), paths, catalog.fold)}


def _in_scope(links, paths, fold: bool = False) -> bool:
    if not links or not paths:
        return True
    links = [_fold(link, fold) for link in links]
    return any(
        p == link or p.startswith(link + "/") or link.startswith(p + "/")
        for p in (_fold(path, fold) for path in paths) for link in links
    )


def _normal_terms(text: str) -> set[str]:
    """Topic terms with English plurals folded so titles and task text compare alike."""
    return {_singular(term) for term in _terms(text)}


def _review_topics(catalog: Index, linked: set, terms: set, revisions: dict):
    topics = defaultdict(set)
    updated = defaultdict(list)
    for key in linked:
        row = catalog.rows[key]
        label = _normal_terms(row["title"])
        for path in row.get("related_paths", []):
            path = _fold(path, catalog.fold)
            if label & terms:
                topics[path].update(label - terms)
            if revisions.get(key) != row["revision"]:
                updated[path].append(label | _normal_terms(row["content"]))
    return topics, updated


def _same_topic(row: dict, updated: dict, fold: bool = False) -> bool:
    label = _normal_terms(row["title"])
    if not label:
        return False
    body = _normal_terms(row["content"])
    return any(label <= words or (label & words and len(body & words) >= 3)
               for path in row.get("related_paths", []) for words in updated.get(_fold(path, fold), ()))


def _track_policies(catalog: Index, signals: dict, paths: set, versions: dict, pending: dict):
    """Attach concrete targets to known IDs and retain separate checks for new subjects."""
    targets = defaultdict(list)
    for kind, subjects in signals.items():
        checks = {}
        for i, ((words, target), (label, text)) in enumerate(subjects.items(), 1):
            existing = _matching_entries(catalog, kind, words, paths).intersection(pending)
            if not existing:
                existing = {
                    key for key in pending
                    if key in catalog.rows and catalog.rows[key]["kind"] == kind
                    and key not in catalog.references and key not in catalog.replaced
                    and _in_scope(catalog.rows[key].get("related_paths", []), paths, catalog.fold)
                    and _names_subject(catalog.rows[key]["title"], text)
                }
            if existing:
                for entry in existing:
                    if target and target not in targets[entry]:
                        targets[entry].append(target)
                continue
            key = kind if len(subjects) == 1 else f"{kind}#{i}"
            checks[key] = {"terms": words, "subject": label, "text": text, "target": target}
        if checks:
            pending[kind] = {
                "checks": checks, "paths": sorted(paths),
                "versions": {k: v for k, v in versions.items() if k.startswith(KINDS[kind] + "-")},
            }
    for entry, numbers in targets.items():
        pending[entry] = {"revision": versions.get(entry), "targets": numbers}


_CJK_SPACE = re.compile(r"(?<=[\u4e00-\u9fff])\s+|\s+(?=[\u4e00-\u9fff])")


def _compact_spaces(text: str) -> str:
    """Drop spaces next to CJK text so 中英混排 titles match with or without spaces."""
    return _CJK_SPACE.sub("", text)


def _label_matches(query: str, label: str) -> bool:
    query = _compact_spaces(query)
    label = _compact_spaces(label)
    if label not in query:
        return False
    left = r"(?<![a-z0-9_])" if re.match(r"[a-z0-9_]", label[0]) else ""
    right = r"(?![a-z0-9_])" if re.match(r"[a-z0-9_]", label[-1]) else ""
    return not (left or right) or bool(re.search(left + re.escape(label) + right, query))


def _mentions_label(query: str, label: str) -> bool:
    """Keep Chinese substring matches without matching prefixes of ASCII identifiers."""
    if len(label) < 2:
        return False
    if _label_matches(query, label):
        return True
    prefix, _, last = label.rpartition(" ")
    if not (last.isascii() and last.isalpha()):
        return False
    stem = _singular(last)
    forms = {_plural(stem)}
    if stem != last:
        forms.add(stem)
    return any(form != last and _label_matches(query, f"{prefix} {form}" if prefix else form)
               for form in forms)


def source_stamps(root: Path, paths) -> tuple[dict, bool]:
    return _source_stamps(root, paths)


def validate_changed_paths(paths) -> None:
    if isinstance(paths, str):
        paths = [paths]
    for path in paths:
        _changed_path(path)


def validate_baseline(before) -> None:
    """Reject a stored claim baseline whose shape is not entries, paths and optional references."""
    if (not isinstance(before, dict) or not isinstance(before.get("entries"), dict)
            or not isinstance(before.get("paths"), dict)
            or not isinstance(before.get("references", []), list)
            or any(not isinstance(ref, str) for ref in before.get("references", []))
            or any(not isinstance(key, str) or not isinstance(value, (str, list, type(None)))
                   for key, value in before["paths"].items())
            or any(not isinstance(entry, list) or len(entry) != 3
                   or not isinstance(entry[0], str) or not isinstance(entry[1], str)
                   or not isinstance(entry[2], list)
                   or any(not isinstance(link, str) for link in entry[2])
                   for entry in before["entries"].values())):
        raise ValueError("任务知识基线格式无效")


# Acceptance criteria often describe the resulting contract without a change verb.
# Only use these cues in requirements and edit titles, not in test output.
_BEHAVIOR = re.compile(
    r"(?:最多|最少|至多|至少|超过|不足|达到)\s*(?:展示|显示|保留|允许|输入|输出|截取)?\s*"
    r"[一二两三四五六七八九十百千万]+\s*(?:个|条|次|位|项|字节|字符|天|秒|分钟|小时)|"
    r"(?:最多|最少|至多|至少)\s*(?:展示|显示|保留|允许|输入|输出|截取|限制为)?\s*\d|"
    r"(?:满|超过|达到|不足|低于|高于|上限|下限|额外|[<>≤≥])\s*\d|"
    r"\d\s*(?:元|分|折|%|％|毫秒|秒|小时|天|字节)|"
    r"门槛|阈值|默认(?:为|值|启用|关闭)|返回(?!上一页|上一级)|抛出|仅允许|只允许|禁止访问|否则|免费|收费|免邮|另收|仍须|必须支付|"
    r"\b(?:returns?|raises?|rejects?|defaults? to|at least|at most|minimum|maximum|"
    r"threshold|otherwise|ship free|free shipping|costs?|must pay)\b|\b(?:above|below|over|under)\s+\d", re.I,
)
_SUPPORT_PATH = re.compile(
    r"(?:^|/)(?:(?:tests?|docs?|__tests__)(?:/|$)|test_[^/]+$)|"
    r"(?:[._](?:test|spec)\.[^/]+|\.md|\.rst)$", re.I,
)


def _support_file(path: str) -> bool:
    return bool(_SUPPORT_PATH.search(path) or re.search(r"(?:Test|Spec)s?\.[^./]+$", path))


def _contract(acceptance, headline, paths, changed_paths):
    if changed_paths is not None and not paths:
        return None
    sources = sorted(p for p in paths if not _support_file(p))
    if paths and not sources:
        return None
    # Only an explicit spec for this clause already has its own target.
    # A decision or runbook mentioned alongside it does not cover behavior.
    clauses = [piece for part in acceptance + headline for piece in _split_coordinated(_mask_urls(part))]
    behavior = [part for part in clauses if _BEHAVIOR.search(part) and "spec" not in _policy_signals([part])]
    if not behavior:
        return None
    text = " ".join(behavior)
    return {"terms": [], "target": "", "subject": text[:80], "text": text,
            "contract_paths": sources, "headline": " ".join(headline)}


def _contract_numbers(text):
    return {n.replace(",", "").replace("，", "") for n in NUMBER.findall(text)}


def _contract_matches(row, check, fold, *, check_numbers=True):
    if not _in_scope(row.get("related_paths", []), check["contract_paths"], fold):
        return False
    text = check["text"]
    numbers = _contract_numbers(text)
    if check_numbers and not numbers <= _numbers(row):
        return False
    # A file may implement multiple unrelated rules. Compare the actual
    # requirement to the title and body even for an exact file match.
    terms = _normal_terms(text) - ENGLISH_FILLER - _STOP_TERMS
    body = _normal_terms(row["title"] + " " + row["content"])
    shared = {word for word in terms & body if not word.isdigit()}
    # Without numeric anchors, two incidental words in a longer description
    # are too weak. A matching subject remains sufficient for terse rules.
    minimum = 3 if not numbers and len(terms) > 6 else 2
    return len(shared) >= minimum or _names_subject(row["title"], check["headline"].casefold())


def _verification_details(verification, contract, changed_paths, acceptance):
    # Normalize a zero-based prefix before clause splitting sees its argument comma.
    if contract:
        verification = re.sub(
            r"\b[A-Za-z_$][\w$]*(?:\.[\w$]+)*\.(?:slice|substring|substr)\(\s*0\s*,\s*(\d+)\s*\)",
            r"\1", verification,
        )
    details = []
    for part in _affirmed(verification):
        text = part
        if changed_paths and len(changed_paths) == 1 and text.startswith(changed_paths[0]):
            text = text.removeprefix(changed_paths[0]).strip()
            # A line number and a quoted diff are evidence for the same expression.
            diff = re.fullmatch(
                r"""第\s*\d+\s*行\s*[从由]\s*["'“].+?["'”]\s*改为\s*["'“](.+?)["'”]""", text)
            if diff and any(changed_paths[0] in clause and re.search(
                    r"(?<!\w)" + re.escape(diff[1]) + r"(?!\w)", clause.rpartition("改为")[2])
                    for clause in acceptance):
                continue
        match = re.fullmatch(
            r"(?:仅)?(?:将|把)?([\u4e00-\u9fff]*?)上限\s*(?:[从由]\s*\d+\s*)?(?:改为|调整为|设为)\s*(\d+)", text)
        if contract and match:
            subject, value = match.groups()
            # Only the actual bound counts, never an incidental exit code.
            bound = rf"(?:最多|至多|超过|上限)\s*(?:展示|显示|保留|允许|输入|输出|截取)?\s*{value}(?![\d.])"
            if any(subject in clause and re.search(bound, clause) for clause in acceptance if clause in contract["text"]):
                continue
        details.append(part)
    return details


def review_candidates(root: Path, catalog: Index, title: str, baseline: str, changed_paths: list[str] | None,
                      criteria: list[str], verification: str, *, stamps: dict | None = None,
                      partial: bool = False) -> tuple[dict, str]:
    acceptance = [part for text in criteria for part in _affirmed(text)]

    def review_details(contract):
        evidence = _verification_details(verification, contract, changed_paths, acceptance)
        return [part for part in acceptance + evidence
                if CHANGE.search(_mask_urls(part)) or POLICY_CHANGE.search(_mask_urls(part))
                or ID.search(part.casefold())]

    if isinstance(changed_paths, str):
        changed_paths = [changed_paths]
    if changed_paths is not None:
        validate_changed_paths(changed_paths)
    try:
        before = json.loads(baseline)
    except (ValueError, TypeError) as exc:
        raise ValueError("任务知识基线无法解析") from exc
    validate_baseline(before)
    cosmetic = COSMETIC.fullmatch(title.strip())
    if cosmetic and not review_details(None):
        return {}, ""
    unknown = bool(before.get("unknown") or "incomplete" not in before)
    touched, paths, warning = _changed_links(root, catalog, before, changed_paths, stamps, partial)
    headline = [] if cosmetic else _affirmed(title)
    contract = None if cosmetic else _contract(acceptance, headline, paths, changed_paths)
    clauses = headline + review_details(contract)
    signals = _policy_signals(clauses)
    query = " ".join(_mask_urls(clause) for clause in clauses).casefold()
    edits = bool(CHANGE.search(query) or signals or contract)
    versions = {key: entry[0] for key, entry in before["entries"].items()}
    if unknown:
        # Claimed while the forest was unreadable: compare against the state at completion.
        versions = {key: row["revision"] for key, row in catalog.rows.items()}
    references = set(before.get("references", ()))
    explicit = {m[0] for m in ID.finditer(query) if m[0] in catalog.rows or m[0] in versions} - references
    linked = (touched & catalog.rows.keys()) - catalog.replaced.keys() - catalog.references
    pending = {key: versions[key] for key in sorted((touched | explicit) & versions.keys())
               if key not in catalog.rows or key in catalog.replaced if key not in references}
    # A deletion or rename can remove the only index hit for the task's original topic;
    # outstanding decides whether the entry still needs review.
    for key, (revision, label, links) in before["entries"].items():
        if key in references:
            continue
        current = catalog.rows.get(key)
        if current and current["title"].casefold() == label:
            continue
        # Without explicit changed_paths a deleted entry (or a rename reverted to the old revision)
        # is always reported when named.
        scoped = changed_paths is None or (bool(changed_paths) and _in_scope(links, paths, catalog.fold))
        if ((edits or key in touched or changed_paths is None or (changed_paths and not paths))
                and _mentions_label(query, label) and scoped):
            pending[key] = revision
    # Without a readable baseline, an entry named by the task counts as active even without edits.
    by_name = unknown and changed_paths is None
    if not linked and not edits and not signals and not explicit and not by_name:
        return pending, warning
    terms = _normal_terms(query)
    candidates = linked | (explicit & catalog.rows.keys())
    if by_name:
        candidates = set(catalog.rows)
    if edits:
        for term in terms:
            candidates.update(catalog.singulars.get(_singular(term), ()))
    candidates.difference_update(catalog.replaced, catalog.references)
    # A source link alone does not imply every rule in the file changed.
    # A matching title may also name a topic in a downstream scenario.
    topics, updated = _review_topics(catalog, linked, terms, versions)
    for key in sorted(candidates):
        row = catalog.rows[key]
        label = row["title"].casefold()
        if changed_paths and row.get("related_paths") and key not in linked and key not in explicit:
            continue
        direct = _mentions_label(query, label)
        active = key in linked or (by_name and direct)
        if direct and not edits and _same_topic(row, updated, catalog.fold):
            direct = False
        # A scenario can still describe the old contract when the spec is current.
        downstream = False
        if active and row["kind"] == "scenario":
            body = _normal_terms(row["content"])
            downstream = len(terms & body) >= 2 or any(
                len(topics[_fold(p, catalog.fold)] & body) >= 2 for p in row.get("related_paths", [])
            )
        if not (downstream or (direct and (active or edits)) or key in explicit):
            continue
        # An entry created after the claim is already current; keep the original version otherwise.
        if key in versions:
            pending[key] = versions[key]
    _track_policies(catalog, signals, paths, versions, pending)
    if contract:
        spec = pending.setdefault("spec", {
            "checks": {}, "paths": sorted(paths),
            "versions": {k: v for k, v in versions.items() if k.startswith(KINDS["spec"] + "-")},
        })
        checks = spec["checks"]
        checks["spec#behavior" if checks else "spec"] = contract
    if not pending and not warning and len(linked) == 1:
        key = next(iter(linked))
        row = catalog.rows[key]
        # With an unknown baseline the stored revision is the current one, so no hint.
        if not unknown and versions.get(key) == row["revision"]:
            warning = f"knowledge_hint: 仅路径相关，无需确认。{key} {row['title']}"
    return pending, warning


def _numbers(row: dict) -> set[str]:
    return {number.replace(",", "").replace("，", "")
            for number in NUMBER.findall(row["title"] + " " + row["content"])}


GENERIC = re.compile(r"规则|规范|规定|策略|设置|配置|\b(?:polic(?:y|ies)|rules?|settings?)\b", re.I)


ENGLISH_FILLER = {
    "to", "of", "into", "from", "as", "by", "for", "the", "and", "with", "in", "on", "at",
    "is", "are", "be", "not", "no", "do", "does", "it", "that", "this", "its",
    "per", "each", "every", "up", "least", "most", "about", "more", "less", "than", "over", "under",
    "all", "any", "one", "both", "some", "multiple", "several", "many", "few",
    "only", "also", "but", "without", "forget", "forgetting", "forgot", "skip", "skipping",
    "skipped", "omit", "omitting", "omitted", "avoid", "avoiding", "avoided", "never", "did",
    "request", "user", "item", "token", "unit", "time", "day", "hour", "minute", "second",
    "week", "month", "year",
}
_STOP_TERMS = {"场景", "业务", "流程", "行为", "所有", "全部", "每个", "各个", "任一", "某些", "一切", "任意"}


def _names_subject(title: str, text: str) -> bool:
    """True when the title shares two terms with the clause or covers every content term of it."""
    words = {_singular(term) for term in _terms(title)} - ENGLISH_FILLER - _STOP_TERMS
    if len(words & ({_singular(term) for term in _terms(text)} - ENGLISH_FILLER - _STOP_TERMS)) >= 2:
        return True
    # A short title such as 配额 can still name the whole subject of 新增配额规则, or Quota of Add quota policy.
    content = ({_singular(term) for term in _terms(GENERIC.sub(" ", text)) if not term.isdigit()}
               - ENGLISH_FILLER - _STOP_TERMS)
    return bool(content) and content <= words


def _satisfying_entries(catalog: Index, kind: str, check: dict, paths) -> set[str]:
    if "contract_paths" in check:
        return {key for key, row in catalog.rows.items()
                if key not in catalog.references and key not in catalog.replaced
                and row["kind"] == kind and _contract_matches(row, check, catalog.fold)}
    # Filler words in the task text must not become required terms, so also accept
    # an entry whose title names the subject, e.g. 订单配额 for 统一将订单的配额改为 20.
    matches = _matching_entries(catalog, kind, check["terms"], paths)
    text = check.get("text", check["subject"]).casefold()
    matches.update(
        key for key, row in catalog.rows.items()
        if row["kind"] == kind and key not in catalog.references and key not in catalog.replaced
        and _in_scope(row.get("related_paths", []), paths, catalog.fold) and _names_subject(row["title"], text)
    )
    return matches


def retained_note(note: str, baseline: dict, catalog: Index) -> bool:
    """Replay a stored deferred note only while it still describes the current catalog."""
    if note.startswith("knowledge_scan_partial"):
        return True
    prefix = "knowledge_hint: 仅路径相关，无需确认。"
    if not note.startswith(prefix) or baseline.get("unknown") or "incomplete" not in baseline:
        return False
    entry_id = note[len(prefix):].split(" ", 1)[0]
    info = baseline.get("entries", {}).get(entry_id)
    row = catalog.rows.get(entry_id)
    return bool(info and row and entry_id not in baseline.get("references", ())
                and row["revision"] == info[0])


def valid_pending(entries, allow_empty: bool = False) -> bool:
    """Check the stored shape of a task's knowledge review state before evaluating it."""
    if not isinstance(entries, dict) or (not entries and not allow_empty):
        return False
    for key, value in entries.items():
        if not isinstance(key, str):
            return False
        if key in KINDS:
            if (not isinstance(value, dict) or not isinstance(value.get("checks"), dict)
                    or not value["checks"]
                    or not isinstance(value.get("paths"), list) or not isinstance(value.get("versions"), dict)
                    or any(not isinstance(path, str) for path in value["paths"])
                    or any(not isinstance(item, str) or not isinstance(version, str)
                           for item, version in value["versions"].items())
                    or any(not isinstance(handle, str) or not handle or not isinstance(check, dict)
                           or not isinstance(check.get("terms"), (list, tuple))
                           or not all(isinstance(term, str) for term in check["terms"])
                           or not isinstance(check.get("subject"), str) or not isinstance(check.get("target"), str)
                           or ("text" in check and not isinstance(check["text"], str))
                           or ("contract_paths" in check and (
                               not isinstance(check["contract_paths"], list)
                               or not all(isinstance(p, str) for p in check["contract_paths"])
                               or not isinstance(check.get("text"), str)
                               or not isinstance(check.get("headline"), str)))
                           for handle, check in value["checks"].items())):
                return False
        elif isinstance(value, dict):
            if (not ID.fullmatch(key) or not isinstance(value.get("targets"), list)
                    or not isinstance(value.get("revision"), str)
                    or not all(isinstance(number, str) for number in value["targets"])):
                return False
        elif not isinstance(value, str) or not ID.fullmatch(key):
            return False
    return True


def _boundary_hint(catalog, check, versions):
    """Identify one changed near-match without accepting it or disclosing its body."""
    required = _contract_numbers(check["text"])
    if not required:
        return {}
    found = {}
    for key, row in catalog.rows.items():
        if (row["kind"] != "spec" or key in catalog.references or key in catalog.replaced
                or versions.get(key) == row["revision"]):
            continue
        missing = required - _numbers(row)
        if missing:
            if not _contract_matches(row, check, catalog.fold, check_numbers=False):
                continue
            hint = {"candidate_id": key, "missing_numbers": sorted(missing)[:10]}
        elif _in_scope(row.get("related_paths", []), check["contract_paths"], catalog.fold):
            # Numbers alone are insufficient. Surface the original subject, never
            # recommend overwriting an unrelated rule with the same limit.
            hint = {"subject": check["subject"], "topic_mismatch": True}
        else:
            continue
        if found:
            return {}
        found = hint
    return found


def outstanding(catalog: Index, pending: dict, include_resolved: bool = False) -> list[dict | None]:
    """Return only actionable identifiers. Superseding an ADR resolves its old ID.
    With include_resolved, resolved checkpoints stay as None to keep paging positions stable."""
    items: list[dict | None] = []
    for key, version in pending.items():
        if key in KINDS:
            for handle, check in version["checks"].items():
                matches = _satisfying_entries(catalog, key, check, version["paths"])
                if any(version["versions"].get(k) != catalog.rows[k]["revision"]
                       and (not check["target"] or check["target"] in _numbers(catalog.rows[k])) for k in matches):
                    if include_resolved:
                        items.append(None)
                    continue
                item = {"kind": key}
                if key == "spec" and "contract_paths" in check:
                    item.update(_boundary_hint(catalog, check, version["versions"]))
                if handle != key:
                    item.update(key=handle, subject=check["subject"])
                elif len(version["checks"]) > 1:
                    item["subject"] = check["subject"]
                items.append(item)
        elif key not in catalog.replaced:
            row = catalog.rows.get(key)
            if not row:
                items.append({"id": key, "missing": True})
            elif isinstance(version, dict):
                numbers = _numbers(row)
                missing = [number for number in version["targets"] if number not in numbers]
                if missing or row["revision"] == version["revision"]:
                    items.append({"id": key, "title": row["title"], "targets": missing or version["targets"]})
                elif include_resolved:
                    items.append(None)
            elif row["revision"] == version:
                items.append({"id": key, "title": row["title"]})
            elif include_resolved:
                items.append(None)
        elif include_resolved:
            items.append(None)
    return items


class DeliveryHistory:
    """Bounded, process-local delivery state for one project/session/task."""

    def __init__(self):
        self._lock = Lock()
        self._seen: dict[str, tuple[str, bool]] = {}

    def remember(self, row: dict) -> None:
        with self._lock:
            self._record(row, complete=True)

    def full_revision(self, entry_id: str) -> str | None:
        with self._lock:
            seen = self._seen.get(entry_id)
            return seen[0] if seen and seen[1] else None

    def _record(self, row: dict, complete: bool) -> None:
        previous = self._seen.pop(row["id"], None)
        if previous and previous[0] == row["revision"] and previous[1]:
            # A snippet must not downgrade a full read of the same revision.
            complete = True
        self._seen[row["id"]] = (row["revision"], complete)
        if len(self._seen) > 1024:
            self._seen.pop(next(iter(self._seen)))

    def page(self, ranked, rows, offset, limit, explicit):
        # Offsets refer to the original ranking, even after earlier pages were delivered.
        with self._lock:
            page = []
            for pos in range(offset, len(ranked)):
                key = ranked[pos][1]
                row = rows[key]
                seen = self._seen.get(key)
                if key not in explicit and seen and seen[0] == row["revision"]:
                    continue
                if len(page) == limit:
                    return page, pos
                page.append(key)
                self._record(row, complete=len(row["content"]) <= SNIPPET_CHARS)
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
    singular_terms = {_singular(term) for term in terms}
    matches = defaultdict(set)
    exact_titles = catalog.titles.get(task.strip().casefold(), ())
    for key in exact_titles:
        matches[key] = set()
    for term in terms:
        keys = set(catalog.words.get(term, ())) | set(catalog.singulars.get(_singular(term), ()))
        for key in keys:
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
        singular_title = " ".join(_singular(word) for word in title.split())
        exact = bool(
            key in exact_titles or (len(title) >= 2 and title in query)
            or (singular_title != title and len(singular_title) >= 2
                and _label_matches(query, singular_title)))
        if key in catalog.references and not (want_history or key in explicit or key in exact_titles):
            # A whole topic can still locate code without returning the old Git citation.
            if not anchors and len(title) >= 4 and title in task.casefold():
                reference_paths.update(row["related_paths"])
            elif not anchors and not locations and not explicit:
                # Use existing titles as a last resort. Never inject commit bodies.
                overlap = ({_singular(term) for term in _terms(title)} & singular_terms) - {
                    "开发", "合并", "新增", "优化", "bug", "feat"}
                if len(overlap) >= 2:
                    for path in row["related_paths"]:
                        history_scores[path] = max(history_scores.get(path, 0), len(overlap))
            continue
        shared = len(matches[key])
        hits = {_singular(term) for term in _terms(title)} & singular_terms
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
                        for other in catalog.singulars[next(iter(hits))]))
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
        hit["truncated"] = len(body) > SNIPPET_CHARS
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
            start = max(0, min(start - 60, len(body) - SNIPPET_CHARS))
            body = body[start:start + SNIPPET_CHARS]
        hit["content"] = body
        output.append(hit)
    report = {"knowledge": output}
    if next_offset is not None:
        report["knowledge_next"] = next_offset
    return report

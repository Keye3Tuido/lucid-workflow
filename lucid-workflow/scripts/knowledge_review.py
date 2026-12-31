"""Evaluate saved knowledge checks without a transport or task database."""

from __future__ import annotations

import json
import re
from pathlib import Path

import forest_knowledge


_WRITE_BLOCKED = re.compile(
    r"(?:知识|文档|写入|保存|knowledge\.upsert|write|save)[^。；;\n]{0,32}"
    r"(?:失败|受阻|拒绝|权限限制|被阻止|未成功|未完成|禁止|denied|blocked|failed|requires approval)|"
    r"(?:无法|未能|未获批准|不能|未)(?:写入|保存)|could not (?:write|save)", re.I,
)
_DENIED_REASON = re.compile(
    r"(?:权限|审批|授权).{0,12}(?:拒绝|限制|阻止|未通过|失败|不足)|"
    r"(?:没有|无|缺少|未获)(?:权限|授权)|permission denied|approval required|not authorized", re.I,
)


def load_baseline(raw: str) -> dict:
    data = json.loads(raw)
    forest_knowledge.validate_baseline(data)
    return data


class KnowledgeReview:
    """Use one catalog snapshot throughout a completion or delivery check."""

    def __init__(self, root: Path, catalog: forest_knowledge.Index):
        self.root = root
        self.catalog = catalog

    def suggested_spec(self, changed_paths: list[str] | None, items: list[dict]) -> str | None:
        """Suggest a read only for an unambiguous direct link, never authorize an update."""
        if not changed_paths or len(changed_paths) != 1:
            return None
        if not any(item.get("kind") == "spec" for item in items):
            return None
        keys = self.catalog.paths.get(changed_paths[0], set())
        specs = [key for key in keys if key not in self.catalog.references
                 and key not in self.catalog.replaced and self.catalog.rows[key]["kind"] == "spec"]
        return specs[0] if len(specs) == 1 else None

    def complete(self, title, baseline, changed_paths, criteria, verification):
        entries, note = forest_knowledge.review_candidates(
            self.root, self.catalog, title, baseline, changed_paths, criteria, verification,
        )
        return entries, forest_knowledge.outstanding(self.catalog, entries, True), note

    def _recover(self, payload: dict):
        baseline = load_baseline(payload["deferred"])
        changed = payload.get("changed_paths")
        criteria = payload.get("criteria")
        if (not isinstance(payload.get("title"), str)
                or not isinstance(payload.get("verification"), str)
                or not isinstance(criteria, list) or not all(isinstance(item, str) for item in criteria)
                or not isinstance(payload.get("stamps", {}), dict)
                or not isinstance(payload.get("partial", False), bool)
                or (changed is not None and (not isinstance(changed, list)
                                             or not all(isinstance(path, str) for path in changed)))):
            raise ValueError("延迟复核字段无效")
        if "materialized" in payload:
            stored = payload.get("notes", [])
            if not isinstance(stored, list) or not all(isinstance(note, str) for note in stored):
                raise ValueError("延迟复核提示无效")
            notes = [note for note in stored if forest_knowledge.retained_note(note, baseline, self.catalog)]
            return payload["materialized"], None, notes

        entries, note = forest_knowledge.review_candidates(
            self.root, self.catalog, payload["title"], payload["deferred"], changed, criteria,
            payload["verification"], stamps=payload.get("stamps"), partial=payload.get("partial", False),
        )
        notes = [note] if note else []
        # Persist even an empty result so retries do not scan later edits.
        return entries, dict(payload, materialized=entries, notes=notes), notes

    def resolve(self, task_id: str, entries: dict, evidence: str, explained: dict[str, str]):
        """Return stable paging slots, accepted reasons, optional state to persist and notices."""
        catalog = self.catalog
        updated, notes = None, []
        deferred = isinstance(entries, dict) and "deferred" in entries
        if deferred:
            try:
                entries, updated, notes = self._recover(entries)
            except (ValueError, TypeError, OSError) as exc:
                raise ValueError(f"state_invalid: 任务 {task_id} 的延迟复核状态损坏，请检查任务记录。{exc}") from exc
        if not forest_knowledge.valid_pending(entries, allow_empty=deferred):
            raise ValueError(f"state_invalid: 任务 {task_id} 的知识复核状态损坏，请检查任务记录。")
        slots = forest_knowledge.outstanding(catalog, entries, True)
        if explained and any(slots) and (
            _WRITE_BLOCKED.search(evidence)
            or any(_WRITE_BLOCKED.search(reason) or _DENIED_REASON.search(reason)
                   for reason in explained.values())
        ):
            notes.append(f"{task_id} 知识写入受阻，恢复写入后请保存条目并重新复核。")
            explained = {}
        if explained:
            # Accept reasons for items resolved since the hint, so a full retry stays valid.
            known = {handle for key, value in entries.items()
                     for handle in (value["checks"] if key in forest_knowledge.KINDS else [key])}
            # A kind-only check may cite an existing entry ID of its kind, even if the
            # check was already satisfied by an update since the hint.
            kinds = {key for key, value in entries.items()
                     if key in forest_knowledge.KINDS and key in value["checks"]}
            cited = {key for key in explained.keys() - known
                     if key in catalog.rows and catalog.rows[key]["kind"] in kinds}
            if explained.keys() - known - cited:
                raise ValueError(
                    "knowledge_reason_invalid: 请使用待核对的条目 ID 或返回的 key；"
                    "仅按类型整体核对的条目可用类型名。"
                )
            def settled(item):
                return ((item.get("id") or item.get("key") or item["kind"]) in explained
                        or ("id" not in item and "key" not in item
                            and any(catalog.rows[key]["kind"] == item["kind"] for key in cited)))
            slots = [None if item is not None and settled(item) else item for item in slots]
        return slots, explained, updated, notes

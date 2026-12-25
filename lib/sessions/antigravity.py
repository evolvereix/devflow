"""Local conversation stores for Antigravity Desktop, CLI and IDE."""
from __future__ import annotations

import codecs
import io
import json
import os
import re
import sqlite3
from collections import defaultdict
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Iterable, List, Optional
from urllib.parse import unquote, urlparse

from . import safety, sqlite_util
from .model import (
    GcItem, SessionInfo, children_map as _children_map, clip, dir_size,
    expand_descendants as _expand_descendants, is_uuid, older, read_tail_lines, remove_tree,
    rewrite_file, root_ancestor as _root_ancestor,
)

_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
_PB_FILES = (
    "jetbox_summaries_proto.pb", "agyhub_summaries_proto.pb",
    "jetbox_summaries.pb", "agyhub_summaries.pb",
)
_TABLES = ("conversation_summaries", "conversations_fts", "conversation_parents")


@dataclass(frozen=True)
class _Surface:
    root: Path
    app: Optional[str] = None
    support: Optional[Path] = None
    logs: Optional[Path] = None
    label: str = ""

    @property
    def index(self):
        return self.root / "conversation_summaries.db"


def _surfaces():
    override = os.environ.get("ANTIGRAVITY_GEMINI_DIR")
    base = Path(override) if override else Path.home() / ".gemini"

    def library(env, subpath):
        if override and not os.environ.get(env):
            return None
        return safety.macos_path(env, "Library/" + subpath)

    # First copy wins when a conversation has multiple truth stores.
    standard = (
        _Surface(base / "antigravity", "Antigravity",
                 library("ANTIGRAVITY_DESKTOP_SUPPORT_DIR", "Application Support/Antigravity"),
                 library("ANTIGRAVITY_LOG_DIR", "Logs/Antigravity"),
                 label="app"),
        _Surface(base / "antigravity-ide", "Antigravity IDE",
                 library("ANTIGRAVITY_IDE_SUPPORT_DIR", "Application Support/Antigravity IDE"),
                 library("ANTIGRAVITY_IDE_LOG_DIR", "Logs/Antigravity IDE"),
                 label="ide"),
        _Surface(base / "antigravity-cli", label="cli"),
    )
    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
    if app_data and not override:
        root = Path(app_data)
        resolved = root.resolve()
        if all(resolved != surface.root.resolve() for surface in standard):
            return (*standard, _Surface(root, label="custom"))
    return standard


def _truth(surfaces):
    copies = defaultdict(list)
    for surface in surfaces:
        # glob() can silently suppress permission errors. An incomplete census
        # would turn live transcripts on every surface into GC candidates.
        try:
            paths = list((surface.root / "conversations").iterdir())
        except FileNotFoundError:
            continue
        for path in paths:
            if path.suffix == ".db" and is_uuid(path.stem) and path.is_file():
                copies[path.stem].append(surface)
    return copies


def _live_ids(surfaces):
    """本机还有正文的会话；列不全时抛 RuntimeError。

    只要有一个数据目录还在、里面却没有 ``conversations``，也算列不全：那可能是目录被
    移走了，不等于没有会话。各数据目录会互相存放对方会话的内容，所以整体都不能判断。
    """
    try:
        existing = [surface.root for surface in surfaces if os.path.lexists(surface.root)]
        if not existing:
            raise RuntimeError("no Antigravity conversations directory found")
        for root in existing:
            if not (root / "conversations").is_dir():
                raise RuntimeError(f"{root} has no conversations directory")
        # 只看文件名：正文是失效的链接时会话也算还在，可能只是暂时读不到
        return {
            path.stem for root in existing for path in (root / "conversations").iterdir()
            if path.suffix == ".db" and is_uuid(path.stem)
        }
    except OSError as exc:
        raise RuntimeError(f"cannot enumerate Antigravity conversations: {exc}") from exc


def _db_family(db):
    return [p for p in (db, Path(f"{db}-wal"), Path(f"{db}-shm")) if p.is_file()]


def _catalog(surfaces, copies, *, strict):
    metadata = defaultdict(dict)
    parents = defaultdict(set)
    archived = set()
    nested = set()
    for surface in surfaces:
        if not surface.index.is_file():
            continue
        try:
            with closing(sqlite_util.connect_readonly_retry(surface.index)) as conn:
                if sqlite_util.table_exists(conn, "conversation_summaries"):
                    columns = {r["name"] for r in conn.execute("PRAGMA table_info(conversation_summaries)")}
                    fields = [key for key in ("conversation_id", "title", "preview", "last_modified_time",
                              "workspace_uris", "parent_conversation_id", "nesting_depth",
                              "app_data_dir") if key in columns]
                    for row in conn.execute(f"SELECT {', '.join(fields)} FROM conversation_summaries"):
                        values = dict(row)
                        sid = values.pop("conversation_id")
                        if values.get("parent_conversation_id"):
                            parents[sid].add(values["parent_conversation_id"])
                        if values.get("nesting_depth", 0) > 0:
                            nested.add(sid)
                        local = copies.get(sid, [])[:1] == [surface]
                        for key, value in values.items():
                            if value:
                                if local or key not in metadata[sid]:
                                    metadata[sid][key] = value
                if sqlite_util.table_exists(conn, "conversation_parents"):
                    for sid, parent in conn.execute("SELECT conversation_id, parent_id FROM conversation_parents"):
                        if parent:
                            parents[sid].add(parent)
                if sqlite_util.column_exists(conn, "conversations_fts", "archived"):
                    archived.update(row[0] for row in conn.execute(
                        "SELECT conversation_id FROM conversations_fts WHERE lower(archived) IN ('1','true')"
                    ))
        except sqlite3.Error:
            if strict:
                raise
    return metadata, parents, archived, nested


def _metadata_parent(blob, sid):
    """Extract subagent parent/root UUID and fallback workspace from trajectory_metadata_blob.

    Antigravity stores subagent ownership in CascadeMetadata fields 5
    (parentConversationId), 6 (rootConversationId) and 17 (nestingDepth), and
    workspace URIs in field 7. Cloned/forked conversations instead record
    lineage in `parent_references` with rootConversationId == self and
    nestingDepth == 0.
    """
    data = blob.encode() if isinstance(blob, str) else bytes(blob)
    parent = ""
    root = ""
    depth = 0
    workspace = ""
    try:
        for number, wire, payload, raw in _fields(data):
            if number == 5 and wire == 2:
                parent = payload.decode("utf-8", errors="ignore").strip()
            elif number == 6 and wire == 2:
                root = payload.decode("utf-8", errors="ignore").strip()
            elif number == 7 and wire == 2 and not workspace:
                workspace = _cwd(payload.decode("utf-8", errors="ignore"))
            elif number == 17 and wire == 0:
                _, pos = _varint(raw, 0)
                depth, _ = _varint(raw, pos)
    except ValueError:
        return set(), False, ""
    found = set()
    if is_uuid(parent) and parent != sid:
        found.add(parent)
    elif is_uuid(root) and root != sid:
        found.add(root)
    return found, depth > 0 or bool(found), workspace


def _trajectory_parents(copies, parents, nested=None, cwds=None, *, strict):
    quiescent = None
    try:
        quiescent = sqlite_util.quiescent_dbs(
            surface.root / "conversations" / f"{sid}.db"
            for sid, surfaces in copies.items()
            for surface in surfaces
        )
    except RuntimeError:
        pass
    for sid, surfaces in copies.items():
        for surface in surfaces:
            db = surface.root / "conversations" / f"{sid}.db"
            try:
                with closing(sqlite_util.connect_readonly_retry(db, quiescent=quiescent)) as conn:
                    if not sqlite_util.table_exists(conn, "trajectory_metadata_blob"):
                        continue
                    for (value,) in conn.execute("SELECT data FROM trajectory_metadata_blob"):
                        if not value:
                            continue
                        found, is_nested, workspace = _metadata_parent(value, sid)
                        parents[sid].update(found)
                        if is_nested and nested is not None:
                            nested.add(sid)
                        if workspace and cwds is not None and sid not in cwds:
                            cwds[sid] = workspace
                    parents[sid].discard(sid)
            except sqlite3.Error:
                if strict:
                    raise


def _cwd(raw):
    try:
        urls = json.loads(raw)
    except (ValueError, TypeError):
        urls = None
    if not isinstance(urls, list):
        urls = re.split(r"[,\n]", raw or "")
    for url in urls:
        if isinstance(url, str) and url.strip().startswith("file://"):
            return unquote(urlparse(url.strip()).path)
    return ""


def _timestamp(raw, fallback):
    if raw:
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            ts = (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
            if ts > 0:
                return ts
        except (ValueError, OverflowError, OSError):
            pass
    return fallback


def _messages(lines, limit):
    for line in lines:
        try:
            step = json.loads(line)
        except ValueError:
            continue
        if not isinstance(step, dict) or not isinstance(step.get("content"), str):
            continue
        source = step.get("source") or ""
        step_type = step.get("type") or ""
        user = step_type == "USER_INPUT" or source == "USER_EXPLICIT"
        if not user:
            if source == "SYSTEM" or step_type in ("GENERIC", "SYSTEM_MESSAGE"):
                continue
            if step_type and not step_type.endswith("_RESPONSE"):
                continue
        text = step["content"]
        if "<USER_REQUEST>" in text:
            text = text.partition("<USER_REQUEST>")[2].partition("</USER_REQUEST>")[0]
        if text.strip():
            yield user, clip(text, limit)


_PREVIEW_SCAN_BYTES = 524288


def _previews(path, limit):
    tail = next((text for _, text in _messages(reversed(read_tail_lines(path)), limit)), "")
    if not tail:
        tail = next(
            (text for _, text in _messages(reversed(read_tail_lines(path, max_bytes=_PREVIEW_SCAN_BYTES)), limit)),
            "",
        )
    head = last = ""
    with path.open("rb") as stream:
        while stream.tell() < _PREVIEW_SCAN_BYTES:
            raw = stream.readline()
            if not raw:
                break
            for user, text in _messages((raw.decode("utf-8", errors="replace"),), limit):
                last = text  # Fallback when no preview record fits in the bounded tail read.
                if user and not head:
                    head = text
                    if tail:
                        return head, tail
    return head, tail or last


def _annotation_info(sid: str, ordered) -> tuple[bool, str]:
    is_archived = False
    title = ""
    for location in ordered:
        annotation = location.root / "annotations" / f"{sid}.pbtxt"
        if annotation.is_file():
            data = annotation.read_text(encoding="utf-8")
            if re.search(r"\barchived:\s*true\b", data):
                is_archived = True
            match = re.search(r'\btitle:\s*("(?:\\.|[^"\\])*")', data)
            if match and not title:
                try:
                    title = json.loads(match[1])
                except ValueError:
                    # Textproto also permits octal escapes for UTF-8 bytes.
                    try:
                        title = codecs.escape_decode(match[1][1:-1].encode())[0].decode()
                    except ValueError:
                        pass
    return is_archived, title


def discover(preview_chars: int = 120, include_archived: bool = False, *,
             strict_catalog: bool = False, include_subagents: bool = False) -> List[SessionInfo]:
    surfaces = _surfaces()
    copies = _truth(surfaces)
    metadata, parents, archived, nested = _catalog(surfaces, copies, strict=strict_catalog)
    cwds = {}
    _trajectory_parents(copies, parents, nested, cwds, strict=strict_catalog)
    own_sizes = defaultdict(int)
    total_sizes = defaultdict(int)
    roots = {}
    titles = {}
    for sid, locations in copies.items():
        root = _root_ancestor(sid, parents, copies.keys())
        roots[sid] = root
        size = 0
        for surface in locations:
            db = surface.root / "conversations" / f"{sid}.db"
            size += sum(dir_size(p) for p in _db_family(db))
        size += sum(dir_size(s.root / "brain" / sid) for s in surfaces)
        own_sizes[sid] = size
        total_sizes[root] += size
        ordered = [locations[0], *(s for s in surfaces if s != locations[0])]
        ann_archived, ann_title = _annotation_info(sid, ordered)
        if ann_archived:
            archived.add(sid)
        if ann_title:
            titles[sid] = ann_title
    children = _children_map({c: ps & copies.keys() for c, ps in parents.items() if c in copies})
    resolved_cwds = {
        sid: _cwd(metadata[sid].get("workspace_uris")) or cwds.get(sid, "")
        for sid in copies
    }
    result = []
    for sid, locations in copies.items():
        # A child with a known but missing parent is independently recoverable.
        known_parents = parents.get(sid, set())
        live_parents = sorted(known_parents & copies.keys())
        is_hidden = bool(live_parents) or (sid in nested and not known_parents)
        is_subagent = is_hidden or (sid in nested) or bool(known_parents)
        if not include_subagents and is_hidden:
            continue
        effective_archived = (sid in archived) or (roots[sid] in archived)
        if effective_archived and not include_archived:
            continue
        surface = locations[0]
        db = surface.root / "conversations" / f"{sid}.db"
        ordered = [surface, *(s for s in surfaces if s != surface)]
        transcripts = (s.root / "brain" / sid / ".system_generated" / "logs" / name
                       for s in ordered for name in ("transcript.jsonl", "transcript_full.jsonl"))
        transcript = next((p for p in transcripts if p.is_file()), None)
        head, tail = _previews(transcript, preview_chars) if transcript else ("", "")
        row = metadata[sid]
        head = head or clip(row.get("preview", ""), preview_chars)
        descendants = sorted(_expand_descendants(children, {sid}) - {sid})
        parent_id = None
        if is_subagent:
            parent_id = live_parents[0] if live_parents else (sorted(known_parents)[0] if known_parents else None)
        cwd = resolved_cwds[sid] or (resolved_cwds.get(roots[sid], "") if is_subagent else "")
        try:
            db_mtime = db.stat().st_mtime
        except FileNotFoundError:
            continue
        result.append(SessionInfo(
            agent="antigravity", session_id=sid, title=titles.get(sid) or row.get("title") or head,
            updated_at=_timestamp(row.get("last_modified_time"), db_mtime),
            cwd=cwd, path=transcript or db,
            head=head, tail=tail, visibility="desktop+local" if surface.app else "local-only",
            archived=effective_archived,
            size_bytes=own_sizes[sid] if include_subagents else total_sizes[sid],
            surface=surface.label,
            is_subagent=is_subagent, parent_id=parent_id,
            subagent_count=len(descendants), subagent_ids=descendants,
        ))
    return sorted(result, key=lambda info: (-info.updated_at, info.session_id))


def owns_session(session_id: str) -> bool:
    if not is_uuid(session_id):
        return False
    for surface in _surfaces():
        try:
            root = surface.root
            if ((root / "conversations" / f"{session_id}.db").is_file()
                    or (root / "brain" / session_id).is_dir()
                    or (root / "annotations" / f"{session_id}.pbtxt").is_file()
                    or (root / "chapter_titles" / f"{session_id}.pb").is_file()
                    or (root / "presence" / f"{session_id}.lock").is_file()
                    or any((root / "conversations_precompact" / f"{session_id}{ext}").is_file()
                           for ext in (".db", ".db-wal", ".db-shm"))):
                return True
            if not surface.index.is_file():
                continue
            with closing(sqlite_util.connect_readonly_retry(surface.index)) as conn:
                for table in _TABLES:
                    if sqlite_util.table_exists(conn, table) and conn.execute(
                        f"SELECT 1 FROM {table} WHERE conversation_id=? LIMIT 1", (session_id,)
                    ).fetchone():
                        return True
        except (OSError, sqlite3.Error):
            continue
    return False


def _scrub(path, without, targets, live, write):
    """用 ``without(原文, targets, live)`` 改写共用缓存，返回剔掉的条数。

    ``without`` 返回 (新内容, 条数)；有条数却没有新内容表示整个文件都删掉。``live`` 是
    函数时读完文件再调用：先问活口再读文件，刚建的会话会被当成已经不在。
    """
    count = 0

    def scrubbed(raw):
        nonlocal count
        content, count = without(raw, targets, live() if callable(live) else live)
        return content

    if not write:
        scrubbed(path.read_bytes())
    elif not rewrite_file(path, scrubbed) and count:
        path.unlink(missing_ok=True)
    return count


def _varint(data, pos):
    value = 0
    for shift in range(0, 70, 7):
        if pos >= len(data):
            break
        byte = data[pos]
        pos += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, pos
    raise ValueError("invalid protobuf varint")


def _fields(data):
    pos = 0
    while pos < len(data):
        start = pos
        tag, pos = _varint(data, pos)
        number, wire = tag >> 3, tag & 7
        payload = b""
        if wire == 2:
            length, pos = _varint(data, pos)
            payload = data[pos:pos + length]
            pos += length
        elif wire == 0:
            _, pos = _varint(data, pos)
        elif wire in (1, 5):
            pos += 8 if wire == 1 else 4
        else:
            raise ValueError("unsupported protobuf wire type")
        if not number or pos > len(data):
            raise ValueError("truncated protobuf field")
        yield number, wire, payload, data[start:pos]


def _summaries_without(data, targets, live):
    needles = tuple(s.encode() for s in targets or ())
    keep = []
    removed = 0
    try:
        for number, wire, payload, raw in _fields(data):
            drop = False
            if number in (1, 2) and wire == 2:
                keys = []
                if payload.startswith(b"\x0a"):
                    length, pos = _varint(payload, 1)
                    if pos + length > len(payload):
                        raise ValueError("truncated protobuf key")
                    keys = _UUID.findall(payload[pos:pos + length].decode("utf-8"))
                if live is not None:
                    drop = any(sid not in live for sid in keys)
                elif keys:  # 别的会话的摘要也会提到目标 ID，有键就只看键
                    drop = not targets.isdisjoint(keys)
                else:
                    drop = any(n in payload for n in needles)
            if drop:
                removed += 1
            else:
                keep.append(raw)
    except ValueError:
        if live is not None:  # 解析不了就分不清哪些条目还有主人，留给调用方报告
            raise
        return None, int(any(n in data for n in needles))
    return (b"".join(keep) if removed else None), removed


def _scrub_summaries_pb(path, targets, live=None, write=True):
    return _scrub(path, _summaries_without, targets, live, write)


def _json_string(value, original):
    # Keep the file's indentation, compact separators and terminal newline.
    indent = re.search(r'\r?\n([ \t]+)"', original)
    compact = not indent and '": ' not in original
    result = json.dumps(value, ensure_ascii=False, indent=indent[1] if indent else None,
                        separators=(",", ":") if compact else None)
    if "\r\n" in original:
        result = result.replace("\n", "\r\n")
    return result + ("\r\n" if original.endswith("\r\n") else "\n" if original.endswith("\n") else "")


def _layout_ids(node):
    if isinstance(node, list):
        for child in node:
            yield from _layout_ids(child)
    elif isinstance(node, dict):
        for key, child in node.items():
            if key in ("cascadeId", "conversationId", "conversation_id") and isinstance(child, str):
                yield child
            else:
                yield from _layout_ids(child)


def _drop_keys(mapping, keys):
    for key in keys:
        del mapping[key]
    return len(keys)


def _storage_entries(data):
    for key, raw in data.items():
        if (key not in ("comments", "aux-pane-session", "aux-pane-v2-session")
                and not key.startswith("antigravity-multi-conversation-layout-v3-")):
            continue
        try:
            value = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            value = None
        yield key, value


def _storage_ids(data, entries):
    """UUIDs in preferences, layout pane IDs and ordinary file paths aren't session IDs."""
    for key in data:
        if key.startswith("last-tab-"):
            yield key[len("last-tab-"):]
    for key, value in entries:
        if key.startswith("antigravity-multi-conversation-layout-v3-"):
            yield from _layout_ids(value)
        elif isinstance(value, dict):
            if key == "comments":
                for field in ("files", "artifacts"):
                    for path in value.get(field, {}):
                        yield from re.findall(r"/brain/([^/]+)", unquote(path))
            else:
                yield from value.get("conversationPanes", {})


def _prune_storage(data, targets, live):
    entries = list(_storage_entries(data))
    if live is not None:
        targets = {sid for sid in _storage_ids(data, entries) if is_uuid(sid) and sid not in live}
    if not targets:
        return 0
    count = 0
    for key, value in entries:
        raw = data[key]
        if key.startswith("antigravity-multi-conversation-layout-v3-"):
            if live is not None:
                drop = any(sid in targets for sid in _layout_ids(value))
            else:
                text = raw if isinstance(raw, str) else json.dumps(raw)
                drop = any(sid in text for sid in targets)
            if drop:
                del data[key]
                count += 1
        elif isinstance(value, dict):
            changed = 0
            if key == "comments":
                for field in ("files", "artifacts"):
                    mapping = value.get(field, {})
                    keys = [k for k in mapping if any(sid in k for sid in targets)]
                    changed += _drop_keys(mapping, keys)
            else:
                panes = value.get("conversationPanes", {})
                changed = _drop_keys(panes, targets.intersection(panes))
            if changed:
                data[key] = _json_string(value, raw) if isinstance(raw, str) else value
                count += changed
    extra = [k for k, v in data.items() if k.endswith(tuple(targets)) or isinstance(v, str) and v in targets]
    return count + _drop_keys(data, extra)


def _prune_json(path, targets, live, write):
    return _scrub(path, partial(_json_without, path.name), targets, live, write)


def _json_without(name, raw, targets, live):
    original = raw.decode("utf-8")
    if targets is not None and not any(sid in original for sid in targets):
        return None, 0
    data = json.loads(original)
    if not isinstance(data, dict):
        raise ValueError(f"expected a JSON object in {name}")
    if name == "app_storage.json":
        count = _prune_storage(data, targets, live)
    else:
        metadata = name == "conversation_metadata.json"
        mapping = data.get("conversations", {}) if metadata else data
        keys = []
        for key, value in mapping.items():
            sid = key if metadata else value
            if isinstance(sid, str) and is_uuid(sid) and (sid not in live if live is not None else sid in targets):
                keys.append(key)
        count = _drop_keys(mapping, keys)
    return (_json_string(data, original).encode() if count else None), count


def _still_gone(ids):
    """删除前再问一次：这些会话现在仍然都没有正文吗？判断不出来抛 RuntimeError。"""
    return _live_ids(_surfaces()).isdisjoint(ids)


def _index_item(surface, targets, live):
    db = surface.index
    if not db.is_file():
        return None
    statements = []
    count = 0
    gone = set()
    with closing(sqlite_util.connect_readonly_retry(db)) as conn:
        for table in _TABLES:
            if not sqlite_util.table_exists(conn, table):
                continue
            # Limit SQL parameters per statement even for a large cross-index.
            ids = []
            for sid, rows in conn.execute(
                f"SELECT conversation_id, count(*) FROM {table} GROUP BY conversation_id"
            ):
                if (sid in targets if live is None else isinstance(sid, str) and is_uuid(sid) and sid not in live):
                    ids.append(sid)
                    count += rows
            gone.update(ids)
            for start in range(0, len(ids), 500):
                batch = ids[start:start + 500]
                statements.append((f"DELETE FROM {table} WHERE conversation_id IN "
                                   f"({sqlite_util.placeholders(batch)})", batch))
    if count:
        return GcItem("antigravity", "summary-db-orphans", db=db, statements=tuple(statements), count=count,
                      check=None if live is None else partial(_still_gone, gone))
    return None


def _rewrite_cache(path, scrub, targets):
    # A live CLI may create conversations between GC's preview and this write.
    # Re-read both the file and the truth set before pruning a shared mapping.
    live = (lambda: _live_ids(_surfaces())) if targets is None else None
    return scrub(path, targets, live, True)


def _cache_items(surface, *, targets=None, live=None, on_error=None):
    try:
        index = _index_item(surface, targets, live)
        if index:
            yield index
    except (sqlite3.Error, OSError) as exc:
        if on_error is None:
            raise
        on_error(f"warning: skipped {surface.index}: {exc}")
    root = surface.root
    files = [(root / name, _scrub_summaries_pb) for name in _PB_FILES]
    files += [(root / "cache" / name, _prune_json)
              for name in ("conversation_metadata.json", "last_conversations.json")]
    if surface.support:
        files.append((surface.support / "app_storage.json", _prune_json))
    for path, scrub in files:
        if not path.is_file():
            continue
        try:
            count = scrub(path, targets, live, False)
        except (OSError, ValueError) as exc:
            if on_error is None:
                raise RuntimeError(f"cannot read Antigravity cache {path}: {exc}") from exc
            on_error(f"warning: skipped {path}: {exc}")
            continue
        if count:
            yield GcItem("antigravity", path.name, path=path, count=count,
                         apply=partial(_rewrite_cache, path, scrub, targets))


_SIDECAR_ID_KEYS = ("conversationId", "rootConversationId", "parentConversationId", "cascadeId")
_SIDECAR_SELF_KEYS = ("conversationId", "cascadeId")


def _sidecar_owners(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return _record_ids(data, _SIDECAR_ID_KEYS)


def _sidecar_unowned(path):
    """删除前再问一次：文件现在写着谁，这些会话是不是仍然都不在？文件可能已改归别的会话。"""
    owners = _sidecar_owners(path)
    return bool(owners) and _still_gone(owners)


def _belongs_to(raw, targets, live):
    """一段 JSON 是否属于 ``targets``：True / False；看不出归属时返回 None。

    别的会话的记录也会提到目标 ID（正文引用、父会话 ID），不能只看有没有出现。
    先看它自己的会话 ID，没有才看父 / 根会话 ID；``live`` 是目标之外还在的会话。
    """
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    owners = _record_ids(data, _SIDECAR_SELF_KEYS) or _record_ids(data, _SIDECAR_ID_KEYS)
    if not owners:
        return None
    return bool(owners & targets) and owners.isdisjoint(live)


def _record_ids(data, keys):
    owners = set()
    pending = [data]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            for key, item in value.items():
                if key in keys and isinstance(item, str) and is_uuid(item):
                    owners.add(item)
                elif isinstance(item, (dict, list)):
                    pending.append(item)
        elif isinstance(value, list):
            pending.extend(item for item in value if isinstance(item, (dict, list)))
    return owners


def _artifacts(surface):
    """Only known ownership-bearing paths, with exact names for truth/backup stores."""
    root = surface.root
    for group, suffixes in (("brain", ("",)), ("annotations", (".pbtxt",)),
                            ("chapter_titles", (".pb",)),
                            ("presence", (".lock",)),
                            ("conversations_precompact", (".db", ".db-wal", ".db-shm"))):
        for path in (root / group).glob("*"):
            match = _UUID.match(path.name)
            if match and path.name[match.end():] in suffixes:
                yield path, {match[0]}, group
    for path in (root / "sidecar_data").glob("**/*.json"):
        if path.is_file():
            owners = _sidecar_owners(path)
            if owners:
                yield path, owners, "sidecar_data"


def _logs(surface):
    yield from (surface.root / "log").glob("*.log")
    if surface.logs:
        yield from surface.logs.rglob("*.log")


def _contains(path, needles):
    overlap = max(map(len, needles)) - 1
    carry = b""
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(256 * 1024), b""):
            data = carry + chunk
            if any(n in data for n in needles):
                return True
            carry = data[-overlap:]
    return False


def _strip_lines(path, doomed):
    def without_doomed(raw):
        kept = [line for line in io.BytesIO(raw) if not doomed(line)]
        return b"".join(kept)
    rewrite_file(path, without_doomed)


def _any_line(path, doomed):
    with path.open("rb") as stream:
        return any(doomed(line) for line in stream)


def _sidecar_is_targets(path, targets, live, needles):
    if set(_UUID.findall(path.name)) & targets:
        return True
    if not _contains(path, needles):
        return False
    raw = path.read_bytes()
    verdict = _belongs_to(raw, targets, live)
    if verdict is None:  # 没有归属字段：还提到别的现存会话就不能确定是目标的
        return live.isdisjoint(_UUID.findall(raw.decode("utf-8", errors="replace")))
    return verdict


def _sidecar_still_targets(path, targets, live, needles):
    try:
        return _sidecar_is_targets(path, targets, live, needles)
    except FileNotFoundError:
        return False


def _purge_items(surface, targets, live):
    root = surface.root
    yield from _cache_items(surface, targets=targets)
    needles = tuple(s.encode() for s in targets)
    for sid in targets:
        for path in _db_family(root / "conversations" / f"{sid}.db"):
            yield GcItem("antigravity", "conversation", path=path)
    for path, owners, category in _artifacts(surface):
        if category != "sidecar_data" and owners & targets:
            yield GcItem("antigravity", category, path=path, root=root / category)
    for path in (root / "crashes").glob("*"):
        if path.is_file() and (set(_UUID.findall(path.name)) & targets):
            yield GcItem("antigravity", "crashes", path=path)
    for path in (root / "sidecar_data").rglob("*"):
        if path.is_file() and _sidecar_is_targets(path, targets, live, needles):
            yield GcItem("antigravity", "sidecar_data", path=path,
                         check=partial(_sidecar_still_targets, path, targets, live, needles))
    if surface.support:
        for cache in ("Cache", "Code Cache", "GPUCache"):
            for path in (surface.support / cache).rglob("*"):
                if path.is_file() and _contains(path, needles):
                    yield GcItem("antigravity", "browser-cache", path=path)


    def mentions(line):
        return any(n in line for n in needles)

    def own_history(line):  # 别的会话的输入历史可能引用目标 ID
        return mentions(line) and _belongs_to(line, targets, live) is not False

    root_resolved = root.resolve()
    seen_logs = set()
    for candidate in (root / "history.jsonl", root / "cli.log", *_logs(surface)):
        if candidate.is_symlink():
            try:
                path = candidate.resolve()
                path.relative_to(root_resolved)
            except (OSError, ValueError):
                continue
        else:
            path = candidate
        if not path.is_file():
            continue
        key = path.resolve()
        if key in seen_logs:
            continue
        seen_logs.add(key)
        doomed = own_history if candidate.name == "history.jsonl" else mentions
        if _any_line(path, doomed):
            yield GcItem("antigravity", "log-lines", path=path, apply=partial(_strip_lines, path, doomed))


def expand_purge_ids(ids: Iterable[str]) -> dict[str, List[str]]:
    """Return {requested_id: [subagent_descendant_ids...]} for purge --dry-run."""
    requested = [sid for sid in ids if is_uuid(sid)]
    if not requested:
        return {}
    surfaces = _surfaces()
    copies = _truth(surfaces)
    _, parents, _, _ = _catalog(surfaces, copies, strict=False)
    _trajectory_parents(copies, parents, strict=False)
    children = _children_map(parents)
    return {sid: sorted(_expand_descendants(children, {sid}) - {sid}) for sid in requested}


def _fork_references_targets(db: Path, targets: set[str]) -> bool:
    try:
        with closing(sqlite_util.connect_readonly_retry(db)) as conn:
            if not sqlite_util.table_exists(conn, "parent_references"):
                return False
            for (value,) in conn.execute("SELECT data FROM parent_references"):
                if not value:
                    continue
                text = value if isinstance(value, str) else bytes(value).decode("latin1")
                if any(sid in text for sid in targets):
                    return True
    except sqlite3.Error:
        return False
    return False


def _classify_residual(path: Path, targets: set[str], forks: List[str]):
    if path.parent.name == "conversations" and path.suffix == ".db":
        other = path.stem
        if is_uuid(other) and other not in targets and _fork_references_targets(path, targets):
            forks.append(other)
            return False, f"cloned/forked conversation ({other}) keeps source id in parent_references"
    return None


def _partition_bystander_brain(residual: List[str], targets: set[str], surfaces, own_files: Iterable[Path]):
    """Group multiple bystander mentions under another live session's brain/<id>/ into one summary."""
    live = set(_truth(surfaces))
    own_set = {str(p) for p in own_files}
    brain_roots = [(s.root / "brain", (s.root / "brain").resolve()) for s in surfaces]
    individual: List[str] = []
    by_brain: dict[Path, List[str]] = defaultdict(list)
    for raw in residual:
        path = Path(raw)
        if raw in own_set:
            individual.append(raw)
            continue
        matched_dir = None
        resolved = path.resolve()
        for display_root, brain_root in brain_roots:
            try:
                rel = resolved.relative_to(brain_root)
            except ValueError:
                continue
            if len(rel.parts) >= 2:
                other = rel.parts[0]
                if (is_uuid(other) and other not in targets and other in live
                        and not any(sid in part for part in rel.parts for sid in targets)):
                    matched_dir = display_root / other
                    break
        if matched_dir is not None:
            by_brain[matched_dir].append(raw)
        else:
            individual.append(raw)
    collapsed: List[tuple[Path, int]] = []
    for brain_dir, paths in sorted(by_brain.items()):
        if len(paths) == 1:
            individual.append(paths[0])
        else:
            collapsed.append((brain_dir, len(paths)))
    return individual, collapsed


def _report_residual(
    note, residual: List[str], targets: set[str], surfaces, own_files: Iterable[Path],
    forks: List[str], remaining_ids: set, unreadable: set,
) -> bool:
    sorted_targets = sorted(targets)
    classify = lambda path: _classify_residual(path, targets, forks)
    individual, collapsed = _partition_bystander_brain(residual, targets, surfaces, own_files)
    if not collapsed:
        return safety.report_residual(
            note, residual, sorted_targets, own_files=own_files,
            classify=classify, own_ids=remaining_ids, unreadable=unreadable,
        )
    entries = [
        (path, *safety.describe_residual(
            Path(path), sorted_targets, own_files, classify, remaining_ids, unreadable,
        ))
        for path in individual
    ]
    own_left = any(own for _, own, _ in entries)
    note(f"remaining mentions of the purged id(s) — {len(residual)} file(s):")
    for path, own, text in entries:
        note(f"  {'!! ' if own else ''}{path} — {text}")
    for brain_dir, count in collapsed:
        note(f"  {brain_dir} — another session's brain directory mentions the id in {count} file(s)")
    return own_left


def _purge_plan(surfaces, requested):
    copies = _truth(surfaces)
    metadata, parents, _, _ = _catalog(surfaces, copies, strict=True)
    _trajectory_parents(copies, parents, strict=True)
    targets = _expand_descendants(_children_map(parents), requested)
    live = copies.keys() - targets
    plan = {s: list(_purge_items(s, targets, live)) for s in surfaces}
    apps = _affected_apps(plan)
    # A half-deleted desktop conversation may survive only in the CLI cross-index.
    for sid in targets:
        origin = metadata.get(sid, {}).get("app_data_dir")
        apps.update(s.app for s in surfaces if s.app and s.root.name == origin)
    return targets, plan, apps


def _item_apps(surface, item):
    if surface.app:
        yield surface.app
    if item.category in ("agyhub_summaries_proto.pb", "agyhub_summaries.pb"):
        yield "Antigravity"


def _affected_apps(plan):
    return {app for s, group in plan.items() for item in group for app in _item_apps(s, item)}


def _check_holders(items, terminate, note):
    paths = set()
    for item in items:
        if item.db:
            paths.update(_db_family(item.db))
        elif item.path.is_dir() and not item.path.is_symlink():
            paths.update(p for p in item.path.rglob("*") if p.is_file())
        else:
            paths.add(item.path)
    holders = safety.find_holders(paths)
    if not holders:
        return
    if not terminate:
        raise RuntimeError(f"target files are open by PID(s) {holders}; close them or use --terminate-holders")
    for pid in holders:
        if safety.is_ancestor_pid(pid):
            raise RuntimeError(f"refusing to terminate ancestor PID {pid}")
    safety.terminate_pids(holders, note)
    remaining = safety.find_holders(paths)
    if remaining:
        raise RuntimeError(f"target files are still held by PID(s) {remaining}")


def _apply(item, note):
    """执行一条清理；动手前归属已经变了就保留并说明，返回有没有执行。"""
    if item.check is not None and not item.check():
        note(f"kept {item.db or item.path}: it is in use again")
        return False
    if item.db:
        sqlite_util.apply_statements(item.db, item.statements)
    elif item.apply:
        item.apply()
    elif item.path.is_dir() and not item.path.is_symlink():
        remove_tree(item.path, item.root)
    else:
        item.path.unlink(missing_ok=True)
    return True


def purge(ids: Iterable[str], *, force: bool = False, terminate_holders: bool = False, note=print) -> int:
    requested = set(ids)
    if not all(is_uuid(sid) for sid in requested):
        raise ValueError("expected lowercase conversation UUIDs")
    if not requested:
        note("result: OK — no sessions selected")
        return 0
    surfaces = _surfaces()
    with ExitStack() as stack:
        stopped = set()
        targets, plan, apps = _purge_plan(surfaces, requested)
        # Quitting can flush new sessions, panes, or log records; plan from disk again.
        while safety.quit_apps(apps, force, "--force", stack, note, stopped):
            targets, plan, apps = _purge_plan(surfaces, requested)
        items = [item for group in plan.values() for item in group]
        _check_holders(items, terminate_holders, note)
        # Leave relationship rows and conversation files in place until the
        # rewrites succeed, so a failed cache write can be retried by parent ID.
        try:
            for item in sorted(items, key=lambda i: (i.category == "conversation", i.db is not None)):
                _apply(item, note)
        except (OSError, RuntimeError, ValueError) as exc:
            raise RuntimeError(f"Antigravity purge failed: {exc}; retry with IDs: {' '.join(sorted(targets))}") from exc
        own_files = [
            item.path for item in items
            if item.path is not None and item.category in (
                "conversation", "brain", "annotations", "chapter_titles",
                "presence", "conversations_precompact",
            )
        ]
        roots = [p for s in surfaces for p in (s.root, s.support, s.logs) if p and p.exists()]
        unreadable: set = set()
        residual = safety.residual_scan(sorted(targets), roots, unreadable)
        own_left = False
        remaining_ids: set = set()
        if residual:
            forks: List[str] = []
            own_left = _report_residual(
                note, residual, targets, surfaces, own_files, forks, remaining_ids, unreadable,
            )
            if forks:
                note(
                    "  hint: the cloned/forked conversation(s) above were kept intact; "
                    f"to remove them too: devflow-cli session purge {' '.join(sorted(set(forks)))}"
                )
        safety.report_unreadable(note, unreadable)
        if own_left or remaining_ids:
            note(
                "result: INCOMPLETE — Antigravity session(s) still have files or rows of their own"
                " (marked !! above)"
            )
            return 2
        if unreadable:
            note(
                f"result: UNVERIFIED — cleanup ran for {len(targets)} Antigravity session(s) but some"
                " paths could not be read back; inspect the unreadable paths and rerun purge to confirm"
            )
            return 2
        if residual:
            note(
                f"result: OK — removed {len(targets)} Antigravity session(s); "
                f"{len(residual)} other file(s) still mention the id (listed above, exit 2)"
            )
            return 2
    note(f"result: OK — removed {len(targets)} Antigravity session(s); no remaining mentions")
    return 0


def _history_entry_ts(raw_line: bytes) -> Optional[float]:
    """提取 history.jsonl 单行时间戳（unix 秒）；无法解析返回 None（保留该行）。"""
    try:
        record = json.loads(raw_line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    raw = record.get("timestamp")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        ts = float(raw)
        if ts <= 0:
            return None
        return ts / 1000.0 if ts > 1e11 else ts
    if isinstance(raw, str) and raw:
        return _timestamp(raw, None)
    return None


def _prune_history(path: Path, older_than: float, write: bool) -> tuple[int, int]:
    """按行级 timestamp 裁掉早于 older_than 的 history.jsonl 记录；返回 (删掉行数, 删掉字节数)。"""
    removed_count = 0
    removed_bytes = 0

    def without_stale(raw: bytes) -> Optional[bytes]:
        nonlocal removed_count, removed_bytes
        removed_count = 0
        removed_bytes = 0
        kept = []
        for line in io.BytesIO(raw):
            if not line.strip():
                kept.append(line)
                continue
            ts = _history_entry_ts(line)
            if ts is not None and ts < older_than:
                removed_count += 1
                removed_bytes += len(line)
                continue
            kept.append(line)
        if not removed_count:
            return None
        return b"".join(kept) if any(line.strip() for line in kept) else b""

    if not write:
        without_stale(path.read_bytes())
        return removed_count, removed_bytes

    if rewrite_file(path, without_stale):
        try:
            if path.stat().st_size == 0:
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
    return removed_count, removed_bytes


def _prune_history_apply(path: Path, older_than: float) -> int:
    return _prune_history(path, older_than, write=True)[0]


def gc_candidates(older_than: Optional[float] = None, note=None, blocked=None) -> List[GcItem]:
    """Antigravity 的回收候选。被运行中的 App 占用的条目剔除，App 名记进
    ``blocked``（给 ``gc --force`` 决定要退出哪些 App）。"""
    surfaces = _surfaces()
    try:
        live = _live_ids(surfaces)
    except RuntimeError as exc:
        if note and any(surface.root.is_dir() for surface in surfaces):
            note(f"warning: skipped Antigravity orphan checks: {exc}")
        live = None
    items = []
    running_cache = {}
    for surface in surfaces:
        candidates = []
        if live is not None:
            candidates.extend(_cache_items(surface, live=live, on_error=note or (lambda _: None)))
            candidates.extend(
                GcItem("antigravity", category, path=path, size=dir_size(path),
                       root=surface.root / category,
                       check=partial(_sidecar_unowned, path) if category == "sidecar_data"
                       else partial(_still_gone, owners))
                for path, owners, category in _artifacts(surface) if owners.isdisjoint(live)
            )
        if older_than is not None:
            already = {item.path for item in candidates}
            implicit_dir = surface.root / "implicit"
            implicit_paths = (
                implicit_dir.glob("*.pb")
                if implicit_dir.is_dir() and not implicit_dir.is_symlink() else ()
            )
            for category, paths in (
                ("logs", _logs(surface)),
                ("crashes", (surface.root / "crashes").glob("*.log")),
                ("conversations_precompact", (surface.root / "conversations_precompact").glob("*.db*")),
                ("implicit", implicit_paths),
            ):
                for path in paths:
                    if category == "conversations_precompact" and not re.fullmatch(
                        rf"{_UUID.pattern}\.db(?:-wal|-shm)?", path.name
                    ):
                        continue
                    if category == "implicit" and not re.fullmatch(
                        rf"{_UUID.pattern}\.pb", path.name
                    ):
                        continue
                    if (
                        path not in already and not path.is_symlink()
                        and path.is_file() and older(path, older_than)
                    ):
                        candidates.append(GcItem(
                            "antigravity", category, tier="B", path=path, size=dir_size(path),
                            root=implicit_dir if category == "implicit" else None,
                            check=partial(older, path, older_than),
                        ))
            history = surface.root / "history.jsonl"
            if history not in already and not history.is_symlink() and history.is_file():
                try:
                    stale_count, stale_bytes = _prune_history(history, older_than, write=False)
                except OSError as exc:
                    if note:
                        note(f"warning: skipped {history}: {exc}")
                    stale_count, stale_bytes = 0, 0
                if stale_count:
                    candidates.append(GcItem(
                        "antigravity", "history.jsonl", tier="B", path=history,
                        count=stale_count, size=stale_bytes, root=surface.root,
                        apply=partial(_prune_history_apply, history, older_than),
                    ))
        running = {
            app for app in _affected_apps({surface: candidates})
            if running_cache.setdefault(app, safety.app_running(app))
        }
        if running:
            if blocked is not None:
                blocked.update(running)
            if note:
                note(
                    f"warning: skipped caches or files in use by {', '.join(sorted(running))}; "
                    "quit the app first or add --force"
                )
            candidates = [item for item in candidates if running.isdisjoint(_item_apps(surface, item))]
        items.extend(candidates)
    tmp_override = os.environ.get("ANTIGRAVITY_TMP_DIR")
    if older_than is not None and (tmp_override or not os.environ.get("ANTIGRAVITY_GEMINI_DIR")):
        scratch = Path(tmp_override or "/tmp")
        for path in scratch.glob("agy_browser_recordings_*"):
            if older(path, older_than):
                items.append(GcItem(
                    "antigravity", "recordings", tier="B", path=path, size=dir_size(path), root=scratch,
                    check=partial(older, path, older_than),
                ))
    return items


def refresh_desktop(*, restart_app: bool = False, note=print) -> None:
    surfaces = _surfaces()
    with ExitStack() as stack:
        stopped = set()
        if restart_app:
            safety.quit_apps({s.app for s in surfaces if s.app}, True, "--restart-app", stack, note, stopped)
        live = _live_ids(surfaces)
        groups = {s: list(_cache_items(s, live=live)) for s in surfaces}
        safety.quit_apps(_affected_apps(groups), False, "--restart-app", stack, note, stopped)
        items = [item for group in groups.values() for item in group]
        _check_holders(items, False, note)
        removed = 0
        for item in items:
            if _apply(item, note):
                removed += item.count
                note(f"{item.db or item.path}: removed {item.count} stale entries")
        note(f"result: OK — removed {removed} stale Antigravity entries")

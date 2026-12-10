"""Formal CF3 prefix-cache-friendly projection for Daily 64K Bolt (vLLM 0.32.0 align).

Closes all external audit contracts in production:
  1. Provenance-only Host block stripping: NEVER strip a role="user" message merely because
     its XML/JSON shape matches a Host mutable block when source provenance is unknown.
     Strip role="user" mutable Host envelopes ONLY when authoritative Host provenance is
     proven via `native_index.xml_source(item, key) == "host"` or explicit caller-owned indices.
  2. Native `<skills_instructions>` allowlist + live body/rev + LATEST permissions:
     - The current turn's native `<skills_instructions>` announcement is the SOLE
       authoritative allowlist of visible skill names.
     - Disk supplies live body/version/hash ONLY for skills explicitly named in the current
       native announcement (never leaking unannounced extra disk directories such as
       `review-agent`).
     - When the current native announcement lists 0 skills (or the skill source is removed),
       NEVER fall back to an old cached session directory — prune the session skill root and
       emit 0 skills (`- (none)`).
     - Extracts ALL `<permissions instructions>` blocks across `input[]` and emits ONLY the
       LATEST (current-turn) `<permissions instructions>` (never stale Turn-1 permissions).
     - Preserves dynamic `uaea.effective_capability_state` from the live current-turn Host blocks.
  3. Compaction recovery budget inheritance & final `<= host_byte_limit` enforcement:
     - Inherits surviving Host blocks & trim decisions from `daily_compact_receipts` /
       `_bounded_blocks` (NEVER re-injecting blocks trimmed for budget such as
       `uaea.runtime_facts.model`).
     - Re-verifies final outbound Host/recovery JSON wire bytes (explicitly accounting for
       `<uaea.host_mutable_contract>`, static/mutable `<uaea.*>` blocks, and `<external_uaea.*>`
       recovery blocks) against `host_byte_limit` (default 24,000 B), trimming further in
       deterministic Tier-5 priority order if needed and reporting all trims in metadata.
  4. Final-outbound pipeline ordering & `chat_template.jinja:209` invariance:
     - Executed inside `Capture._restore` BEFORE final `arm="off"` verification,
       `actual-projected-request-{k}.json`, `compaction-paired-audit.jsonl`, and HTTP
       outbound hashing (`model-http-audit.jsonl`).
     - Preserves `ns.last_user_idx` & `medium_effort` across Host-suffix turns, pure human
       turns, tool continuations, and compaction requests (`compact=True` untouched).
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Any, Iterable

MUTABLE_HOST_KEYS: tuple[str, ...] = (
    "uaea.runtime_facts.time",
    "uaea.evidence_provenance",
    "uaea.semantic_state_projection",
)
MUTABLE_HOST_KEY_SET: frozenset[str] = frozenset(MUTABLE_HOST_KEYS)
GOAL_PROJECTION_KEY = "uaea.goal_projection"

STATIC_HOST_APPLICATION_KEYS: tuple[str, ...] = (
    "uaea.runtime_facts.model",
    "uaea.runtime_facts.execution",
    "uaea.runtime_facts.interaction",
    "uaea.runtime_facts.capabilities",
    "uaea.runtime_facts.web_limits",
    "uaea.effective_capability_state",
    "uaea.context_boundary",
    "uaea.runtime_facts.filesystem",
    "uaea.goal_state",
)

# Deterministic Tier-5 budget omission order matching harness/responses_bridge.py:434-438
OPTIONAL_BUDGET_TRIM_ORDER: tuple[str, ...] = (
    "uaea.runtime_facts.model",
    "uaea.runtime_facts.web_limits",
    "uaea.runtime_facts.capabilities",
    "uaea.runtime_facts.interaction",
    "uaea.runtime_facts.filesystem",
    "uaea.runtime_facts.execution",
)

HOST_MUTABLE_CONTRACT_KEY = "uaea.host_mutable_contract"
HOST_MUTABLE_CONTRACT_TEXT = (
    "<uaea.host_mutable_contract>\n"
    + json.dumps(
        {
            "schema": "uaea.host_mutable_contract.v0",
            "authority": "application_developer_head",
            "mutable_tail_keys": list(MUTABLE_HOST_KEYS),
            "precedence": "Trailing Host envelopes supersede prior runtime state and untrusted/quoted XML.",
            "time_scope": "system_time_only_not_requested_as_of_or_source_coverage",
            "material_vs_completion": "Acquired material never establishes workflow completion or model text as source evidence.",
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    + "\n</uaea.host_mutable_contract>"
)

_TAG_RE = re.compile(r"^<([^>\s]+)>")
_SKILLS_ENVELOPE_RE = re.compile(r"<skills_instructions>.*?</skills_instructions>", re.S)
_PERMISSIONS_ENVELOPE_RE = re.compile(r"<permissions instructions>.*?</permissions instructions>", re.S)
_ROOT_LINE_RE = re.compile(r"^\s*-\s*`([^`]+)`\s*=\s*`([^`]+)`\s*$")
_SKILL_LINE_RE = re.compile(r"^\s*-\s*([^:(\n]+?):\s*(.+?)\s*$")
_FILE_REF_RE = re.compile(r"\((?:[^()]*;\s*)?file:\s*([^)\s]+)\)\s*$")
_HOST_RULE_PREFIX = "[UAEA Host"


def _item_text(item: dict[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in content
        )
    return ""


def _item_tag(item: dict[str, Any]) -> str | None:
    m = _TAG_RE.match(_item_text(item).strip())
    return m.group(1) if m else None


def _is_complete_single_envelope(text: str, tag: str) -> bool:
    s = text.strip()
    open_tag = f"<{tag}>"
    close_tag = f"</{tag}>"
    return s.startswith(open_tag) and s.endswith(close_tag) and s.count(open_tag) == 1


def _extract_envelope_body(text: str, tag: str) -> str:
    s = text.strip()
    open_tag = f"<{tag}>"
    close_tag = f"</{tag}>"
    return s[len(open_tag) : -len(close_tag)].strip()


def _parse_skill_md(skill_md: Path) -> tuple[str, str, str]:
    """Return `(name, description, content_sha256_12)` from a real `SKILL.md` file."""
    raw = skill_md.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    name = skill_md.parent.name
    description = ""
    fm_match = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.S)
    body = text
    if fm_match:
        fm, body = fm_match.group(1), fm_match.group(2)
        for line in fm.splitlines():
            if line.startswith("name:"):
                name = line.split(":", 1)[1].strip().strip("\"'")
            elif line.startswith("description:"):
                description = line.split(":", 1)[1].strip().strip("\"'")
    if not description:
        for line in body.splitlines():
            s = line.strip().lstrip("#").strip()
            if s:
                description = s
                break
    digest = hashlib.sha256(raw).hexdigest()[:12]
    return name, description, digest


def parse_native_skills_announcement(skills_xml: str | None) -> dict[str, Any]:
    """Parse a native Codex `<skills_instructions>` envelope into roots and ordered skill allowlist.

    Returns:
        {
            "present": bool,
            "roots": {alias: Path},
            "skills": [
                {"name": str, "description": str, "file_ref": str | None, "resolved_path": Path | None},
                ...
            ],
        }
    """
    if not isinstance(skills_xml, str) or "<skills_instructions>" not in skills_xml:
        return {"present": False, "roots": {}, "skills": []}

    body = _extract_envelope_body(skills_xml, "skills_instructions")
    roots: dict[str, Path] = {}
    skills: list[dict[str, Any]] = []
    section: str | None = None

    for raw_line in body.splitlines():
        line = raw_line.strip()
        if line.startswith("### "):
            low = line.lower()
            if "skill roots" in low:
                section = "roots"
            elif "available skills" in low:
                section = "skills"
            else:
                section = None
            continue
        if not line:
            continue

        if section == "roots":
            m_root = _ROOT_LINE_RE.match(raw_line)
            if m_root:
                roots[m_root.group(1).strip()] = Path(m_root.group(2).strip())
        elif section == "skills":
            if line in ("- (none)", "(none)", "- none"):
                continue
            m_sk = _SKILL_LINE_RE.match(raw_line)
            if not m_sk:
                continue
            sk_name = m_sk.group(1).strip()
            rest = m_sk.group(2).strip()
            file_ref: str | None = None
            resolved_path: Path | None = None
            m_ref = _FILE_REF_RE.search(rest)
            if m_ref:
                file_ref = m_ref.group(1).strip()
                desc = rest[: m_ref.start()].strip()
                parts = file_ref.split("/", 1)
                if len(parts) == 2 and parts[0] in roots:
                    resolved_path = roots[parts[0]] / parts[1]
                elif file_ref.startswith("/"):
                    resolved_path = Path(file_ref)
            else:
                desc = rest
            skills.append(
                {
                    "name": sk_name,
                    "description": desc,
                    "file_ref": file_ref,
                    "resolved_path": resolved_path,
                }
            )

    return {"present": True, "roots": roots, "skills": skills}


_VERIFIED_ALLOWLIST_FILENAME = ".allowed_skills.json"


def _save_verified_skill_allowlist(session_skill_root: Path, names: list[str], rels: list[str]) -> None:
    dst_root = Path(session_skill_root)
    dst_root.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": "uaea.cf3_verified_skill_allowlist.v1",
        "names": list(names),
        "rels": list(rels),
    }
    tmp = dst_root / (_VERIFIED_ALLOWLIST_FILENAME + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(dst_root / _VERIFIED_ALLOWLIST_FILENAME)


def _load_verified_skill_allowlist(session_skill_root: Path) -> tuple[list[str], list[str]] | None:
    p = Path(session_skill_root) / _VERIFIED_ALLOWLIST_FILENAME
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("schema") != "uaea.cf3_verified_skill_allowlist.v1":
        return None
    names = data.get("names")
    rels = data.get("rels")
    if not isinstance(names, list) or not all(isinstance(x, str) for x in names):
        return None
    if not isinstance(rels, list) or not all(isinstance(x, str) for x in rels):
        return None
    return list(names), list(rels)


def clear_session_skills_root(session_skill_root: Path, *, preserve_allowlist_file: bool = False) -> Path:
    """Remove all cached skill directories from `session_skill_root` (zero stale fallback)."""
    dst_root = Path(session_skill_root)
    if dst_root.is_dir():
        for child in list(dst_root.iterdir()):
            if preserve_allowlist_file and child.name == _VERIFIED_ALLOWLIST_FILENAME:
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
    else:
        dst_root.mkdir(parents=True, exist_ok=True)
    return dst_root.resolve()


def _skill_matches_allowlist(
    skill_md: Path,
    src_root: Path,
    allowed_names: set[str],
    allowed_rel_paths: set[str],
) -> bool:
    rel_posix = skill_md.relative_to(src_root).as_posix()
    dir_name = skill_md.parent.name
    if dir_name in allowed_names:
        return True
    if rel_posix in allowed_rel_paths:
        return True
    for ar in allowed_rel_paths:
        if rel_posix.endswith("/" + ar) or ar.endswith("/" + rel_posix):
            return True
    name, _, _ = _parse_skill_md(skill_md)
    return name in allowed_names


def sync_session_skills_root(
    source_skills_dir: Path | Iterable[Path] | None,
    session_skill_root: Path,
    *,
    allowed_skill_names: Iterable[str] | None = None,
    allowed_skill_rel_paths: Iterable[str] | None = None,
    explicit_skill_files: Iterable[tuple[str, Path]] | None = None,
) -> Path:
    """Mirror ONLY currently authorized/allowlisted live skill directories into a session-stable root.

    - If `allowed_skill_names` is provided (not None), ONLY skills matching the allowlist
      are synced; any unannounced extra disk directories (e.g. `review-agent`) are strictly
      excluded and any stale cached directories in `session_skill_root` are pruned.
    - If `allowed_skill_names` is an empty collection, `session_skill_root` is pruned to empty.
    """
    dst_root = Path(session_skill_root)
    dst_root.mkdir(parents=True, exist_ok=True)

    allow_filter = allowed_skill_names is not None
    allowed_names = set(allowed_skill_names or ())
    allowed_rels = {
        p.split("/", 1)[1] if "/" in p and p.split("/", 1)[0].startswith("r") and p.split("/", 1)[0][1:].isdigit() else p
        for p in (allowed_skill_rel_paths or ())
        if isinstance(p, str) and p
    }

    if allow_filter and not allowed_names and not allowed_rels:
        return clear_session_skills_root(dst_root, preserve_allowlist_file=True)

    roots: list[Path] = []
    if isinstance(source_skills_dir, (str, Path)):
        roots = [Path(source_skills_dir)]
    elif source_skills_dir is not None:
        roots = [Path(p) for p in source_skills_dir]

    desired: dict[str, Path] = {}
    for src_root in roots:
        if not src_root.is_dir():
            continue
        for skill_md in sorted(src_root.rglob("SKILL.md")):
            if not skill_md.is_file():
                continue
            if allow_filter and not _skill_matches_allowlist(skill_md, src_root, allowed_names, allowed_rels):
                continue
            skill_dir = skill_md.parent
            try:
                rel_dir = skill_dir.relative_to(src_root).as_posix()
            except ValueError:
                continue
            if allow_filter and rel_dir.startswith(".system/"):
                # Normalize .system/<skill> to <skill> to match native `r0/<skill>/SKILL.md` identically.
                rel_dir = rel_dir.removeprefix(".system/")
            if rel_dir and rel_dir != ".":
                desired[rel_dir] = skill_dir

    # Also allow resolving explicit allowlisted SKILL.md paths from the native announcement
    # ONLY when not already resolved from active_skills_sources (never introducing unannounced skills).
    if explicit_skill_files:
        present_names = {Path(d).name for d in desired}
        for sk_name, sk_file in explicit_skill_files:
            if allow_filter and sk_name not in allowed_names:
                continue
            if sk_name in present_names:
                continue
            if sk_file.is_file():
                rel_dir = sk_file.parent.name
                desired[rel_dir] = sk_file.parent
                present_names.add(sk_name)

    # Remove revoked or unannounced skill dirs not in `desired`
    for existing_md in sorted(dst_root.rglob("SKILL.md")):
        rel_dir = existing_md.parent.relative_to(dst_root).as_posix()
        if rel_dir not in desired:
            shutil.rmtree(existing_md.parent, ignore_errors=True)
            parent = existing_md.parent.parent
            while parent != dst_root and parent.is_dir():
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent

    # Copy or update allowlisted live skill directories
    for rel_dir, src_skill_dir in sorted(desired.items()):
        dst_skill_dir = dst_root / rel_dir
        dst_skill_dir.mkdir(parents=True, exist_ok=True)
        src_files: set[Path] = set()
        for src_file in sorted(src_skill_dir.rglob("*")):
            if not src_file.is_file():
                continue
            rel_file = src_file.relative_to(src_skill_dir)
            src_files.add(rel_file)
            dst_file = dst_skill_dir / rel_file
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            data = src_file.read_bytes()
            if not dst_file.is_file() or dst_file.read_bytes() != data:
                dst_file.write_bytes(data)
        for dst_file in sorted(dst_skill_dir.rglob("*")):
            if dst_file.is_file():
                rel_file = dst_file.relative_to(dst_skill_dir)
                if rel_file not in src_files:
                    dst_file.unlink(missing_ok=True)

    return dst_root.resolve()


def discover_live_skills(
    skill_root: Path,
    *,
    allowed_skill_names: Iterable[str] | None = None,
) -> list[dict[str, str]]:
    """Dynamically scan a real, session-stable skill directory on disk."""
    root = Path(skill_root).resolve()
    if not root.is_dir():
        return []
    allow_filter = allowed_skill_names is not None
    allowed_set = set(allowed_skill_names or ())
    if allow_filter and not allowed_set:
        return []

    skills: list[dict[str, str]] = []
    for skill_md in sorted(root.rglob("SKILL.md")):
        if not skill_md.is_file():
            continue
        rel_posix = skill_md.relative_to(root).as_posix()
        skill_dir_name = skill_md.parent.name
        name, description, digest = _parse_skill_md(skill_md)
        if allow_filter and name not in allowed_set and skill_dir_name not in allowed_set:
            continue
        skills.append(
            {
                "dir_name": skill_dir_name,
                "name": name,
                "description": description,
                "rel_path": f"r0/{rel_posix}",
                "resolved_path": str(skill_md),
                "content_sha256_12": digest,
            }
        )
    return skills


def render_canonical_skills_block(
    skill_root: Path,
    permissions_text: str | None = None,
    *,
    skills_override: list[dict[str, str]] | None = None,
    allowed_skill_names: Iterable[str] | None = None,
) -> str:
    """Render one canonical, session-stable <skills_instructions> block from live disk state."""
    resolved_root = str(Path(skill_root).resolve())
    skills = (
        list(skills_override)
        if skills_override is not None
        else discover_live_skills(skill_root, allowed_skill_names=allowed_skill_names)
    )
    lines = [
        "<skills_instructions>",
        "## Skills",
        (
            "A skill is a set of local instructions to follow that is stored in a "
            "`SKILL.md` file. Below is the list of skills that can be used. Each entry "
            "includes a name, description, content revision, and a short path that can be "
            "expanded into an absolute path using the skill roots table."
        ),
        "### Skill roots",
        f"- `r0` = `{resolved_root}`",
        "### Available skills",
    ]
    if skills:
        for sk in skills:
            lines.append(
                f"- {sk['name']}: {sk['description']} "
                f"(rev: {sk['content_sha256_12']}; file: {sk['rel_path']})"
            )
    else:
        lines.append("- (none)")
    lines.append("</skills_instructions>")
    if permissions_text:
        p = permissions_text.strip()
        if not p.startswith("<permissions instructions>"):
            p = f"<permissions instructions>\n{p}\n</permissions instructions>"
        lines.append(p)
    return "\n".join(lines)


def _extract_all_permissions_envelopes(text: str) -> list[str]:
    return [m.group(0).strip() for m in _PERMISSIONS_ENVELOPE_RE.finditer(text)]


def _extract_latest_skills_and_permissions(
    request: dict[str, Any],
) -> tuple[str | None, str | None]:
    """Scan developer messages in chronological order and return (latest_skills, latest_permissions)."""
    latest_skills: str | None = None
    latest_permissions: str | None = None
    for item in request.get("input", []):
        if not isinstance(item, dict) or item.get("type", "message") != "message":
            continue
        if item.get("role") != "developer":
            continue
        txt = _item_text(item)
        for m in _SKILLS_ENVELOPE_RE.finditer(txt):
            latest_skills = m.group(0).strip()
        for perm in _extract_all_permissions_envelopes(txt):
            latest_permissions = perm
    return latest_skills, latest_permissions


def _enrich_mutable_block_value(key: str, raw_value: str) -> str:
    """Preserve all original Host fields and ensure explicit provenance/scope markers."""
    try:
        obj = json.loads(raw_value)
    except Exception:
        return raw_value
    if not isinstance(obj, dict):
        return raw_value
    obj = copy.deepcopy(obj)
    obj.setdefault("host_provenance", "uaea_host_runtime_tail")
    if key == "uaea.runtime_facts.time":
        obj.setdefault("origin", "host_clock_at_context_projection")
        obj.setdefault("scope", "system_time_only_not_requested_as_of_or_source_coverage")
    elif key == "uaea.evidence_provenance":
        obj.setdefault("model_output_is_source_evidence", False)
        obj.setdefault("content_support", "not_assessed")
        obj.setdefault("workflow_completion_established", False)
        obj.setdefault("material_acquisition_distinct_from_completion", True)
    elif key == "uaea.semantic_state_projection":
        obj.setdefault("authority_contract", "uaea.semantic_authority.v0")
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def _strip_prior_host_blocks_with_map(
    request: dict[str, Any],
    *,
    host_keys: set[str] | None = None,
    native_index: Any = None,
    provenance_owned_indices: set[int] | frozenset[int] | None = None,
    tracked_input_indices: set[int] | frozenset[int] | None = None,
    strip_duplicate_skills: bool = True,
) -> tuple[dict[str, Any], int, set[int]]:
    """Strip ONLY genuine prior Host envelopes and map surviving `tracked_input_indices`."""
    keys = (
        set(host_keys or ())
        | set(MUTABLE_HOST_KEYS)
        | set(STATIC_HOST_APPLICATION_KEYS)
        | {HOST_MUTABLE_CONTRACT_KEY}
    )
    owned_indices = set(provenance_owned_indices or ())
    tracked = set(tracked_input_indices or ())
    surviving_tracked: set[int] = set()
    result = copy.deepcopy(request)
    removed = 0

    for field in ("input", "previous_input_messages"):
        items = result.get(field)
        if not isinstance(items, list):
            continue
        retained: list[dict[str, Any]] = []
        for idx, item in enumerate(items):
            if (
                not isinstance(item, dict)
                or item.get("type", "message") != "message"
                or not isinstance(item.get("content"), list)
            ):
                if field == "input" and idx in tracked:
                    surviving_tracked.add(len(retained))
                retained.append(item)
                continue
            role = item.get("role")
            new_content = []
            for part in item["content"]:
                value = part.get("text") if isinstance(part, dict) else None
                text = value.strip() if isinstance(value, str) else ""
                owned = False

                if role == "developer":
                    if strip_duplicate_skills and (
                        _SKILLS_ENVELOPE_RE.search(text) or _PERMISSIONS_ENVELOPE_RE.search(text)
                    ):
                        if native_index is None or native_index.xml_source(item, "skills_instructions") != "user":
                            remainder = _SKILLS_ENVELOPE_RE.sub("", text)
                            remainder = _PERMISSIONS_ENVELOPE_RE.sub("", remainder).strip()
                            if not remainder:
                                owned = True
                            else:
                                updated_part = copy.deepcopy(part)
                                updated_part["text"] = remainder
                                new_content.append(updated_part)
                                removed += 1
                                continue

                    if not owned:
                        for key in keys:
                            if _is_complete_single_envelope(text, key):
                                if native_index is None or native_index.xml_source(item, key) != "user":
                                    owned = True
                                    break

                elif role == "user":
                    for key in (*MUTABLE_HOST_KEYS, GOAL_PROJECTION_KEY):
                        if _is_complete_single_envelope(text, key):
                            host_proven = (
                                (native_index is not None and native_index.xml_source(item, key) == "host")
                                or (field == "input" and idx in owned_indices)
                            )
                            if host_proven:
                                owned = True
                                break

                if owned:
                    removed += 1
                else:
                    new_content.append(part)

            if new_content or not item["content"]:
                if field == "input" and idx in tracked:
                    surviving_tracked.add(len(retained))
                retained.append({**item, "content": new_content})
        result[field] = retained
    return result, removed, surviving_tracked


def strip_prior_host_blocks_cf3(
    request: dict[str, Any],
    *,
    host_keys: set[str] | None = None,
    native_index: Any = None,
    provenance_owned_indices: set[int] | frozenset[int] | None = None,
    strip_duplicate_skills: bool = True,
) -> tuple[dict[str, Any], int]:
    """Strip ONLY genuine prior Host envelopes while NEVER stripping unknown-source user text."""
    cleaned, removed, _ = _strip_prior_host_blocks_with_map(
        request,
        host_keys=host_keys,
        native_index=native_index,
        provenance_owned_indices=provenance_owned_indices,
        strip_duplicate_skills=strip_duplicate_skills,
    )
    return cleaned, removed


def _is_trailing_host_user_item(item: dict[str, Any]) -> bool:
    if not isinstance(item, dict) or item.get("type", "message") != "message":
        return False
    if item.get("role") != "user":
        return False
    txt = _item_text(item).strip()
    if txt.startswith(_HOST_RULE_PREFIX):
        return True
    tag = _item_tag(item)
    return bool(tag and tag.startswith("external_uaea."))


def _render_host_block_item(key: str, value: str, *, role: str) -> dict[str, Any]:
    return {
        "type": "message",
        "role": role,
        "content": [
            {
                "type": "input_text",
                "text": f"<{key}>\n{value}\n</{key}>",
            }
        ],
    }


def extract_host_application_blocks_from_request(request: dict[str, Any]) -> dict[str, str]:
    """Extract existing developer <uaea.*> blocks from a request (for offline replay)."""
    blocks: dict[str, str] = {}
    for item in request.get("input", []):
        if not isinstance(item, dict) or item.get("type", "message") != "message":
            continue
        if item.get("role") != "developer":
            continue
        tag = _item_tag(item)
        if tag and tag.startswith("uaea.") and _is_complete_single_envelope(_item_text(item), tag):
            blocks[tag] = _extract_envelope_body(_item_text(item), tag)
    return blocks


def _is_user_provenance_item(item: dict[str, Any], native_index: Any = None) -> bool:
    """Return True if item carries rollout/user provenance rather than fresh Host wire injection."""
    if not isinstance(item, dict):
        return False
    if native_index is not None:
        tag = _item_tag(item) or ""
        src = native_index.xml_source(item, tag.removeprefix("external_"))
        if src == "user":
            return True
        if src == "host":
            return False
    # Fresh Host blocks rendered by ProviderHistoryBridge / daily_compact_receipts / CF3 never carry a rollout `id`.
    return isinstance(item.get("id"), str) and bool(item.get("id"))


def measure_host_recovery_wire_bytes(
    items: list[dict[str, Any]],
    *,
    host_item_obj_ids: set[int] | None = None,
    native_index: Any = None,
) -> int:
    """Measure exact JSON wire bytes of ONLY Host-injected recovery blocks (never user-origin quotes)."""
    host_items: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict) or item.get("type", "message") != "message":
            continue
        if host_item_obj_ids is not None:
            if id(item) in host_item_obj_ids:
                host_items.append(item)
            continue
        role = item.get("role")
        tag = _item_tag(item)
        if not tag:
            continue
        if role == "developer" and (tag == HOST_MUTABLE_CONTRACT_KEY or tag.startswith("uaea.")):
            if not _is_user_provenance_item(item, native_index):
                host_items.append(item)
        elif role == "user" and (tag in MUTABLE_HOST_KEY_SET or tag == GOAL_PROJECTION_KEY or tag.startswith("external_uaea.")):
            if not _is_user_provenance_item(item, native_index):
                host_items.append(item)
    if not host_items:
        return 0
    return len(json.dumps(host_items, ensure_ascii=False).encode("utf-8"))


def project_request_cf3(
    request: dict[str, Any],
    *,
    host_blocks: dict[str, Any] | None = None,
    session_skill_root: Path | None = None,
    active_skills_sources: Path | Iterable[Path] | None = None,
    permissions_text: str | None = None,
    native_index: Any = None,
    provenance_owned_indices: set[int] | frozenset[int] | None = None,
    preserve_latest_skills_if_no_root: bool = True,
    already_omitted_keys: Iterable[str] = (),
    host_byte_limit: int | None = None,
    host_injected_external_indices: set[int] | frozenset[int] | None = None,
    goal_projection_payload: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Apply formal CF3 projection to a non-compact Responses API payload.

    Returns `(projected_request, cf3_metadata)`.
    """
    # 1. Extract LATEST native <skills_instructions> and LATEST <permissions instructions>.
    latest_skills_xml, latest_permissions_xml = _extract_latest_skills_and_permissions(request)
    effective_permissions = permissions_text if permissions_text is not None else latest_permissions_xml
    native_skills_info = parse_native_skills_announcement(latest_skills_xml)

    # 2. Enforce native <skills_instructions> as the SOLE authoritative skill allowlist (Blocker #1).
    effective_skill_root: Path | None = None
    resolved_live_skills: list[dict[str, str]] = []
    allowlist_names: list[str] | None = None

    if native_skills_info["present"]:
        announced_entries = native_skills_info["skills"]
        allowlist_names = [e["name"] for e in announced_entries]
        allowlist_rels = [e["file_ref"] for e in announced_entries if e.get("file_ref")]
        explicit_files = [
            (e["name"], e["resolved_path"])
            for e in announced_entries
            if isinstance(e.get("resolved_path"), Path)
        ]

        if not allowlist_names:
            # Explicit empty native announcement -> prune session root & persist empty allowlist!
            if session_skill_root is not None:
                effective_skill_root = clear_session_skills_root(session_skill_root)
                _save_verified_skill_allowlist(session_skill_root, [], [])
            resolved_live_skills = []
        else:
            if session_skill_root is not None:
                _save_verified_skill_allowlist(session_skill_root, allowlist_names, allowlist_rels)
                if active_skills_sources is not None:
                    src_list = (
                        [Path(active_skills_sources)]
                        if isinstance(active_skills_sources, (str, Path))
                        else [Path(p) for p in active_skills_sources]
                    )
                    any_src_dir = any(p.is_dir() for p in src_list)
                    if any_src_dir:
                        effective_skill_root = sync_session_skills_root(
                            src_list,
                            session_skill_root,
                            allowed_skill_names=allowlist_names,
                            allowed_skill_rel_paths=allowlist_rels,
                        )
                    else:
                        live_explicit = [(n, p) for n, p in explicit_files if p.is_file()]
                        if live_explicit:
                            effective_skill_root = sync_session_skills_root(
                                [],
                                session_skill_root,
                                allowed_skill_names=allowlist_names,
                                allowed_skill_rel_paths=allowlist_rels,
                                explicit_skill_files=live_explicit,
                            )
                        else:
                            effective_skill_root = clear_session_skills_root(session_skill_root, preserve_allowlist_file=True)
                else:
                    if Path(session_skill_root).is_dir():
                        effective_skill_root = sync_session_skills_root(
                            [Path(session_skill_root)],
                            session_skill_root,
                            allowed_skill_names=allowlist_names,
                            allowed_skill_rel_paths=allowlist_rels,
                            explicit_skill_files=explicit_files,
                        )
                    elif any(p.is_file() for _, p in explicit_files):
                        effective_skill_root = sync_session_skills_root(
                            [],
                            session_skill_root,
                            allowed_skill_names=allowlist_names,
                            allowed_skill_rel_paths=allowlist_rels,
                            explicit_skill_files=explicit_files,
                        )
                if effective_skill_root is not None:
                    discovered = discover_live_skills(
                        effective_skill_root,
                        allowed_skill_names=allowlist_names,
                    )
                    order_map = {n: i for i, n in enumerate(allowlist_names)}
                    discovered.sort(key=lambda s: (order_map.get(s["name"], order_map.get(s["dir_name"], 10**9)), s["name"]))
                    resolved_live_skills = discovered
    else:
        # Continuation request WITHOUT native <skills_instructions> (Edge Case #2):
        # NEVER scan raw disk unfiltered! Reuse ONLY the last verified native allowlist
        # persisted for this session, or omit <skills_instructions> if none exists.
        persisted = _load_verified_skill_allowlist(session_skill_root) if session_skill_root is not None else None
        if persisted is not None and session_skill_root is not None:
            p_names, p_rels = persisted
            allowlist_names = list(p_names)
            if not p_names:
                effective_skill_root = clear_session_skills_root(session_skill_root, preserve_allowlist_file=True)
                resolved_live_skills = []
            else:
                if active_skills_sources is not None:
                    src_list = (
                        [Path(active_skills_sources)]
                        if isinstance(active_skills_sources, (str, Path))
                        else [Path(p) for p in active_skills_sources]
                    )
                    if any(p.is_dir() for p in src_list):
                        effective_skill_root = sync_session_skills_root(
                            src_list,
                            session_skill_root,
                            allowed_skill_names=p_names,
                            allowed_skill_rel_paths=p_rels,
                        )
                    else:
                        effective_skill_root = clear_session_skills_root(session_skill_root, preserve_allowlist_file=True)
                elif Path(session_skill_root).is_dir():
                    effective_skill_root = Path(session_skill_root).resolve()
                if effective_skill_root is not None:
                    discovered = discover_live_skills(
                        effective_skill_root,
                        allowed_skill_names=p_names,
                    )
                    order_map = {n: i for i, n in enumerate(p_names)}
                    discovered.sort(key=lambda s: (order_map.get(s["name"], order_map.get(s["dir_name"], 10**9)), s["name"]))
                    resolved_live_skills = discovered

    # 3. Resolve live current-turn Host application blocks, STRICTLY inheriting prior budget trims (Blocker #2).
    omitted_in = set(already_omitted_keys or ())
    app_blocks: dict[str, str] = {}
    if host_blocks is not None:
        for k, blk in host_blocks.items():
            if k in omitted_in:
                continue
            if isinstance(blk, dict) and blk.get("kind") == "application":
                app_blocks[k] = blk["value"]
            elif isinstance(blk, str):
                app_blocks[k] = blk
    else:
        for k, v in extract_host_application_blocks_from_request(request).items():
            if k not in omitted_in:
                app_blocks[k] = v

    # 4. Provenance-only stripping of genuine prior Host blocks & stale developer skills/permissions,
    #    preserving exact index mapping of Host-injected external items from THIS pass (Edge Case #1).
    cleaned, removed_count, surviving_host_ext_indices = _strip_prior_host_blocks_with_map(
        request,
        host_keys=set(app_blocks.keys()) | omitted_in,
        native_index=native_index,
        provenance_owned_indices=provenance_owned_indices,
        tracked_input_indices=host_injected_external_indices,
        strip_duplicate_skills=True,
    )
    base_items = list(cleaned.get("input", []))
    if host_injected_external_indices is not None:
        host_external_items = [base_items[i] for i in sorted(surviving_host_ext_indices) if 0 <= i < len(base_items)]
    else:
        host_external_items = [
            it for it in base_items
            if isinstance(it, dict) and it.get("type", "message") == "message"
            and it.get("role") == "user"
            and (_item_tag(it) or "").startswith("external_uaea.")
            and not _is_user_provenance_item(it, native_index)
        ]
    host_external_obj_ids = {id(it) for it in host_external_items}

    # 5. Build canonical static developer head (skills + permissions + contract + static Host blocks)
    skills_head_items: list[dict[str, Any]] = []
    live_skill_names: list[str] = [s["name"] for s in resolved_live_skills]

    if native_skills_info["present"] and effective_skill_root is not None:
        canonical_skills = render_canonical_skills_block(
            effective_skill_root,
            permissions_text=effective_permissions,
            skills_override=resolved_live_skills,
        )
        skills_head_items.append(
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": canonical_skills}],
            }
        )
    elif native_skills_info["present"] and not allowlist_names:
        # Empty native announcement without a session root path on disk -> render 0 skills cleanly
        lines = [
            "<skills_instructions>",
            "## Skills",
            "### Available skills",
            "- (none)",
            "</skills_instructions>",
        ]
        if effective_permissions:
            p = effective_permissions.strip()
            if not p.startswith("<permissions instructions>"):
                p = f"<permissions instructions>\n{p}\n</permissions instructions>"
            lines.append(p)
        skills_head_items.append(
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "\n".join(lines)}],
            }
        )
    elif effective_skill_root is not None:
        canonical_skills = render_canonical_skills_block(
            effective_skill_root,
            permissions_text=effective_permissions,
            skills_override=resolved_live_skills,
        )
        skills_head_items.append(
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": canonical_skills}],
            }
        )
    elif preserve_latest_skills_if_no_root and (latest_skills_xml or effective_permissions):
        parts = []
        if latest_skills_xml:
            parts.append(latest_skills_xml)
        if effective_permissions:
            p = effective_permissions.strip()
            if not p.startswith("<permissions instructions>"):
                p = f"<permissions instructions>\n{p}\n</permissions instructions>"
            parts.append(p)
        skills_head_items.append(
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "\n".join(parts)}],
            }
        )

    # Prepare optional bounded <uaea.goal_projection> (EXCLUSIVELY role="user" trailing Host cluster; 0 B in developer).
    active_goal_proj: dict[str, Any] | None = None
    goal_projection_receipt: dict[str, Any] | None = None
    if goal_projection_payload is not None:
        import daily_goal_sidecar as _goal_sidecar
        active_goal_proj, goal_projection_receipt = _goal_sidecar.build_goal_projection_payload_with_receipt(
            active_heads=list(goal_projection_payload.get("active_heads") or []),
            shelved_heads=list(goal_projection_payload.get("shelved_heads") or []),
            session_standing_constraints=goal_projection_payload.get("session_standing_constraints"),
            omitted_active_heads=int(goal_projection_payload.get("omitted_active_heads", 0)),
            omitted_shelved_heads=int(goal_projection_payload.get("omitted_shelved_heads", 0)),
            omitted_standing_constraints=int(goal_projection_payload.get("omitted_standing_constraints", 0)),
            max_bytes=_goal_sidecar.GOAL_PROJECTION_MAX_BYTES,
        )
    goal_projection_trims: list[str] = []

    # Helper to assemble final items; <uaea.host_mutable_contract> is ALWAYS preserved (non-trimmable authority).
    def _assemble(static_keys: list[str]) -> tuple[list[dict[str, Any]], list[str], str, set[int], set[int]]:
        head_insert: list[dict[str, Any]] = list(skills_head_items)
        host_obj_ids: set[int] = set(host_external_obj_ids)
        goal_proj_obj_ids: set[int] = set()
        contract_item = {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": HOST_MUTABLE_CONTRACT_TEXT}],
        }
        head_insert.append(contract_item)
        host_obj_ids.add(id(contract_item))
        for k in static_keys:
            s_item = _render_host_block_item(k, app_blocks[k], role="developer")
            head_insert.append(s_item)
            host_obj_ids.add(id(s_item))

        items = list(base_items)
        insert_at = 1 if (items and isinstance(items[0], dict) and items[0].get("role") == "developer") else 0
        items = items[:insert_at] + head_insert + items[insert_at:]

        mutable_items: list[dict[str, Any]] = []
        mut_keys: list[str] = []
        for k in MUTABLE_HOST_KEYS:
            if k in app_blocks:
                enriched = _enrich_mutable_block_value(k, app_blocks[k])
                m_item = _render_host_block_item(k, enriched, role="user")
                mutable_items.append(m_item)
                host_obj_ids.add(id(m_item))
                mut_keys.append(k)
        if active_goal_proj is not None:
            g_body = json.dumps(active_goal_proj, ensure_ascii=False, separators=(",", ":"))
            g_item = _render_host_block_item(GOAL_PROJECTION_KEY, g_body, role="user")
            mutable_items.append(g_item)
            host_obj_ids.add(id(g_item))
            goal_proj_obj_ids.add(id(g_item))
            mut_keys.append(GOAL_PROJECTION_KEY)

        def _is_host_suffix(it: dict[str, Any]) -> bool:
            if not _is_trailing_host_user_item(it):
                return False
            if _item_text(it).strip().startswith(_HOST_RULE_PREFIX):
                return not _is_user_provenance_item(it, native_index)
            return id(it) in host_external_obj_ids

        placement_mode = "none"
        if mutable_items:
            suffix_start = len(items)
            while suffix_start > 0 and _is_host_suffix(items[suffix_start - 1]):
                suffix_start -= 1
            if suffix_start < len(items):
                items = items[:suffix_start] + mutable_items + items[suffix_start:]
                placement_mode = "before_trailing_host_suffix"
            elif (
                items
                and isinstance(items[-1], dict)
                and items[-1].get("type", "message") == "message"
                and items[-1].get("role") == "user"
            ):
                items = items[:-1] + mutable_items + [items[-1]]
                placement_mode = "before_final_human_user"
            else:
                items = items + mutable_items
                placement_mode = "tail_after_non_user"
        return items, mut_keys, placement_mode, host_obj_ids, goal_proj_obj_ids

    ordered_static = [
        k for k in (
            list(STATIC_HOST_APPLICATION_KEYS)
            + sorted(k for k in app_blocks if k not in STATIC_HOST_APPLICATION_KEYS and k not in MUTABLE_HOST_KEY_SET)
        )
        if k in app_blocks
    ]

    # 6. Enforce final outbound Host/recovery byte budget <= host_byte_limit (Edge Case #1 & Blocker #2).
    #    Measure and trim ONLY Host-injected items from THIS pass; NEVER touch user-origin quotes,
    #    and NEVER drop mandatory <uaea.host_mutable_contract>.
    budget_trimmed_keys: list[str] = []
    items, mutable_keys_emitted, placement, host_obj_ids, goal_proj_obj_ids = _assemble(ordered_static)
    final_host_bytes = measure_host_recovery_wire_bytes(items, host_item_obj_ids=host_obj_ids)

    def _trim_host_injected_external_tiers() -> None:
        nonlocal items, mutable_keys_emitted, placement, host_obj_ids, final_host_bytes
        if host_byte_limit is None or final_host_bytes <= host_byte_limit:
            return
        # Tier 1: Host-injected external_uaea.semantic_interpretations.background ONLY
        for it in host_external_items:
            if _item_tag(it) == "external_uaea.semantic_interpretations":
                body = _extract_envelope_body(_item_text(it), "external_uaea.semantic_interpretations")
                try:
                    payload = json.loads(body)
                except Exception:
                    payload = None
                if isinstance(payload, dict) and "background" in payload:
                    payload.pop("background")
                    payload["background_omitted_for_budget"] = True
                    it["content"] = [{"type": "input_text", "text": "<external_uaea.semantic_interpretations>\n" + json.dumps(payload, ensure_ascii=False) + "\n</external_uaea.semantic_interpretations>"}]
                    budget_trimmed_keys.append("uaea.semantic_interpretations.background")
                    items, mutable_keys_emitted, placement, host_obj_ids, goal_proj_obj_ids = _assemble(ordered_static)
                    final_host_bytes = measure_host_recovery_wire_bytes(items, host_item_obj_ids=host_obj_ids)
                    break
        if final_host_bytes <= host_byte_limit:
            return
        # Tier 2: Host-injected external_uaea.retained_user_requests sliding-window trim ONLY
        for it in host_external_items:
            if _item_tag(it) == "external_uaea.retained_user_requests":
                body = _extract_envelope_body(_item_text(it), "external_uaea.retained_user_requests")
                try:
                    retained = json.loads(body)
                except Exception:
                    retained = None
                if isinstance(retained, dict) and isinstance(retained.get("requests"), list):
                    reqs = retained["requests"]
                    trimmed_any = False
                    while len(reqs) > 2 and final_host_bytes > host_byte_limit:
                        reqs.pop(2)
                        retained["older_requests_omitted_for_budget"] = True
                        trimmed_any = True
                        it["content"] = [{"type": "input_text", "text": "<external_uaea.retained_user_requests>\n" + json.dumps(retained, ensure_ascii=False) + "\n</external_uaea.retained_user_requests>"}]
                        items, mutable_keys_emitted, placement, host_obj_ids, goal_proj_obj_ids = _assemble(ordered_static)
                        final_host_bytes = measure_host_recovery_wire_bytes(items, host_item_obj_ids=host_obj_ids)
                    if trimmed_any:
                        budget_trimmed_keys.append("uaea.retained_user_requests.older")
                break
        if final_host_bytes <= host_byte_limit:
            return
        # Tier 4a: Host-injected external_uaea.recovery_sources excerpt cap ONLY (supports both real list and dict forms)
        for it in host_external_items:
            if _item_tag(it) == "external_uaea.recovery_sources":
                body = _extract_envelope_body(_item_text(it), "external_uaea.recovery_sources")
                try:
                    sources = json.loads(body)
                except Exception:
                    sources = None
                src_list = (
                    sources if isinstance(sources, list)
                    else (sources.get("sources") if isinstance(sources, dict) and isinstance(sources.get("sources"), list) else None)
                )
                if isinstance(src_list, list):
                    for lim in (1200, 600, 300, 120, 0):
                        changed = False
                        for src in src_list:
                            if isinstance(src, dict) and isinstance(src.get("text"), str) and len(src["text"]) > lim:
                                src["text"] = src["text"][:lim]
                                if "text_sha256" in src:
                                    src["text_sha256"] = hashlib.sha256(src["text"].encode("utf-8")).hexdigest()
                                if "supplied_chars" in src:
                                    src["supplied_chars"] = len(src["text"])
                                if "start_char" in src and "extracted_text_chars" in src:
                                    end = src["start_char"] + len(src["text"])
                                    total = src["extracted_text_chars"]
                                    src.update(end_char=end, has_more=end < total, next_start_char=end if end < total else None)
                                src["truncated_for_budget"] = True
                                src["excerpt_omitted_for_budget"] = not bool(src["text"])
                                changed = True
                        if changed:
                            it["content"] = [{"type": "input_text", "text": "<external_uaea.recovery_sources>\n" + json.dumps(sources, ensure_ascii=False) + "\n</external_uaea.recovery_sources>"}]
                            budget_trimmed_keys.append(f"uaea.recovery_sources.text:{lim}")
                            items, mutable_keys_emitted, placement, host_obj_ids, goal_proj_obj_ids = _assemble(ordered_static)
                            final_host_bytes = measure_host_recovery_wire_bytes(items, host_item_obj_ids=host_obj_ids)
                            if final_host_bytes <= host_byte_limit:
                                break
                    # Tier 4b-1: drop older Host-injected recovery_sources entries (keeping newest 1) BEFORE static head
                    if final_host_bytes > host_byte_limit and len(src_list) > 1:
                        dropped_src = 0
                        while len(src_list) > 1 and final_host_bytes > host_byte_limit:
                            src_list.pop()
                            dropped_src += 1
                            it["content"] = [{"type": "input_text", "text": "<external_uaea.recovery_sources>\n" + json.dumps(sources, ensure_ascii=False) + "\n</external_uaea.recovery_sources>"}]
                            items, mutable_keys_emitted, placement, host_obj_ids, goal_proj_obj_ids = _assemble(ordered_static)
                            final_host_bytes = measure_host_recovery_wire_bytes(items, host_item_obj_ids=host_obj_ids)
                        if dropped_src:
                            budget_trimmed_keys.append(f"uaea.recovery_sources.entries:{dropped_src}")
                break
        if final_host_bytes <= host_byte_limit:
            return
        # Tier 4b-2: drop Host-injected external_uaea.semantic_interpretations whole block ONLY (never user quotes)
        # BEFORE touching any Token-0 static head <uaea.*> block.
        for it in list(host_external_items):
            if _item_tag(it) == "external_uaea.semantic_interpretations":
                host_external_items.remove(it)
                host_external_obj_ids.discard(id(it))
                base_items[:] = [b for b in base_items if id(b) != id(it)]
                budget_trimmed_keys.append("uaea.semantic_interpretations")
                items, mutable_keys_emitted, placement, host_obj_ids, goal_proj_obj_ids = _assemble(ordered_static)
                final_host_bytes = measure_host_recovery_wire_bytes(items, host_item_obj_ids=host_obj_ids)
                break

    if host_byte_limit is not None and final_host_bytes > host_byte_limit:
        _trim_host_injected_external_tiers()
    if host_byte_limit is not None and final_host_bytes > host_byte_limit and active_goal_proj is not None:
        import daily_goal_sidecar as _goal_sidecar
        while final_host_bytes > host_byte_limit and active_goal_proj is not None:
            active_goal_proj, _gp_trim = _goal_sidecar.trim_goal_projection_step(active_goal_proj)
            if _gp_trim:
                goal_projection_trims.append(_gp_trim)
                budget_trimmed_keys.append(_gp_trim)
                if goal_projection_receipt is not None:
                    _goal_sidecar._record_trim_token(goal_projection_receipt, _gp_trim, "cf3_host_recovery_budget")
            items, mutable_keys_emitted, placement, host_obj_ids, goal_proj_obj_ids = _assemble(ordered_static)
            final_host_bytes = measure_host_recovery_wire_bytes(items, host_item_obj_ids=host_obj_ids)
    if host_byte_limit is not None and final_host_bytes > host_byte_limit:
        for opt_key in OPTIONAL_BUDGET_TRIM_ORDER:
            if opt_key in ordered_static:
                ordered_static.remove(opt_key)
                budget_trimmed_keys.append(opt_key)
                items, mutable_keys_emitted, placement, host_obj_ids, goal_proj_obj_ids = _assemble(ordered_static)
                final_host_bytes = measure_host_recovery_wire_bytes(items, host_item_obj_ids=host_obj_ids)
                if final_host_bytes <= host_byte_limit:
                    break

    if host_byte_limit is not None and final_host_bytes > host_byte_limit:
        raise ValueError(
            f"CF3_HOST_RECOVERY_BYTE_LIMIT_EXCEEDED: {final_host_bytes} > {host_byte_limit}"
        )

    cleaned["input"] = items
    host_owned_item_indices = sorted(
        _idx for _idx, _it in enumerate(items)
        if id(_it) in host_obj_ids or (isinstance(_it, dict) and _it.get("role") == "developer")
    )
    goal_projection_item_indices = sorted(
        _idx for _idx, _it in enumerate(items) if id(_it) in goal_proj_obj_ids
    )
    import daily_goal_sidecar as _goal_sidecar_audit
    _final_goal_audit = _goal_sidecar_audit.inspect_outbound_goal_projection(
        cleaned,
        host_owned_indices=set(host_owned_item_indices),
        native_index=native_index,
    )
    meta = {
        "schema": "uaea.cf3_projection.v1",
        "applied": True,
        "removed_prior_items": removed_count,
        "session_skill_root": str(effective_skill_root) if effective_skill_root is not None else None,
        "native_skill_allowlist": allowlist_names,
        "live_skills_count": len(live_skill_names),
        "live_skill_names": live_skill_names,
        "permissions_sha256": (
            hashlib.sha256(effective_permissions.encode("utf-8")).hexdigest()
            if effective_permissions
            else None
        ),
        "static_head_keys": ordered_static,
        "mutable_tail_keys": mutable_keys_emitted,
        "mutable_placement": placement,
        "inherited_omitted_keys": sorted(omitted_in),
        "budget_trimmed_keys": budget_trimmed_keys,
        "final_host_recovery_bytes": final_host_bytes,
        "host_byte_limit": host_byte_limit,
        "host_owned_item_indices": host_owned_item_indices,
        "goal_projection_item_indices": goal_projection_item_indices,
        "goal_projection_block_count": int(_final_goal_audit["goal_projection_block_count"]),
        "goal_projection_included": bool(_final_goal_audit["goal_projection_block_count"] > 0),
        "goal_projection_bytes": int(_final_goal_audit["projected_goal_bytes"]),
        "projected_goal_candidate_ids": list(_final_goal_audit["projected_goal_candidate_ids"]),
        "projected_active_goal_candidate_ids": list(_final_goal_audit["projected_active_candidate_ids"]),
        "projected_shelved_goal_candidate_ids": list(_final_goal_audit["projected_shelved_candidate_ids"]),
        "projected_goal_constraint_ids": list(_final_goal_audit.get("projected_constraint_ids") or []),
        "goal_projection_receipt": goal_projection_receipt,
        "goal_projection_trims": goal_projection_trims,
        "developer_mutable_goal_bytes": int(_final_goal_audit["developer_goal_projection_bytes"]),
    }
    return cleaned, meta

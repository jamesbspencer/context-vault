"""In-memory MemoryStore adapter for fast unit tests without Postgres."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
import uuid

from memd import chunker, dream, temporal
from memd.errors import MemdError
from memd.policy import (
    INSTANCE_ROLES,
    TEAM_ROLES,
    TOKEN_PREFIX,
    check_display_text,
    check_entity_slug,
    check_expires_at,
    check_role,
    generate_token,
    hash_token,
    is_uuid,
    resolve_link_scopes,
    scope_visible as _scope_visible,
    visible_history,
)
from memd.search import SIM_WEIGHT, Hit
from memd.validation import TAG_MODES, check_scope, check_uuid, iso, normalize_tags, slugify


def _copy_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out["tags"] = list(row.get("tags") or [])
    return out


class FakeMemoryStore:
    """In-memory adapter implementing memd.store.MemoryStore."""

    def __init__(self, rows: list[dict[str, Any]] | None = None):
        self.rows: dict[str, dict[str, Any]] = {}
        self.history: list[dict[str, Any]] = []
        self.links: dict[tuple[str, str], str] = {}
        self.chunks: dict[str, list[tuple[chunker.Chunk, Any]]] = {}
        self.users: dict[str, dict[str, Any]] = {}
        self.teams: dict[str, dict[str, Any]] = {}
        self.team_members: dict[tuple[str, str], str] = {}
        self.tokens: dict[str, dict[str, Any]] = {}
        self.project_owners: dict[str, tuple[str | None, str | None]] = {}
        self._next_id = 1
        self._next_hist = 1
        self._now = datetime(2026, 12, 29, 0, 0, tzinfo=timezone.utc)
        for row in rows or []:
            copy = dict(row)
            copy.setdefault("id", self._alloc_id())
            copy.setdefault("status", "active")
            copy.setdefault("source", "manual")
            copy.setdefault("tags", [])
            copy.setdefault("expires_at", None)
            copy.setdefault("supersedes", None)
            copy.setdefault("created_at", self._now)
            copy.setdefault("updated_at", self._now)
            copy.setdefault("access_count", 0)
            copy.setdefault("last_accessed_at", None)
            self.rows[copy["id"]] = copy
        for row in list(self.rows.values()):
            self._relink(row["id"], row["scope"], row["body"])

    def _alloc_id(self) -> str:
        val = f"id-{self._next_id}"
        self._next_id += 1
        return val

    def _tick(self) -> datetime:
        self._now += timedelta(seconds=1)
        return self._now

    def _find_row(
        self,
        name: str,
        scope: str | None,
        *,
        scope_param: str = "scope",
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]:
        slug = slugify(name)
        if scope:
            check_scope(scope)
            for row in self.rows.values():
                if row["name"] == slug and row["scope"] == scope:
                    return row
            raise MemdError(f"no memory named '{slug}' in scope {scope}")
        matches = sorted(
            (
                r for r in self.rows.values()
                if r["name"] == slug and _scope_visible(r["scope"], allowed_scopes, owner_user_slug)
            ),
            key=lambda r: r["scope"],
        )
        if not matches:
            raise MemdError(f"no memory named '{slug}'")
        if len(matches) > 1:
            scopes = ", ".join(r["scope"] for r in matches)
            raise MemdError(f"'{slug}' exists in several scopes ({scopes}); pass {scope_param}")
        return matches[0]

    def _relink(
        self,
        mem_id: str,
        scope: str,
        body: str,
        *,
        link_scopes: tuple[str, ...] | None = None,
    ) -> None:
        self.links = {(s, d): rel for (s, d), rel in self.links.items() if s != mem_id}
        target_map = dream.parse_links(body)
        allowed = link_scopes if link_scopes is not None else (scope, "global")
        for target, relation in target_map.items():
            candidates = [
                r for r in self.rows.values() if r["name"] == target and r["scope"] in allowed
            ]
            if not candidates:
                continue
            candidates.sort(key=lambda r: allowed.index(r["scope"]))
            dst = candidates[0]
            if dst["id"] != mem_id:
                self.links[(mem_id, dst["id"])] = relation

    def _link_mentions(self, mem_id: str, scope: str, name: str) -> None:
        """Mirror PostgresStore._link_mentions: connect sources that already mention ``name``."""
        owners = {key: team for key, (_user, team) in self.project_owners.items() if team}
        for src in self.rows.values():
            relation = dream.parse_links(src["body"]).get(name)
            scopes = resolve_link_scopes(src["scope"], owners)
            if src["id"] == mem_id or relation is None or scope not in scopes:
                continue
            same_name = {r["scope"]: r["id"] for r in self.rows.values() if r["name"] == name}
            closest = next(same_name[s] for s in scopes if s in same_name)
            for other in same_name.values():
                self.links.pop((src["id"], other), None)
            if closest != src["id"]:
                self.links[(src["id"], closest)] = relation

    def _resolve_supersedes(
        self,
        ref: str,
        scope: str,
        self_id: str | None = None,
        *,
        link_scopes: tuple[str, ...] | None = None,
    ) -> str:
        if not isinstance(ref, str) or not ref.strip():
            raise MemdError("supersedes must be a memory name or 'scope/name'")
        raw = ref.strip()
        allowed = link_scopes if link_scopes is not None else (scope, "global")
        if "/" in raw:
            ref_scope, ref_name = raw.split("/", 1)
            check_scope(ref_scope)
            if link_scopes is not None and ref_scope not in link_scopes:
                raise MemdError(f"forbidden: supersedes target scope {ref_scope!r} is outside scope visibility")
            target_slug = slugify(ref_name)
            row = next(
                (r for r in self.rows.values() if r["scope"] == ref_scope and r["name"] == target_slug),
                None,
            )
            if not row:
                raise MemdError(f"supersedes target '{ref_scope}/{target_slug}' not found")
        else:
            target_slug = slugify(raw)
            candidates = [
                r for r in self.rows.values() if r["name"] == target_slug and r["scope"] in allowed
            ]
            if not candidates:
                raise MemdError(
                    f"supersedes target '{target_slug}' not found in visible scopes ({', '.join(allowed)})"
                )
            candidates.sort(key=lambda r: allowed.index(r["scope"]))
            row = candidates[0]
        if self_id is not None and str(row["id"]) == str(self_id):
            raise MemdError("a memory cannot supersede itself")
        return row["id"]

    def _snapshot(self, row: dict[str, Any], reason: str, *, changed_by: str | None = None) -> None:
        snap = {k: row[k] for k in ("name", "scope", "type", "description", "body", "status", "source")}
        snap["tags"] = list(row.get("tags") or [])
        snap["expires_at"] = iso(row.get("expires_at"))
        snap["supersedes"] = str(row["supersedes"]) if row.get("supersedes") else None
        snap["updated_at"] = iso(row["updated_at"])
        snap["updated_by"] = str(row["updated_by"]) if row.get("updated_by") else None
        snap["changed_by"] = changed_by
        self.history.append(
            {
                "id": self._next_hist,
                "memory_id": row["id"],
                "changed_at": self._tick(),
                "reason": reason,
                "snapshot": snap,
            }
        )
        self._next_hist += 1

    async def find_memory(
        self,
        name: str,
        scope: str | None,
        *,
        scope_param: str = "scope",
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]:
        return _copy_row(
            self._find_row(
                name,
                scope,
                scope_param=scope_param,
                allowed_scopes=allowed_scopes,
                owner_user_slug=owner_user_slug,
            )
        )

    async def save_memory(
        self,
        *,
        name: str,
        type: str,
        description: str,
        body: str,
        scope: str,
        source: str,
        tags: list[str],
        expires_at: datetime | None,
        supersedes: str | None,
        embedding: Any,
        chunk_pairs: list[tuple[chunker.Chunk, Any]],
        created_at: datetime | None,
        force: bool,
        dedup_threshold: float,
        created_by: str | None = None,
        link_scopes: tuple[str, ...] | None = None,
        status: str = "active",
    ) -> dict[str, Any]:
        for existing in self.rows.values():
            if existing["name"] == name and existing["scope"] == scope:
                hint = (
                    "use memd_update"
                    if existing["status"] != "archived"
                    else "it is archived; use memd_update to revive it"
                )
                raise MemdError(f"a memory named '{name}' already exists in {scope}; {hint}")
        sup_id = (
            self._resolve_supersedes(supersedes, scope, link_scopes=link_scopes)
            if supersedes is not None
            else None
        )
        now = created_at or self._tick()
        row = {
            "id": self._alloc_id(),
            "name": name,
            "scope": scope,
            "type": type,
            "description": description,
            "body": body,
            "status": status,
            "source": source,
            "tags": list(tags),
            "expires_at": expires_at,
            "supersedes": sup_id,
            "created_by": created_by,
            "updated_by": created_by,
            "created_at": now,
            "updated_at": now,
            "access_count": 0,
            "last_accessed_at": None,
        }
        self.rows[row["id"]] = row
        if chunk_pairs:
            self.chunks[row["id"]] = list(chunk_pairs)
        self._relink(row["id"], scope, body, link_scopes=link_scopes)
        self._link_mentions(row["id"], scope, name)
        return {"memory": _copy_row(row)}

    async def get_memory(
        self,
        name: str,
        scope: str | None,
        *,
        count_access: bool = True,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]:
        row = self._find_row(name, scope, allowed_scopes=allowed_scopes, owner_user_slug=owner_user_slug)
        snapshot = _copy_row(row)
        if count_access:
            row["access_count"] += 1
            row["last_accessed_at"] = self._tick()
        out_items = sorted(
            (
                (f"{self.rows[d]['scope']}/{self.rows[d]['name']}", rel)
                for (s, d), rel in self.links.items()
                if s == row["id"]
                and d in self.rows
                and _scope_visible(self.rows[d]["scope"], allowed_scopes, owner_user_slug)
            ),
            key=lambda x: x[0],
        )
        in_items = sorted(
            (
                (f"{self.rows[s]['scope']}/{self.rows[s]['name']}", rel)
                for (s, d), rel in self.links.items()
                if d == row["id"]
                and s in self.rows
                and _scope_visible(self.rows[s]["scope"], allowed_scopes, owner_user_slug)
            ),
            key=lambda x: x[0],
        )
        root_ref = f"{row['scope']}/{row['name']}"
        sup_row = self.rows.get(row["supersedes"]) if row.get("supersedes") else None
        if sup_row and not _scope_visible(sup_row["scope"], allowed_scopes, owner_user_slug):
            sup_row = None
        sup_by = sorted(
            f"{r['scope']}/{r['name']}"
            for r in self.rows.values()
            if r.get("supersedes") == row["id"]
            and _scope_visible(r["scope"], allowed_scopes, owner_user_slug)
        )
        return {
            "memory": snapshot,
            "links_to": [ref for ref, _ in out_items],
            "linked_from": [ref for ref, _ in in_items],
            "link_edges": dream.build_link_edges(root_ref, out_items, in_items),
            "supersedes": f"{sup_row['scope']}/{sup_row['name']}" if sup_row else None,
            "superseded_by": sup_by,
        }

    async def get_neighbors(
        self,
        name: str,
        scope: str | None,
        *,
        depth: int = 1,
        relations: list[str] | None = None,
        direction: str = "both",
        limit: int = 50,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]:
        root = self._find_row(name, scope, allowed_scopes=allowed_scopes, owner_user_slug=owner_user_slug)
        rel_set = set(relations) if relations else None
        allow_out = direction in ("out", "both")
        allow_in = direction in ("in", "both")

        node_edges: list[tuple[int, dict[str, Any], str, str, str]] = []
        queue: list[tuple[str, int, tuple[str, ...]]] = [(root["id"], 0, (root["id"],))]
        while queue:
            cur_id, cur_depth, path = queue.pop(0)
            if cur_depth >= depth:
                continue
            for (s, d), rel in self.links.items():
                if rel_set is not None and rel not in rel_set:
                    continue
                next_id: str | None = None
                if allow_out and s == cur_id:
                    next_id = d
                elif allow_in and d == cur_id:
                    next_id = s
                if next_id is None or next_id in path or next_id not in self.rows:
                    continue
                nxt = self.rows[next_id]
                if not _scope_visible(nxt["scope"], allowed_scopes, owner_user_slug):
                    continue
                src_r = self.rows[s]
                dst_r = self.rows[d]
                node_edges.append(
                    (
                        cur_depth + 1,
                        nxt,
                        f"{src_r['scope']}/{src_r['name']}",
                        f"{dst_r['scope']}/{dst_r['name']}",
                        rel,
                    )
                )
                queue.append((next_id, cur_depth + 1, (*path, next_id)))

        return dream.assemble_neighbors(
            root, node_edges, depth=depth, direction=direction, relations=relations, limit=limit
        )

    def _resolve_all_as_of(
        self,
        as_of: datetime,
        *,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> list[dict[str, Any]]:
        resolved: list[dict[str, Any]] = []
        for r in self.rows.values():
            if not _scope_visible(r["scope"], allowed_scopes, owner_user_slug):
                continue
            hist = [h for h in self.history if h["memory_id"] == r["id"]]
            state = temporal.resolve_memory_as_of(r, hist, as_of)
            if state is not None and _scope_visible(state["scope"], allowed_scopes, owner_user_slug):
                resolved.append(state)
        return resolved

    async def get_memory_as_of(
        self,
        name: str,
        scope: str | None,
        as_of: datetime,
        *,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]:
        resolved = self._resolve_all_as_of(
            as_of, allowed_scopes=allowed_scopes, owner_user_slug=owner_user_slug
        )
        return temporal.select_memory_as_of(resolved, name, scope, as_of)

    async def list_memories_as_of(
        self,
        *,
        as_of: datetime,
        qvec: Any,
        scope: str | None,
        type: str | None,
        tags: list[str] | None,
        tag_mode: str,
        include_expired: bool,
        since_dt: datetime | None,
        until_dt: datetime | None,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> list[dict[str, Any]]:
        resolved = self._resolve_all_as_of(
            as_of, allowed_scopes=allowed_scopes, owner_user_slug=owner_user_slug
        )
        return temporal.filter_memories_as_of(
            resolved,
            as_of=as_of,
            scope=scope,
            allowed_scopes=allowed_scopes,
            type=type,
            tags=tags,
            tag_mode=tag_mode,
            include_expired=include_expired,
            since_dt=since_dt,
            until_dt=until_dt,
        )

    async def update_memory(
        self,
        *,
        name: str,
        scope: str,
        expected_updated_at: datetime,
        description: str,
        body: str,
        type: str | None,
        status: str | None,
        tags: list[str] | None,
        expires_at: datetime | None,
        clear_expiry: bool,
        supersedes: str | None,
        clear_supersedes: bool,
        embedding: Any,
        chunk_pairs: list[tuple[chunker.Chunk, Any]],
        reason: str,
        updated_by: str | None = None,
        link_scopes: tuple[str, ...] | None = None,
    ) -> dict[str, Any] | None:
        locked = self._find_row(name, scope)
        if locked["updated_at"] != expected_updated_at:
            return None
        new_exp = None if clear_expiry else (expires_at if expires_at is not None else locked.get("expires_at"))
        if clear_supersedes:
            new_sup = None
        elif supersedes is not None:
            new_sup = self._resolve_supersedes(
                supersedes, locked["scope"], self_id=locked["id"], link_scopes=link_scopes
            )
        else:
            new_sup = locked.get("supersedes")
        self._snapshot(locked, reason, changed_by=updated_by)
        locked["description"] = description
        locked["body"] = body
        if type is not None:
            locked["type"] = type
        if status is not None:
            locked["status"] = status
        if tags is not None:
            locked["tags"] = list(tags)
        locked["expires_at"] = new_exp
        locked["supersedes"] = new_sup
        locked["updated_by"] = updated_by
        locked["updated_at"] = self._tick()
        self.chunks[locked["id"]] = list(chunk_pairs)
        self._relink(locked["id"], locked["scope"], body, link_scopes=link_scopes)
        return _copy_row(locked)

    async def forget_memory(
        self,
        name: str,
        reason: str,
        scope: str | None,
        *,
        updated_by: str | None = None,
    ) -> dict[str, Any]:
        row = self._find_row(name, scope)
        self._snapshot(row, f"forget: {reason}", changed_by=updated_by)
        row["status"] = "archived"
        row["updated_by"] = updated_by
        row["updated_at"] = self._tick()
        return {"name": row["name"], "scope": row["scope"]}

    async def move_memory(
        self,
        *,
        source_name: str,
        reason: str,
        from_scope: str | None,
        to_scope: str | None,
        target_name: str | None,
        updated_by: str | None = None,
        link_scopes: tuple[str, ...] | None = None,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]:
        row = self._find_row(
            source_name,
            from_scope,
            scope_param="from_scope",
            allowed_scopes=allowed_scopes,
            owner_user_slug=owner_user_slug,
        )
        old_scope, old_name = row["scope"], row["name"]
        final_scope = to_scope if to_scope is not None else old_scope
        final_name = target_name if target_name is not None else old_name
        if (final_scope, final_name) == (old_scope, old_name):
            raise MemdError(f"no change: '{old_name}' is already at {old_scope}/{old_name}")
        for other in self.rows.values():
            if other["id"] != row["id"] and other["scope"] == final_scope and other["name"] == final_name:
                extra = f" (status: {other['status']})" if other["status"] != "active" else ""
                raise MemdError(f"a memory named '{final_name}' already exists in scope {final_scope}{extra}")
        self._snapshot(row, f"move to {final_scope}/{final_name}: {reason}", changed_by=updated_by)
        row["scope"] = final_scope
        row["name"] = final_name
        row["updated_by"] = updated_by
        row["updated_at"] = self._tick()
        self._relink(row["id"], final_scope, row["body"], link_scopes=link_scopes)
        incoming = sorted(
            (self.rows[s] for (s, d) in self.links if d == row["id"] and s in self.rows),
            key=lambda r: (r["scope"], r["name"]),
        )
        affected_backlinks: list[str] = []
        scope_changed = final_scope != old_scope
        name_changed = final_name != old_name
        for src in incoming:
            lost_visibility = scope_changed and final_scope != "global" and src["scope"] != final_scope
            if lost_visibility:
                self._relink(src["id"], src["scope"], src["body"])
            if lost_visibility or name_changed:
                affected_backlinks.append(f"{src['scope']}/{src['name']}")
        self._link_mentions(row["id"], final_scope, final_name)
        return {
            "from": {"scope": old_scope, "name": old_name},
            "memory": _copy_row(row),
            "affected_backlinks": affected_backlinks,
        }

    async def list_memories(
        self,
        *,
        scope: str | None,
        type: str | None,
        status: str,
        exact_scope: bool,
        tags: list[str] | None,
        tag_mode: str,
        include_expired: bool,
        since_dt: datetime | None,
        until_dt: datetime | None,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> list[dict[str, Any]]:
        if tag_mode not in TAG_MODES:
            raise MemdError(f"tag_mode must be one of {', '.join(TAG_MODES)}")
        now = datetime.now(timezone.utc)
        out = []
        for r in self.rows.values():
            if r["status"] != status:
                continue
            if not include_expired and status == "active":
                exp = r.get("expires_at")
                if exp is not None and exp <= now:
                    continue
            if scope:
                check_scope(scope)
                if exact_scope:
                    if r["scope"] != scope:
                        continue
                elif allowed_scopes is not None:
                    if r["scope"] not in allowed_scopes:
                        continue
                elif r["scope"] not in (scope, "global"):
                    continue
            elif not _scope_visible(r["scope"], allowed_scopes, owner_user_slug):
                continue
            if type is not None and r["type"] != type:
                continue
            if tags:
                row_tags = set(r.get("tags") or [])
                if tag_mode == "all":
                    if not set(tags).issubset(row_tags):
                        continue
                elif not row_tags.intersection(tags):
                    continue
            if since_dt is not None and r["updated_at"] < since_dt:
                continue
            if until_dt is not None and r["updated_at"] > until_dt:
                continue
            out.append(_copy_row(r))
        return sorted(out, key=lambda r: (r["scope"], r["type"], r["name"]))

    async def get_history(
        self,
        name: str,
        scope: str | None,
        *,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        row = self._find_row(name, scope, allowed_scopes=allowed_scopes, owner_user_slug=owner_user_slug)
        hist = [h for h in reversed(self.history) if h["memory_id"] == row["id"]]
        hist = visible_history(row["scope"], hist, allowed_scopes, owner_user_slug)
        return _copy_row(row), hist

    async def get_restore_snapshot(
        self,
        name: str,
        version: int,
        scope: str | None,
        *,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]:
        row = self._find_row(name, scope, allowed_scopes=allowed_scopes, owner_user_slug=owner_user_slug)
        h = next((x for x in self.history if x["id"] == version and x["memory_id"] == row["id"]), None)
        if not h or not _scope_visible(h["snapshot"]["scope"], allowed_scopes, owner_user_slug):
            raise MemdError(f"version {version} does not belong to '{row['name']}'")
        snap = h["snapshot"]
        sup_ref: str | None = None
        if "supersedes" in snap:
            if snap["supersedes"]:
                srow = self.rows.get(snap["supersedes"])
                if srow and _scope_visible(srow["scope"], allowed_scopes, owner_user_slug):
                    sup_ref = f"{srow['scope']}/{srow['name']}"
                else:
                    sup_ref = ""
            else:
                sup_ref = ""
        return {"name": row["name"], "scope": row["scope"], "snapshot": snap, "supersedes_ref": sup_ref}

    async def get_stats(
        self,
        *,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        active = sum(
            1 for r in self.rows.values()
            if r["status"] == "active" and _scope_visible(r["scope"], allowed_scopes, owner_user_slug)
        )
        archived = sum(
            1 for r in self.rows.values()
            if r["status"] == "archived" and _scope_visible(r["scope"], allowed_scopes, owner_user_slug)
        )
        return {
            "memories": active,
            "archived": archived,
            "documents": 0,
            "chunks": 0,
            "schema": 0,
            "inbox_pending": 0,
            "inbox_unreadable": 0,
        }

    async def list_active_for_backfill(
        self,
        scope: str | None,
        *,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> list[dict[str, Any]]:
        out = []
        for r in self.rows.values():
            if r["status"] != "active":
                continue
            if not _scope_visible(r["scope"], allowed_scopes, owner_user_slug):
                continue
            if scope and allowed_scopes is None and r["scope"] not in (scope, "global"):
                continue
            out.append({**_copy_row(r), "nchunks": len(self.chunks.get(r["id"], []))})
        return sorted(out, key=lambda r: (r["scope"], r["name"]))

    async def apply_memory_chunks(
        self,
        memory_id: Any,
        expected_updated_at: datetime,
        embedding: Any,
        chunk_pairs: list[tuple[chunker.Chunk, Any]],
    ) -> bool:
        row = self.rows.get(memory_id)
        if not row or row["updated_at"] != expected_updated_at:
            return False
        self.chunks[memory_id] = list(chunk_pairs)
        return True

    async def fetch_dream_snapshot(
        self,
        *,
        scope: str | None,
        max_dist: float,
        max_pairs: int,
        stale_days: int,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        cutoff = datetime.now(timezone.utc) - timedelta(days=stale_days)
        active = []
        stale = []
        for r in self.rows.values():
            if r["status"] != "active":
                continue
            if not _scope_visible(r["scope"], allowed_scopes, owner_user_slug):
                continue
            if scope and allowed_scopes is None and r["scope"] not in (scope, "global"):
                continue
            active.append({**_copy_row(r), "nchunks": len(self.chunks.get(r["id"], []))})
            last_acc = r.get("last_accessed_at")
            if r["updated_at"] < cutoff and (last_acc is None or last_acc < cutoff):
                stale.append(_copy_row(r))
        active.sort(key=lambda r: (r["scope"], r["name"]))
        stale.sort(key=lambda r: (r["updated_at"], r["scope"], r["name"]))
        return active, [], stale[:max_pairs]

    async def hybrid_search(
        self,
        *,
        query: str,
        scope: str | None,
        kinds: tuple[str, ...],
        k: int,
        type: str | None,
        min_sim: dict[str, float] | None,
        exclude: set[str] | None,
        qvec: Any,
        count_access: bool,
        tags: list[str] | None,
        tag_mode: str,
        include_expired: bool,
        since_dt: datetime | None,
        until_dt: datetime | None,
        conn: Any = None,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
        candidate_limit: int | None = None,
    ) -> list[Hit]:
        if tag_mode not in TAG_MODES:
            raise MemdError(f"tag_mode must be one of {', '.join(TAG_MODES)}")
        norm_tags = normalize_tags(tags)
        if "memory" not in kinds:
            return []
        q = query.lower()
        hits: list[Hit] = []
        now = datetime.now(timezone.utc)
        for r in self.rows.values():
            if r["status"] != "active":
                continue
            if not include_expired and r.get("expires_at") is not None and r["expires_at"] <= now:
                continue
            if not _scope_visible(r["scope"], allowed_scopes, owner_user_slug):
                continue
            if scope and allowed_scopes is None and r["scope"] not in (scope, "global"):
                continue
            if type is not None and r["type"] != type:
                continue
            if norm_tags:
                row_tags = set(r.get("tags") or [])
                if tag_mode == "all" and not set(norm_tags).issubset(row_tags):
                    continue
                if tag_mode == "any" and not row_tags.intersection(norm_tags):
                    continue
            if since_dt is not None and r["updated_at"] < since_dt:
                continue
            if until_dt is not None and r["updated_at"] > until_dt:
                continue
            if exclude and r["id"] in exclude:
                continue
            hay = f"{r['name']} {r['description']} {r['body']}".lower()
            if q and q not in hay:
                continue
            sim = 0.9
            if min_sim and sim < min_sim.get("memory", 0.0):
                continue
            explain = {
                "source": "memory",
                "vec_rank": None,
                "fts_rank": None,
                "rrf": 0.0,
                "similarity": sim,
                "sim_term": round(SIM_WEIGHT * sim, 6),
                "boost_factor": 1.0,
                "boosts": {"project": 0.0, "type": 0.0, "recency": 0.0, "access": 0.0, "doc_multiplier": 1.0},
                "fused_score": sim,
            }
            hits.append(Hit("memory", r["id"], sim, sim, _copy_row(r), explain=explain))
        hits.sort(key=lambda h: h.score, reverse=True)
        hits = hits[:k]
        if count_access:
            await self.record_access([h.id for h in hits], conn=conn)
        return hits

    async def record_access(self, mem_ids: list[str], conn: Any = None) -> None:
        for mid in mem_ids:
            if mid in self.rows:
                self.rows[mid]["access_count"] += 1
                self.rows[mid]["last_accessed_at"] = self._tick()

    # ── users, teams, tokens & project ownership ───────────────────────────

    def _find_user(self, slug_or_id: str) -> dict[str, Any]:
        if not isinstance(slug_or_id, str) or not slug_or_id:
            raise MemdError("user identifier must be a non-empty string")
        if is_uuid(slug_or_id):
            norm = str(uuid.UUID(slug_or_id))
            user = self.users.get(norm)
            if user:
                return user
            raise MemdError(f"user '{slug_or_id}' not found")
        check_entity_slug("user", slug_or_id)
        for u in self.users.values():
            if u["slug"] == slug_or_id:
                return u
        raise MemdError(f"user '{slug_or_id}' not found")

    def _find_team_by_slug(self, slug: str) -> dict[str, Any]:
        for t in self.teams.values():
            if t["slug"] == slug:
                return t
        raise MemdError(f"team '{slug}' not found")

    async def create_user(
        self, *, slug: str, display_name: str = "", role: str = "member"
    ) -> dict[str, Any]:
        check_entity_slug("user", slug)
        check_display_text(display_name, "display_name")
        check_role(role, INSTANCE_ROLES, "role")
        if any(u["slug"] == slug for u in self.users.values()):
            raise MemdError(f"user '{slug}' already exists")
        uid = str(uuid.uuid4())
        row = {
            "id": uid,
            "slug": slug,
            "display_name": display_name,
            "role": role,
            "active": True,
            "created_at": self._tick(),
        }
        self.users[uid] = row
        return dict(row)

    async def list_users(self, *, include_inactive: bool = True) -> list[dict[str, Any]]:
        rows = [
            dict(u)
            for u in self.users.values()
            if include_inactive or u["active"]
        ]
        rows.sort(key=lambda u: u["slug"])
        return rows

    async def get_user(self, slug_or_id: str) -> dict[str, Any]:
        return dict(self._find_user(slug_or_id))

    async def deactivate_user(self, slug_or_id: str) -> dict[str, Any]:
        u = self._find_user(slug_or_id)
        u["active"] = False
        now = datetime.now(timezone.utc)
        for rec in self.tokens.values():
            if rec["user_id"] == u["id"] and rec["revoked_at"] is None:
                rec["revoked_at"] = now
        return dict(u)

    async def create_team(self, *, slug: str, display_name: str = "") -> dict[str, Any]:
        check_entity_slug("team", slug)
        check_display_text(display_name, "display_name")
        if any(t["slug"] == slug for t in self.teams.values()):
            raise MemdError(f"team '{slug}' already exists")
        tid = str(uuid.uuid4())
        row = {
            "id": tid,
            "slug": slug,
            "display_name": display_name,
            "created_at": self._tick(),
        }
        self.teams[tid] = row
        return dict(row)

    async def list_teams(self) -> list[dict[str, Any]]:
        return sorted((dict(t) for t in self.teams.values()), key=lambda t: t["slug"])

    async def add_team_member(
        self, *, team_slug: str, user_slug: str, role: str = "viewer"
    ) -> dict[str, Any]:
        check_entity_slug("team", team_slug)
        check_entity_slug("user", user_slug)
        check_role(role, TEAM_ROLES, "team role")
        team = self._find_team_by_slug(team_slug)
        user = self._find_user(user_slug)
        if not user["active"]:
            raise MemdError(f"user '{user_slug}' is inactive")
        self.team_members[(team["id"], user["id"])] = role
        return {
            "team_id": team["id"],
            "team_slug": team_slug,
            "user_id": user["id"],
            "user_slug": user_slug,
            "role": role,
        }

    async def remove_team_member(self, *, team_slug: str, user_slug: str) -> bool:
        check_entity_slug("team", team_slug)
        check_entity_slug("user", user_slug)
        team = self._find_team_by_slug(team_slug)
        user = self._find_user(user_slug)
        return self.team_members.pop((team["id"], user["id"]), None) is not None

    async def issue_token(
        self,
        *,
        user_slug: str,
        label: str = "",
        read_only: bool = False,
        expires_at: datetime | None = None,
    ) -> tuple[str, dict[str, Any]]:
        check_entity_slug("user", user_slug)
        check_display_text(label, "label")
        exp_utc = check_expires_at(expires_at)
        user = self._find_user(user_slug)
        if not user["active"]:
            raise MemdError(f"user '{user_slug}' is inactive")
        raw_token, token_hash, token_prefix = generate_token()
        tid = str(uuid.uuid4())
        rec = {
            "id": tid,
            "user_id": user["id"],
            "token_hash": token_hash,
            "token_prefix": token_prefix,
            "label": label,
            "read_only": bool(read_only),
            "expires_at": exp_utc,
            "revoked_at": None,
            "last_used_at": None,
            "created_at": self._tick(),
        }
        self.tokens[tid] = rec
        meta = {k: v for k, v in rec.items() if k != "token_hash"}
        meta["user_slug"] = user_slug
        return raw_token, meta

    async def lookup_token(self, raw_token: str) -> dict[str, Any] | None:
        if not isinstance(raw_token, str) or not raw_token.startswith(TOKEN_PREFIX):
            return None
        try:
            digest = hash_token(raw_token)
        except UnicodeEncodeError:
            return None
        now = datetime.now(timezone.utc)
        rec = next((t for t in self.tokens.values() if t["token_hash"] == digest), None)
        if not rec or rec["revoked_at"] is not None:
            return None
        if rec["expires_at"] is not None and rec["expires_at"] <= now:
            return None
        user = self.users.get(rec["user_id"])
        if not user or not user["active"]:
            return None
        rec["last_used_at"] = now
        team_roles = {
            self.teams[tid]["slug"]: role
            for (tid, uid), role in self.team_members.items()
            if uid == user["id"]
        }
        owned_projects = frozenset(
            key for key, (owner_uid, _tid) in self.project_owners.items() if owner_uid == user["id"]
        )
        team_projects = {
            key: self.teams[tid]["slug"]
            for key, (_owner_uid, tid) in self.project_owners.items()
            if tid is not None
            and (user["role"] == "admin" or self.teams[tid]["slug"] in team_roles)
        }
        return {
            "token_id": rec["id"],
            "user_id": user["id"],
            "slug": user["slug"],
            "display_name": user["display_name"],
            "instance_role": user["role"],
            "read_only": rec["read_only"],
            "token_prefix": rec["token_prefix"],
            "label": rec["label"],
            "expires_at": rec["expires_at"],
            "last_used_at": rec["last_used_at"],
            "team_roles": team_roles,
            "owned_projects": owned_projects,
            "team_projects": team_projects,
        }

    async def list_tokens(
        self, *, user_slug: str | None = None, include_revoked: bool = False
    ) -> list[dict[str, Any]]:
        if user_slug is not None:
            check_entity_slug("user", user_slug)
        out: list[dict[str, Any]] = []
        for rec in self.tokens.values():
            if not include_revoked and rec["revoked_at"] is not None:
                continue
            user = self.users[rec["user_id"]]
            if user_slug is not None and user["slug"] != user_slug:
                continue
            meta = {k: v for k, v in rec.items() if k != "token_hash"}
            meta["user_slug"] = user["slug"]
            out.append(meta)
        out.sort(key=lambda t: t["created_at"], reverse=True)
        return out

    async def revoke_token(self, token_id: str, *, user_slug: str | None = None) -> bool:
        tid = check_uuid(token_id, "token id")
        if user_slug is not None:
            check_entity_slug("user", user_slug)
        rec = self.tokens.get(tid)
        if not rec or rec["revoked_at"] is not None:
            return False
        if user_slug is not None and self.users[rec["user_id"]]["slug"] != user_slug:
            return False
        rec["revoked_at"] = datetime.now(timezone.utc)
        return True

    async def assign_project_owner(
        self,
        *,
        project_key: str,
        owner_user_slug: str | None = None,
        team_slug: str | None = None,
    ) -> dict[str, Any]:
        check_entity_slug("project", project_key)
        if owner_user_slug is not None and team_slug is not None:
            raise MemdError("specify at most one of owner_user_slug or team_slug")
        if owner_user_slug is None and team_slug is None:
            self.project_owners.pop(project_key, None)
            return {"project_key": project_key, "owner_user_slug": None, "team_slug": None}
        if owner_user_slug is not None:
            check_entity_slug("user", owner_user_slug)
            user = self._find_user(owner_user_slug)
            if not user["active"]:
                raise MemdError(f"user '{owner_user_slug}' is inactive")
            self.project_owners[project_key] = (user["id"], None)
            return {"project_key": project_key, "owner_user_slug": owner_user_slug, "team_slug": None}
        assert team_slug is not None
        check_entity_slug("team", team_slug)
        team = self._find_team_by_slug(team_slug)
        self.project_owners[project_key] = (None, team["id"])
        return {"project_key": project_key, "owner_user_slug": None, "team_slug": team_slug}

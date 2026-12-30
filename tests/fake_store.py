"""In-memory MemoryStore adapter for fast unit tests without Postgres."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from memd import chunker, dream
from memd.errors import MemdError
from memd.search import Hit
from memd.validation import TAG_MODES, check_scope, iso, normalize_tags, slugify


def _copy_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out["tags"] = list(row.get("tags") or [])
    return out


class FakeMemoryStore:
    """In-memory adapter implementing memd.store.MemoryStore."""

    def __init__(self, rows: list[dict[str, Any]] | None = None):
        self.rows: dict[str, dict[str, Any]] = {}
        self.history: list[dict[str, Any]] = []
        self.links: set[tuple[str, str]] = set()
        self.chunks: dict[str, list[tuple[chunker.Chunk, Any]]] = {}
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

    def _find_row(self, name: str, scope: str | None, *, scope_param: str = "scope") -> dict[str, Any]:
        slug = slugify(name)
        if scope:
            check_scope(scope)
            for row in self.rows.values():
                if row["name"] == slug and row["scope"] == scope:
                    return row
            raise MemdError(f"no memory named '{slug}' in scope {scope}")
        matches = sorted(
            (r for r in self.rows.values() if r["name"] == slug),
            key=lambda r: r["scope"],
        )
        if not matches:
            raise MemdError(f"no memory named '{slug}'")
        if len(matches) > 1:
            scopes = ", ".join(r["scope"] for r in matches)
            raise MemdError(f"'{slug}' exists in several scopes ({scopes}); pass {scope_param}")
        return matches[0]

    def _relink(self, mem_id: str, scope: str, body: str) -> None:
        self.links = {(s, d) for s, d in self.links if s != mem_id}
        targets = {slug for raw in dream.LINK_RE.findall(body) if (slug := dream.link_slug(raw))}
        for target in targets:
            candidates = [
                r for r in self.rows.values() if r["name"] == target and r["scope"] in (scope, "global")
            ]
            if not candidates:
                continue
            candidates.sort(key=lambda r: r["scope"] == scope, reverse=True)
            dst = candidates[0]
            if dst["id"] != mem_id:
                self.links.add((mem_id, dst["id"]))

    def _resolve_supersedes(self, ref: str, scope: str, self_id: str | None = None) -> str:
        if not isinstance(ref, str) or not ref.strip():
            raise MemdError("supersedes must be a memory name or 'scope/name'")
        raw = ref.strip()
        if "/" in raw:
            ref_scope, ref_name = raw.split("/", 1)
            check_scope(ref_scope)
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
                r for r in self.rows.values() if r["name"] == target_slug and r["scope"] in (scope, "global")
            ]
            if not candidates:
                raise MemdError(f"supersedes target '{target_slug}' not found in scope {scope} or global")
            candidates.sort(key=lambda r: r["scope"] == scope, reverse=True)
            row = candidates[0]
        if self_id is not None and str(row["id"]) == str(self_id):
            raise MemdError("a memory cannot supersede itself")
        return row["id"]

    def _snapshot(self, row: dict[str, Any], reason: str) -> None:
        snap = {k: row[k] for k in ("name", "scope", "type", "description", "body", "status", "source")}
        snap["tags"] = list(row.get("tags") or [])
        snap["expires_at"] = iso(row.get("expires_at"))
        snap["supersedes"] = str(row["supersedes"]) if row.get("supersedes") else None
        snap["updated_at"] = iso(row["updated_at"])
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

    async def find_memory(self, name: str, scope: str | None) -> dict[str, Any]:
        return _copy_row(self._find_row(name, scope))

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
    ) -> dict[str, Any]:
        for existing in self.rows.values():
            if existing["name"] == name and existing["scope"] == scope:
                hint = (
                    "use memd_update"
                    if existing["status"] != "archived"
                    else "it is archived; use memd_update to revive it"
                )
                raise MemdError(f"a memory named '{name}' already exists in {scope}; {hint}")
        sup_id = self._resolve_supersedes(supersedes, scope) if supersedes is not None else None
        now = created_at or self._tick()
        row = {
            "id": self._alloc_id(),
            "name": name,
            "scope": scope,
            "type": type,
            "description": description,
            "body": body,
            "status": "active",
            "source": source,
            "tags": list(tags),
            "expires_at": expires_at,
            "supersedes": sup_id,
            "created_at": now,
            "updated_at": now,
            "access_count": 0,
            "last_accessed_at": None,
        }
        self.rows[row["id"]] = row
        if chunk_pairs:
            self.chunks[row["id"]] = list(chunk_pairs)
        self._relink(row["id"], scope, body)
        return {"memory": _copy_row(row)}

    async def get_memory(
        self, name: str, scope: str | None, *, count_access: bool = True
    ) -> dict[str, Any]:
        row = self._find_row(name, scope)
        snapshot = _copy_row(row)
        if count_access:
            row["access_count"] += 1
            row["last_accessed_at"] = self._tick()
        out_links = sorted(
            f"{self.rows[d]['scope']}/{self.rows[d]['name']}" for s, d in self.links if s == row["id"] and d in self.rows
        )
        in_links = sorted(
            f"{self.rows[s]['scope']}/{self.rows[s]['name']}" for s, d in self.links if d == row["id"] and s in self.rows
        )
        sup_row = self.rows.get(row["supersedes"]) if row.get("supersedes") else None
        sup_by = sorted(
            f"{r['scope']}/{r['name']}" for r in self.rows.values() if r.get("supersedes") == row["id"]
        )
        return {
            "memory": snapshot,
            "links_to": out_links,
            "linked_from": in_links,
            "supersedes": f"{sup_row['scope']}/{sup_row['name']}" if sup_row else None,
            "superseded_by": sup_by,
        }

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
    ) -> dict[str, Any] | None:
        locked = self._find_row(name, scope)
        if locked["updated_at"] != expected_updated_at:
            return None
        new_exp = None if clear_expiry else (expires_at if expires_at is not None else locked.get("expires_at"))
        if clear_supersedes:
            new_sup = None
        elif supersedes is not None:
            new_sup = self._resolve_supersedes(supersedes, locked["scope"], self_id=locked["id"])
        else:
            new_sup = locked.get("supersedes")
        self._snapshot(locked, reason)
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
        locked["updated_at"] = self._tick()
        self.chunks[locked["id"]] = list(chunk_pairs)
        self._relink(locked["id"], locked["scope"], body)
        return _copy_row(locked)

    async def forget_memory(self, name: str, reason: str, scope: str | None) -> dict[str, Any]:
        row = self._find_row(name, scope)
        self._snapshot(row, f"forget: {reason}")
        row["status"] = "archived"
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
    ) -> dict[str, Any]:
        row = self._find_row(source_name, from_scope, scope_param="from_scope")
        old_scope, old_name = row["scope"], row["name"]
        final_scope = to_scope if to_scope is not None else old_scope
        final_name = target_name if target_name is not None else old_name
        if (final_scope, final_name) == (old_scope, old_name):
            raise MemdError(f"no change: '{old_name}' is already at {old_scope}/{old_name}")
        for other in self.rows.values():
            if other["id"] != row["id"] and other["scope"] == final_scope and other["name"] == final_name:
                extra = f" (status: {other['status']})" if other["status"] != "active" else ""
                raise MemdError(f"a memory named '{final_name}' already exists in scope {final_scope}{extra}")
        self._snapshot(row, f"move to {final_scope}/{final_name}: {reason}")
        row["scope"] = final_scope
        row["name"] = final_name
        row["updated_at"] = self._tick()
        self._relink(row["id"], final_scope, row["body"])
        incoming = sorted(
            (self.rows[s] for s, d in self.links if d == row["id"] and s in self.rows),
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
                elif r["scope"] not in (scope, "global"):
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

    async def get_history(self, name: str, scope: str | None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        row = self._find_row(name, scope)
        hist = [h for h in reversed(self.history) if h["memory_id"] == row["id"]]
        return _copy_row(row), hist

    async def get_restore_snapshot(self, name: str, version: int, scope: str | None) -> dict[str, Any]:
        row = self._find_row(name, scope)
        h = next((x for x in self.history if x["id"] == version and x["memory_id"] == row["id"]), None)
        if not h:
            raise MemdError(f"version {version} does not belong to '{row['name']}'")
        snap = h["snapshot"]
        sup_ref: str | None = None
        if "supersedes" in snap:
            if snap["supersedes"]:
                srow = self.rows.get(snap["supersedes"])
                sup_ref = f"{srow['scope']}/{srow['name']}" if srow else ""
            else:
                sup_ref = ""
        return {"name": row["name"], "scope": row["scope"], "snapshot": snap, "supersedes_ref": sup_ref}

    async def get_stats(self) -> dict[str, Any]:
        active = sum(1 for r in self.rows.values() if r["status"] == "active")
        archived = sum(1 for r in self.rows.values() if r["status"] == "archived")
        return {
            "memories": active,
            "archived": archived,
            "documents": 0,
            "chunks": 0,
            "schema": 0,
            "inbox_pending": 0,
            "inbox_unreadable": 0,
        }

    async def list_active_for_backfill(self, scope: str | None) -> list[dict[str, Any]]:
        out = []
        for r in self.rows.values():
            if r["status"] != "active":
                continue
            if scope and r["scope"] not in (scope, "global"):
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
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        cutoff = datetime.now(timezone.utc) - timedelta(days=stale_days)
        active = []
        stale = []
        for r in self.rows.values():
            if r["status"] != "active":
                continue
            if scope and r["scope"] not in (scope, "global"):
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
            if scope and r["scope"] not in (scope, "global"):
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
            hits.append(Hit("memory", r["id"], sim, sim, _copy_row(r)))
        hits.sort(key=lambda h: h.score, reverse=True)
        hits = hits[:k]
        if count_access:
            for h in hits:
                self.rows[h.id]["access_count"] += 1
                self.rows[h.id]["last_accessed_at"] = self._tick()
        return hits

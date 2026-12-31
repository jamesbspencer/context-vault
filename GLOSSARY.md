# memd

A local-only persistent knowledge vault shared across AI coding agents and clients, separating curated trusted memories from ingested untrusted documents.

## Language

### Core Knowledge

**Memory**:
A curated, trusted unit of durable knowledge authored for future sessions, identified uniquely by its **Scope** and slug name.
_Avoid_: Note, snippet, entry, fact

**Memory Chunk**:
A child fragment of an **Oversized** **Memory**, kept so long memories remain fully recallable in search without splitting the parent **Memory**.
_Avoid_: Chunk (bare), slice, segment

**Memory Type**:
The classification of a **Memory** into one of four categories: `user` (facts or preferences about the person or team), `feedback` (corrections, rules, or working agreements), `project` (evolving state, goals, or decisions for a project), or `reference` (pointers to external systems, locations, or resources).
_Avoid_: Kind, category

**Document**:
An ingested, untrusted copy of material from a **Document Source**, kept for search and citation alongside **Memories**.
_Avoid_: Memory, source, attachment

**Document Source**:
The origin kind from which a **Document** is ingested—currently web pages/PDFs or local text files, with wikis and code/docs repositories planned. All **Document Sources** are treated as untrusted data.
_Avoid_: Connector, plugin, collection

**Source Locator**:
The canonical identifier of a **Document** within its **Scope**, generalizing web URLs, local document paths, wiki pages, and repository files (with repository sources tracking freshness by commit).
_Avoid_: URL (when speaking generally across **Document Sources**), file path

**Document Chunk**:
A fragment of a **Document** with its heading context, used as the unit of search and retrieval for ingested content.
_Avoid_: Chunk (bare), passage, page

**Subpage**:
A child **Document** discovered and ingested while following links from a parent **Document**.
_Avoid_: Linked document, nested page

**Tag**:
A normalized label attached to a **Memory** or **Document** for filtering and grouping.
_Avoid_: Label, keyword, topic

### Scoping

**Scope**:
The ownership boundary of a **Memory** or **Document**—`global` (shared everywhere), `project:<key>` (owned by a single project identified by a **Project Key**, optionally assigned to a user or team), `user:<slug>` (strictly private personal scope, denied even to admins), or `team:<slug>` (shared team scope).
_Avoid_: Namespace, workspace, tenant

**Scope Visibility**:
The read-time rule deciding which **Scopes** a query can see: a project scope sees its own items, its owning `team:<slug>` (when team-owned), and `global`; `user:<slug>` and `team:<slug>` see themselves and `global`; `global` sees only `global`; and an omitted scope intersects with the caller's authorized **Scopes**.
_Avoid_: Scope (when referring to read visibility), inheritance

**Principal**:
The authenticated caller identity and preloaded authorization grants (`instance_role`, `team_roles`, `owned_projects`, `team_projects`, and `read_only` flag) evaluated by `AccessPolicy`. The single-user bootstrap token resolves to `BOOTSTRAP_ADMIN`.
_Avoid_: Session, account (when referring to resolved grants)

**User**:
A named person registered in `memd` with a unique slug, an instance role (`admin` or `member`), an active flag, and zero or more API tokens. Each **User** owns a strictly private `user:<slug>` **Scope** that no other **Principal**—including admins—can read or write.
_Avoid_: Account, profile, **Principal** (when referring to the stored identity record)

**Team**:
A named group of **Users** with a unique slug and per-member roles (`owner`, `editor`, or `viewer`), sharing a `team:<slug>` **Scope** and any `project:<key>` **Scopes** assigned to that **Team**.
_Avoid_: Group, org, workspace

**Project Key**:
The canonical identifier for a project in `project:<key>` **Scopes**, disambiguated across repositories that share a directory name and linked to one or more opaque repository identifiers.
_Avoid_: Repo name, directory name, project name

### Relationships

**Memory Link**:
A directed `[[name]]` cross-reference from one **Memory** to another, resolved within the source **Memory**'s **Scope Visibility**.
_Avoid_: Link (bare), reference, backlink (except when referring to incoming **Memory Links**)

**Supersession**:
A directional lineage relationship in which a newer **Memory** replaces an older **Memory**, marking the older **Memory** as deprecated by default while preserving both records in history.
_Avoid_: Overwrite, replacement link, **Memory Link**

### Lifecycle & Recall

**Active**:
The live lifecycle state of a **Memory** or **Document** that is eligible for default search and recall.
_Avoid_: Live, enabled, published

**Expired**:
The lifecycle state of a **Memory** whose expiration time has passed; mutually exclusive with **Active** and **Archived**, and excluded from default search and recall.
_Avoid_: Active (when expired), deleted, stale

**Archived**:
The soft-deleted lifecycle state of a **Memory** or **Document** removed from default search and recall while retained in history (and, for a **Memory**, eligible to be revived).
_Avoid_: Deleted, forgotten, purged

**Stale**:
An **Active** **Memory** that has gone long enough without update or recall to be flagged for review during **Daydream**, while remaining visible in search.
_Avoid_: Expired, obsolete, archived

**Oversized**:
An **Active** **Memory** too large for a single semantic search representation, so it is indexed through child **Memory Chunks** while remaining one **Memory**.
_Avoid_: Truncated, bloated, split memory

**Memory Revision**:
An immutable snapshot of a **Memory**'s prior state captured before an update, **Move**, or archival.
_Avoid_: Version, backup, diff

**Restore**:
Reverting a **Memory**'s content and metadata (such as **Tags**, expiration, and **Supersession**) from a **Memory Revision**, without changing its **Scope** or slug name.
_Avoid_: Undo (when referring to a **Move**), rollback

**Move**:
Relocating a **Memory** to a different **Scope** and/or slug name in place while preserving its identity and **Memory Revisions**; reverted by another **Move** rather than **Restore**.
_Avoid_: Rename (alone), migrate, copy-and-delete

### Transcript & Consolidation

**Transcript Inbox**:
The queue of finished agent sessions awaiting review so durable knowledge can be distilled into **Memories**.
_Avoid_: Queue (bare), backlog, history

**Inbox Session**:
A single session recorded in the **Transcript Inbox**, progressing from pending to reviewed (or becoming a **Parked Session** if its transcript cannot be read). When its **Project Key** could not be determined, it carries an unknown-scope flag so review asks for a **Scope** rather than defaulting to `global`.
_Avoid_: Queue item, transcript (when referring to the record)

**Parked Session**:
An **Inbox Session** whose transcript could not be read, held aside with its failure reason until retried or explicitly dismissed.
_Avoid_: Failed session, dropped session, unreadable queue item

**Daydream**:
The two-phase consolidation workflow: Phase 1 drains the **Transcript Inbox** into **Memories**, and Phase 2 reviews existing **Memories**—applying additive refinements directly and proposing merges, archives, and contradiction fixes for user approval.
_Avoid_: Cleanup, garbage collection, compaction

**Dream Report**:
The read-only consolidation output produced by **Daydream**, summarizing near-duplicates, broken **Memory Links**, **Expired** or expiring **Memories**, **Oversized** **Memories**, and **Stale** **Memories**.
_Avoid_: Health check, audit log

**Session Injection**:
The record that a **Memory** has already been surfaced into a session's context, preventing duplicate recall within the same session.
_Avoid_: Cache hit, impression, delivery log

# Plan: TiddlyWeb-style Bags & Recipes

## Context

The app currently creates isolated wikis — each wiki has its own SQLite DB and S3 prefix. Tiddlers cannot be shared. The goal is to enable **shareable tiddler templates and configurations**: shared wiki configuration layered across wikis, user-specific overrides that don't affect shared content, and shared data across wikis. The TiddlyWeb bags/recipes model achieves this cleanly.

**Clean break**: No backward compatibility with existing wikis. Existing data will be recreated from scratch.

---

## Architecture Summary

- **Bag**: A named collection of uniquely-titled tiddlers. The unit of storage on S3.
- **Recipe**: An ordered list of bags with priorities. Defines what a wiki contains.
- **Cascade**: Higher-priority bag's tiddler wins when the same title exists in multiple bags.
- **Hard rule: Only the top-priority bag in a recipe is writable.** All other bags are readonly. This dramatically simplifies conflict resolution, offline queues, and sync.
- **Bag tracking via `adaptorInfo`**: The TiddlyWiki sync adaptor's sideband channel passes `{bag: bag_id}` alongside tiddler data. No bag field in tiddler JSON. No SQLite lookup needed on writes.
- **Metadata in `registry.json`**: Bags and recipes live alongside wikis in the existing registry. No new config files.

### Example: Shared Template Wiki

```
Recipe: "Team Wiki Recipe"
  Priority 0 (readonly): "Core Plugins" bag     → $:/plugins/codemirror, $:/themes/...
  Priority 1 (readonly): "Team Templates" bag    → SharedMacros, StyleSheet, ViewTemplate
  Priority 2 (WRITABLE): "Alice's Content" bag   → MyNotes, SharedMacros (override)
```

Alice's wiki uses the shared plugins and templates. She can override `SharedMacros` by creating her own version — it goes into her writable bag (priority 2) and shadows the shared one. If she deletes her override, the shared version reappears. The shared bags are never modified by any single wiki.

---

## Implications & Risks (with mitigations)

### 1. Largest architectural change to the app
Every layer is affected. **Mitigation**: Incremental implementation — Phase 1-2 (local metadata + cascade) first, then Phase 3-4 (S3 changes). Clean break means no legacy code paths.

### 2. Cascade reveal on delete can confuse users
Deleting from the top bag may reveal a same-named tiddler from a lower bag. **Mitigation**: Use `adaptorInfo` to tell TiddlyWiki which bag a tiddler comes from. The TWikiAppPlugin can show a "shadowed" indicator and a confirmation on delete: "This will reveal the version from bag X."

### 3. Shared bags create implicit coupling between wikis
Editing a tiddler in Wiki A's shared bag changes Wiki B too. **Mitigation**: This is by design — shared bags are readonly in all wikis. Only the wiki's own top bag is writable. Changes to shared bags happen outside any single wiki (via bag management UI or direct S3 upload).

### 4. S3 sync cost increases with recipe size
N bags = N `list_objects_v2` calls per sync. **Mitigation**: For readonly bags, sync frequency can be much lower (check once on wiki open, not every 30s poll). Only the writable bag needs frequent polling.

### 5. Plugin tiddlers in shared bags affect HTML baking
A shared plugin bag update invalidates HTML cache for all wikis using it. **Mitigation**: Already accepted — bake check happens on each wiki open.

---

## Alternatives Considered

### Alternative 1: Template Inheritance (simpler, less flexible)
Each wiki could have a `template_wiki_id` field pointing to a "parent" wiki. On open, the parent's tiddlers are loaded first, then the child's tiddlers overlay them. Essentially two-layer only (parent + child).

**Pros**: Very simple to implement — just load two SQLite DBs in sequence. No new data model beyond a single field.
**Cons**: Only 2 layers (no multi-level composition). A "template wiki" can't itself inherit from another. Changing the template requires reopening the wiki. No concept of sharing just a *subset* of tiddlers — it's all-or-nothing. Breaks down when you want different wikis to share different subsets (e.g., Wiki A shares plugins with Wiki B, and data with Wiki C).

**Verdict**: Works for the simplest case (one shared template) but doesn't scale to the layered configuration + selective sharing you described.

### Alternative 2: Tiddler Tags/Namespaces for Sharing
Instead of bags, tiddlers could be tagged or namespaced (e.g., `shared:team-config/MyMacro`). A wiki's "import list" specifies which namespaces to include from S3. Tiddler titles are the sharing mechanism — no separate container concept.

**Pros**: No new data model. Sharing is just a filter on existing tiddlers. Familiar TiddlyWiki tag semantics.
**Cons**: Namespace collisions are likely. No priority/override mechanism — if two namespaces have the same logical tiddler, there's no clean resolution. Editing a "shared" tiddler is ambiguous (does it change the shared version or create a local copy?). S3 layout doesn't change so tiddlers are still siloed per wiki unless you build a separate "shared namespace" bucket — which converges back toward bags.

**Verdict**: Elegant on the surface but the lack of cascade/override makes it unsuitable for layered configuration.

### Alternative 3: Git-style Branching
Each wiki is a "branch" of a base repository. Shared content lives on "main" and wikis are branches that can merge upstream changes. Overrides are just local commits.

**Pros**: Powerful merge semantics. Version history is built-in.
**Cons**: Massively over-engineered for this use case. Would require implementing a merge engine for JSON tiddlers. Git semantics don't map cleanly to TiddlyWiki's model. Users don't think in terms of branches/merges.

**Verdict**: Wrong abstraction level entirely.

### Recommendation
Bags/recipes with the "only top bag writable" simplification is the right choice. It provides clean multi-layer composition, selective sharing, and natural override semantics without the complexity of the alternatives. The cascading-layers pattern is proven in TiddlyWeb and maps directly to your requirements.

---

## Implementation Plan

### Phase 1: Foundation — `BagRecipeManager`

**New file**: `src/api/bag_recipe_manager.py`

Metadata stored in `registry.json` (extends existing structure):

```json
{
  "wikis": [...],
  "bags": [
    {
      "id": "uuid",
      "name": "Core Plugins",
      "description": "Shared plugins across all wikis",
      "created_at": "...",
      "updated_at": "..."
    }
  ],
  "recipes": [
    {
      "id": "uuid",
      "name": "Team Wiki Recipe",
      "description": "...",
      "bags": [
        {"bag_id": "uuid-1", "priority": 0},
        {"bag_id": "uuid-2", "priority": 1}
      ],
      "created_at": "...",
      "updated_at": "..."
    }
  ],
  "settings": {"last_wiki_id": 0, "default_wiki": null}
}
```

**Hard rule enforced**: The highest-priority bag in a recipe is always the only writable bag. All others are readonly. No `readonly` flag needed — it's implicit from position.

Class `BagRecipeManager`:
```python
class BagRecipeManager:
    def __init__(self, data_dir: Path): ...

    # Bag CRUD
    def create_bag(self, name: str, description: str = "") -> dict: ...
    def get_bag(self, bag_id: str) -> dict: ...
    def update_bag(self, bag_id: str, name=None, description=None) -> dict: ...
    def delete_bag(self, bag_id: str) -> bool: ...
    def list_bags(self) -> list[dict]: ...

    # Recipe CRUD
    def create_recipe(self, name: str, bag_entries: list[dict] = None) -> dict: ...
    def get_recipe(self, recipe_id: str) -> dict: ...
    def update_recipe(self, recipe_id: str, ...) -> dict: ...
    def delete_recipe(self, recipe_id: str) -> bool: ...
    def list_recipes(self) -> list[dict]: ...
    def add_bag_to_recipe(self, recipe_id: str, bag_id: str, priority: int) -> dict: ...
    def remove_bag_from_recipe(self, recipe_id: str, bag_id: str) -> dict: ...

    # Cascade resolution
    def resolve_cascade(self, recipe_id: str,
                        bag_contents: dict[str, dict[str, str]]
                        ) -> list[tuple[str, str, str]]:
        """Returns list of (bag_id, title, tiddler_json) — winning tiddlers."""
        ...

    def get_writable_bag(self, recipe_id: str) -> str:
        """Returns the highest-priority bag_id (the only writable one)."""
        ...

    def get_readonly_bags(self, recipe_id: str) -> list[str]:
        """Returns all bag_ids except the writable one."""
        ...

    def is_writable_bag(self, recipe_id: str, bag_id: str) -> bool:
        """True only for the highest-priority bag."""
        ...
```

**Modify**: [wiki_manager.py](src/api/wiki_manager.py)
- `create_wiki()` requires `recipe_id` parameter
- When not provided, auto-create a default bag + single-bag recipe
- Wiki metadata gains `recipe_id` field
- Registry sync methods updated to include bags/recipes sections

### Phase 2: Local Storage — Bag-level tiddler cache + cascade

**Modify**: [tiddler_store.py](src/api/tiddler_store.py)

New table in `_init_database()`:
```sql
CREATE TABLE IF NOT EXISTS bag_tiddlers (
    bag_id TEXT NOT NULL,
    title TEXT NOT NULL,
    tiddler_data JSON NOT NULL,
    PRIMARY KEY (bag_id, title)
);
CREATE INDEX IF NOT EXISTS idx_bag_tiddlers_title ON bag_tiddlers(title);
```

New methods:
- `put_bag_tiddler(bag_id, title, tiddler_json, source='tiddlywiki')` — store in `bag_tiddlers`
- `get_bag_tiddler(bag_id, title) -> Optional[str]` — read from `bag_tiddlers`
- `delete_bag_tiddler(bag_id, title, source='tiddlywiki') -> bool`
- `get_all_bag_tiddlers(bag_id) -> list[dict]` — all tiddlers in a bag
- `get_bag_contents_for_recipe(bag_ids: list[str]) -> dict[str, dict[str, str]]` — `{bag_id: {title: tiddler_json}}`
- `apply_cascade(cascade_result: list[tuple[str, str, str]])` — replace `tiddlers` table with cascade result (list of `(bag_id, title, tiddler_json)`)

Existing `s3_etag_cache` table: recreate with compound PK `(bag_id, title_hash)`. Update all etag methods to accept `bag_id`.

Existing `offline_queue` table: add `bag_id TEXT` column. Since only the top bag is writable, all queue items will have the same bag_id per wiki — but storing it explicitly keeps the model clean.

### Phase 3: S3 Path Changes

**Modify**: [s3_sync_manager.py](src/api/s3_sync_manager.py)

New S3 layout:
```
s3://bucket/
  registry.json              # wikis + bags + recipes metadata
  bags/
    {bag_id}/
      tiddlers/
        {sha256(title)}.json
  wikis/
    {wiki_id}/
      wiki.html              # baked HTML (kept per-wiki)
```

New methods:
```python
def _get_bag_tiddler_key(self, bag_id: str, title_hash: str) -> str:
    return f"bags/{bag_id}/tiddlers/{title_hash}.json"

def upload_bag_tiddler(self, bag_id: str, title: str, tiddler_json: str) -> str: ...
def download_bag_tiddler(self, bag_id: str, title_hash: str) -> Optional[dict]: ...
def delete_bag_tiddler(self, bag_id: str, title_hash: str) -> bool: ...
def list_bag_objects_with_etags(self, bag_id: str) -> dict: ...
def batch_download_bag_tiddlers(self, bag_id: str, title_hashes: list) -> list: ...
def delete_bag_from_s3(self, bag_id: str) -> dict: ...
```

Old `wikis/{wiki_id}/tiddlers/` methods can be removed (clean break).

### Phase 4: Bag-Aware Sync Coordinator

**Modify**: [sync_coordinator.py](src/api/sync_coordinator.py)

Constructor gains `bag_recipe_manager` and `recipe_id` parameters.

**Key simplification**: Only the writable (top) bag needs push sync. Readonly bags only need pull.

`sync_and_get_changes()` flow:
1. **Push**: Process offline queue → push to writable bag's S3 path only
2. **Pull writable bag**: Check writable bag on S3 for remote changes (other devices editing the same wiki)
3. **Pull readonly bags**: Check each readonly bag for changes (less frequent — can be throttled)
4. **Recompute cascade**: From all `bag_tiddlers` data
5. **Diff**: Compare new cascade against current `tiddlers` table
6. **Apply**: Update `tiddlers` table with cascade result
7. **Report**: Return modifications/deletions to TiddlyWiki

`queue_push(title, operation, tiddler_data, bag_id)`:
- `bag_id` is always the writable bag (passed from WikiWindowAPI via adaptorInfo)
- Push to `bags/{bag_id}/tiddlers/{hash}.json`
- Reject if `bag_id` is not the writable bag (defense in depth)

New source value `'cascade'` prevents sync callbacks during cascade recomputation.

**Readonly bag sync optimization**: Readonly bags are synced less frequently:
- Full sync on wiki open
- Periodic check every 5 minutes (vs 30s for writable bag)
- Or manual "refresh shared content" button

### Phase 5: API Layer Integration

**Modify**: [main.py](src/main.py)

**WikiWindowAPI changes:**
- Constructor gains `bag_recipe_manager` and `recipe_id`
- `put_tiddler(title, tiddler_json, adaptor_info=None)`:
  1. Extract `bag_id` from `adaptor_info` (passed by TiddlyWiki syncer)
  2. If no adaptor_info (new tiddler): use writable bag from `get_writable_bag(recipe_id)`
  3. If `bag_id` is a readonly bag: reject with error
  4. Store in `bag_tiddlers(bag_id, title, tiddler_json)`
  5. Recompute cascade for this title → update `tiddlers` table
  6. Trigger sync callback with `bag_id`
  7. Return `adaptor_info: {bag: bag_id}` in response
- `delete_tiddler(title, adaptor_info=None)`:
  1. Extract `bag_id` from `adaptor_info`
  2. If readonly bag: reject
  3. Delete from `bag_tiddlers(bag_id, title)`
  4. Recompute cascade for this title:
     - If same title exists in lower-priority bag → REVEAL (promote to `tiddlers`)
     - If no other version → delete from `tiddlers`
  5. Queue S3 delete for writable bag path
  6. Return `{revealed: true/false}` so TiddlyWiki can reload if needed
- `get_tiddler(title) -> str`:
  - Read from `tiddlers` table (post-cascade, unchanged)
  - Also return `adaptor_info: {bag: bag_id}` by looking up the title in `bag_tiddlers`
- `get_updated_tiddlers(since, current_tiddlers)`:
  - Trigger sync (push writable bag, pull all bags, cascade)
  - Return modifications/deletions from `tiddlers` table
  - Include `adaptor_info` for each modified tiddler
- New: `_recompute_cascade_for_title(title) -> Optional[tuple[str, dict]]`
  - Scan `bag_tiddlers` for this title across all recipe bags, ordered by priority
  - Highest-priority version wins → update `tiddlers` table
  - Returns `(bag_id, tiddler)` of winner, or None
- New: `_recompute_full_cascade()` — full cascade from all `bag_tiddlers`
- New: `get_wiki_bags() -> list` — returns bags in recipe with names, priorities, writable flag
- New: `_inject_bag_metadata()` — inject `$:/temp/BagMetadata` system tiddler after boot so TiddlyWiki plugin can show bag indicators

**MultiWikiApp changes:**
- Initialize `BagRecipeManager` in `__init__()`
- Pass to `WikiWindowAPI` in `open_wiki()`
- `create_wiki()` accepts optional `recipe_id`; auto-creates default bag+recipe if omitted
- New API methods for React frontend:
  - `create_bag(name, description)`
  - `list_bags()`
  - `delete_bag(bag_id)` — with safety check (reject if bag is in any recipe)
  - `create_recipe(name, bag_entries)`
  - `list_recipes()`
  - `update_recipe(recipe_id, bag_entries)`
  - `delete_recipe(recipe_id)` — with safety check (reject if recipe is used by any wiki)
  - `get_recipe_details(recipe_id)` — bags with names and priorities
- Registry sync: include bags/recipes in `registry.json` upload/download

### Phase 6: TWikiAppPlugin JS Changes (outline)

The existing TiddlyWiki sync adaptor plugin needs small extensions:
- `getTiddlerInfo(tiddler)` — return `{bag: bag_id}` from cached adaptor_info
- `saveTiddler(tiddler)` — pass `adaptor_info.bag` to `put_tiddler()` call
- `deleteTiddler(title)` — pass `adaptor_info.bag` to `delete_tiddler()` call
- After boot: read `$:/temp/BagMetadata` to get readonly bag list and bag names
- Optional UI: show bag name badge on tiddlers, "shadowed" indicator, delete confirmation for cascade reveal

### Phase 7: React Frontend (outline)

- Bag management screen: create, list, delete bags
- Recipe management screen: create recipes, drag-and-drop bag ordering
- Wiki creation form: recipe picker (or auto-create default)
- Wiki detail: show which recipe/bags the wiki uses

---

## Key Design Decisions

| Decision | Choice | Rationale |
|----------|--------|-----------|
| Write policy | **Only top bag is writable** (hard rule) | Massively simplifies sync, conflicts, offline queue |
| Bag tracking | **adaptorInfo sideband** | TiddlyWiki passes bag_id back on save/delete. No bag field in tiddler JSON. No SQLite lookup on writes. |
| Metadata storage | **registry.json** (extended) | Single source of truth, already synced to S3 |
| Cascade direction | Higher priority number wins | Intuitive: "higher = wins" |
| Legacy support | **Clean break** | No migration code, no backward compatibility |
| Readonly sync frequency | Lower (5min vs 30s) | Readonly bags change rarely; reduces S3 API cost |
| Single user | Yes | No multi-user permissions needed |

---

## Files to Modify/Create

| File | Change | Effort |
|------|--------|--------|
| `src/api/bag_recipe_manager.py` | **NEW** — bags, recipes, cascade logic | High |
| `src/api/tiddler_store.py` | Add `bag_tiddlers` table, bag CRUD, cascade apply, etag refactor | High |
| `src/api/sync_coordinator.py` | Bag-aware sync, per-bag pull, cascade recompute, simplified push (writable bag only) | High |
| `src/main.py` | Bag-aware CRUD with adaptorInfo, cascade methods, new API surface | High |
| `src/api/s3_sync_manager.py` | Bag-scoped S3 methods, remove old wiki-scoped tiddler methods | Medium |
| `src/api/wiki_manager.py` | `recipe_id` field, extended registry with bags/recipes | Medium |
| `src/api/__init__.py` | Export `BagRecipeManager` | Trivial |
| TWikiAppPlugin JS | adaptorInfo support, bag metadata injection | Medium |

---

## Manual Testing

**Test 1 — Basic wiki with default bag**: Create a wiki via the UI (no recipe specified). Open it. Create a few tiddlers. Verify they save and reload correctly. Check S3 and confirm tiddlers are under `bags/{auto-created-bag-id}/tiddlers/`.

**Test 2 — Shared template bag**: Create a bag called "Team Templates" and add a few tiddlers to it directly (via a wiki that uses it as its writable bag). Create a new recipe with "Team Templates" at priority 0 and a fresh "My Content" bag at priority 1. Create a wiki with this recipe. Open it — verify you see the shared tiddlers from "Team Templates" alongside your own content.

**Test 3 — Cascade override + reveal**: In the wiki from Test 2, create a tiddler with the same title as one from "Team Templates". Verify your version is shown (override). Delete your version — verify the shared version reappears (reveal).

**Test 4 — Readonly enforcement**: In the wiki from Test 2, try to edit one of the "Team Templates" tiddlers. Verify the edit goes to your writable bag, not the shared bag. Check S3 to confirm the shared bag is untouched.

**Test 5 — Cross-wiki sharing**: Create a second wiki using the same "Team Templates" bag but a different writable bag. Verify both wikis see the same shared tiddlers. Add a tiddler to the shared bag (via its own wiki). Sync the second wiki — verify the new tiddler appears.

# PAT-411 — Impact Analysis: N Models per Product (Model Versioning)

Status: **Closed** (2026-12-03). PAT-411 is closed without implementing N:1; full model versioning is deferred to a separate backlog task. The PAT-410 stopgap (`GET /products` picks the latest model) remains in place.
Scope: `threat.models` ↔ `public.products` cardinality, from 1:1 to N:1
Related: PAT-410 (products page `each_key_duplicate` crash — fixed), PAT-326 (`product_id` introduced), PAT-398 (product SLE), PAT-399 (`threat_impact`)

## 1. Summary

`threat.models.product_id -> public.products.id` is documented and treated as **1:1** in several places, but the relationship is **not enforced** and the product side has already been relaxed on purpose to let the automated production of threat models from FDA device submissions create more than one model for a product.

The goal is to make **N models per product** a first-class, intended relationship so a product can carry multiple model **versions**.

The good news: the codebase is already mostly N-tolerant, because the primary join direction (`models -> products`) cannot fan out. The real risk is concentrated in four areas:

1. **"Which model is the current one?" is decided inconsistently** in three different ways in three places (latest `updated_at`, latest `id`, active model).
2. **Product-level SLE aggregates across models** (`product_sle_after_mitigation` sums them), which silently double-counts once two models of a product both carry scored threats.
3. **The product↔model link is created two different ways** — `product_id` (FDA submission path) and a `name LIKE '%submission_number%'` / `'+PRODUCT'` naming convention — and the de-duplication is name-based, which is what produced the duplicate in the first place.
4. **The frontend assumes one model per product row**, so a product with several models needs a representation (a version selector) rather than a single link.

Recommendation: do **not** re-add the unique constraint. Instead, standardise "current model" resolution in one place, stop aggregating product SLE across versions, and give the products page a version selector. Details in §5 and §6.

## 2. History: how the 1:1 assumption arose and was relaxed

- Commit `a884fb5` ("Add product_id to threat.models and update products table") added `threat.models.product_id` and, in the same migration, a **unique constraint**:

  ```sql
  -- backend/db/20260826-pat-326-model-product_id.sql
  ALTER TABLE threat.models ADD COLUMN product_id integer default null references public.products(id);
  ...
  ALTER TABLE threat.models ADD CONSTRAINT models_product_id_unique UNIQUE (product_id);
  ```

- That constraint is **absent from the live database today**. `\d threat.models` shows only `projects_pkey` and `models_product_id_fkey`. No committed migration drops it, and `git log -S"models_product_id_unique"` finds only the commit that added it — so the constraint was dropped **out-of-band** (manual `ALTER TABLE`), i.e. the relaxation was deliberate but not recorded in version control.

- The relaxation was made so the **automated production of threat models from FDA device submissions** could produce more than one model per product (re-runs, and eventually explicit versions).

- `backend/db/AGENTS.MD` (18–30) still documents the 1:1 rule and flags that it is "not enforced … several callers rely on one model per product". That note is now stale in two ways: the constraint is gone, and the live data already violates 1:1.

**Action item:** the schema drift (migration says unique, live DB says not) should be reconciled — either record the drop in a migration, or delete the stale `ADD CONSTRAINT` line — so a fresh `pattern_factory_schema.sql` restore does not re-introduce the constraint.

## 3. Current state (verified against the live DB)

### 3.1 Schema

- `threat.models.product_id` is `integer`; `public.products.id` is `bigint`. Comparisons widen implicitly, but any function that takes `integer` (e.g. `threat.threat_impact(model_id)`) needs an explicit `m.id::integer`.
- Constraints on `threat.models`: `projects_pkey` (PK on `id`), `models_product_id_fkey` (FK `product_id -> products.id`). **No unique index on `product_id`.**
- There is **no index on `product_id`** at all, which matters for the "latest model for this product" lookups described below.

### 3.2 Data

- 1515 models total; 1502 carry a `product_id`; 1501 distinct `product_id`s → **exactly one product has two models** today.
- The offending row is product `190` (`BioTraceIO Vision  (V1.7)`):

  - model `244` — `BioTraceIO Vision  (V1.7)` (no suffix), created 2026-08-26, 12 threats
  - model `1814` — `BioTraceIO Vision  (V1.7)+PRODUCT`, created 2026-11-29, 12 threats

  This is what produced the `each_key_duplicate` crash on the products page (PAT-410): `GET /products` used a plain `LEFT JOIN threat.models m ON m.product_id = p.id`, which fanned the product row out into two rows with the same `id`, breaking the page's keyed `{#each filteredProducts as p (p.id)}`.

### 3.3 How the link is created today

Two different mechanisms coexist:

- **`product_id` (explicit FK)** — set only by the FDA-submission generation path:
  `products_threats_service.get_or_create_model_for_submission()` (`backend/services/products_threats_service.py:121`) inserts `threat.models (name, product_id, ...)` with `product_id` populated (`:150`). It names the model `{device}+PRODUCT` and de-duplicates by **submission number embedded in the name**:

  ```sql
  SELECT id FROM threat.models WHERE name LIKE '%<submission_number>%' LIMIT 1
  ```

  This is the likely origin of the duplicate: de-dup keys off the name, not `product_id`, so a differently-named model for the same product slips through and a second `product_id` row is created.

- **Name convention only** — the other generators create models **without** `product_id`:
  - `basis_threats_service.create_model()` (`:137`, `+GENTHREAT`) — used by `bin/genthreat` / `bin/batch-genthreat`
  - `threat_selector_service.create_model()` (`:104`, `+SELTHREAT`) — used by `bin/selthreat`
  - The CARD/GENERATE flow (`backend/pitboss/agents.py:1469`) does not create a model at all — it writes threats into the **currently active model**.

  These rely on the `'+PRODUCT'`/`'{device}+{suffix}'` naming convention, which `public.model_product` decodes with `substring(name, 1, strpos(name,'+PRODUCT')-1)`.

- The API cannot set the link: `ModelCreate` / `ModelUpdate` (`backend/services/models.py:282`, `:292`) have no `product_id` field, and `create_model` / `update_model` (`backend/services/api.py:1049`, `:1089`) do not write it.

## 4. Impact surface

### 4.1 Database objects

Views/materialized views that reference `threat.models` (from `pg_class`/`pg_get_viewdef`):

- **`public.product_sle_after_mitigation`** — joins products↔orgs and rolls model SLE up to the product, **summing across the product's models** (`product_sle` CTE, `GROUP BY m.product_id`). Already written for N models, but "sum" is the wrong aggregation for *versions* (see §5C).
- **`public.ENTERPRISE_RISK_TOP_5_SLE`** — `threats -> models -> products -> orgs`, ranks top-5 per org. N-tolerant (aggregates at org level) but every model of a product contributes, so versions inflate an org's threat pool.
- **`public.model_product`** — name-based (`p.device = substring(m.name,1,strpos(m.name,'+PRODUCT')-1)`), one row per matching (model, product) pair; excludes models without `'+PRODUCT'`. No runtime references found outside the PAT-326 migration; treat as legacy.
- **`public.PROJECTS`** — `SELECT name, description FROM threat.models` (no product join). Misleadingly named; N-safe.
- **`public.WCRT`** — filters models by `name = 'Baseline'`. N-safe.
- **`threat.v_threat_countermeasures_with_class`** — references `threat.models` but not `products`. N-safe.
- **`public.THRIM`** — pinned to the active model via `threat.threat_impact`. Not product-joined, but see the "active vs latest" tension in §5B.

Denormalised state that depends on the link:

- **`public.products.sle_after_mitigation`** — one-time backfill from `product_sle_after_mitigation` (`backend/db/20261020-pat-398-products-tag-sle-after-mitigation.sql:42`), **not a trigger**. It drifts whenever models/threats change, and it inherits the view's cross-model summation.
- **`public.products.process_flag`** — set true once a product has been through basis-threat generation (`basis_threats_service.mark_product_processed`, `:447`). Per-product, not per-model.

### 4.2 Backend API (`backend/services/api.py`)

- **`GET /products`** (`:2015`) — **fixed in PAT-410**: `LEFT JOIN LATERAL (... ORDER BY m.updated_at DESC, m.id DESC LIMIT 1)`, so one row per product carrying the **most recently updated** model's `id`.
- **`GET /models`** (`:1037`) and **`GET /models/{id}`** (`:1075`) — `models LEFT JOIN products ON m.product_id = p.id`; safe direction (one product per model), N-safe.
- **`GET /products/{id}`** (`:2080`) — does **not** join models; N-safe.
- **`POST/PUT /models`** (`:1049`, `:1089`) — no `product_id`; cannot create a version link via the API.
- **`_activate_product`** (`:2643`) — chooses the run's model with

  ```sql
  SELECT id FROM threat.models WHERE product_id = $1 ORDER BY id DESC LIMIT 1
  ```

  i.e. **latest by `id`**, and snapshots it into `experiment_run.model_id`. N-tolerant, but **inconsistent with `GET /products`**, which now uses `updated_at DESC`. Two callers, two definitions of "latest" (see §5B).
- **`GET /model-risk/{model_id}`** (`:1971`) — keyed by an explicit model id; the caller must decide which one.

### 4.3 Services and CLI

- `products_threats_service` (`bin/product-threats`) — **the FDA-submission path**; creates/looks up models with `product_id` (see §3.3). Primary place to change if versions are to be modelled explicitly.
- `basis_threats_service` (`bin/genthreat`, `bin/batch-genthreat`) and `threat_selector_service` (`bin/selthreat`) — create models **without** `product_id`; name-only. If versions must be queryable by product, these need to set `product_id` too (they already know the product).
- `threat_selector_service.load_canonical_threats` (`:150`) joins `threat.threat_provenance tp -> public.products p ON tp.product_id = p.id` — provenance-based, N-safe.
- `feelgood_service`, `profile_service`, `openfda_service`, `fda_primary_source`, `fda_devices_lookup` (`bin/product-superiority`, `bin/product-profile`, `bin/fda-primary`, `bin/fda-devices-lookup`, `bin/openfda`) — operate on `products.id`, not the models link. **Unaffected.**
- `pitboss/competitors.py`, `pitboss/feelgood.py`, `pitboss/profile.py` — product-scoped; **unaffected**.

### 4.4 Frontend (`src/`)

- `routes/products/+page.svelte` — the row's model action links to `/model-risk/{model_id}` (single model). With N models this needs a **version selector** or a "latest version" indicator.
- `routes/models/+page.svelte` — `Details` column shows `product_id`; the PAT-410 `Updated` column was added here.
- `routes/model-risk/[model_id]/+page.svelte` — per-model; fine.
- `routes/enterprise-risk/[org_id]/+page.svelte` — org-level; inherits any change in `ENTERPRISE_RISK_TOP_5_SLE`.
- `lib/db.ts` (`Product.model_id` comment: "threat.models.id; 1:1 with this product") and `lib/types/models.ts` — **comments assert 1:1 and are now wrong**.
- `lib/modeStore.ts` — tracks the single active model.

## 5. Decisions required

**A. What is a "version"?** Today `threat.models` has a free-text `version` column (surfaced as `Model.version` / `ModelCreate.version`) that is not used for identity. Decide whether a version is: a separate `threat.models` row (N:1), or a `version` value within a row. N:1 is assumed by this analysis.

**B. What does "current model" mean?** Three competing definitions exist:
   - latest `updated_at` (`GET /products`, PAT-410)
   - latest `id` (`_activate_product`, experiments)
   - the user's active model (`public.active_models`, CARD generation, `THRIM`)

   Pick one precedence (e.g. *active model if it belongs to the product, else latest by `updated_at`*) and centralise it.

**C. Product-level roll-ups: aggregate or select?** `product_sle_after_mitigation` **sums** across a product's models. For versions this double-counts. Verified on product 190: the view reports `1,843,800`, which equals model 244's own total; model 1814 currently contributes `0` because `threat.threat_impact(1814)` returns no scored rows (its 12 threats have no core-asset links). So there is **no double-count today**, but the mechanism is latent — the moment a second version carries scored threats, the product figure inflates. Decide: latest-version-only, or sum only non-superseded versions.

**D. UI representation.** Products page: version selector / "latest" badge. Models page: group rows by product (or show a version column).

**E. Link hygiene.** Backfill `product_id` for name-only models (`genthreat`/`selthreat`), and replace the `name LIKE '%submission_number%'` de-dup in `get_or_create_model_for_submission` with a `product_id`-based lookup. Decide the fate of the legacy `public.model_product` view.

**F. Constraint & indexing.** Keep the unique constraint **off** (N:1 is now intended). Add a **non-unique index** on `threat.models(product_id)` to support the "latest for product" lookups.

## 6. Recommended staged plan

1. **Decide §5B and §5C** — cheapest, highest leverage; everything else depends on these two definitions.
2. **Centralise "current model for product".** Add one helper (a SQL function `threat.latest_model_for_product(product_id)` or a shared Python helper) and use it in `GET /products` and `_activate_product` so both agree. Removes the `updated_at` vs `id` split.
3. **Fix product-level SLE** to match the §5C decision (likely: use the latest/active version, not the sum).
4. **Make the generators set `product_id`** (`basis_threats_service`, `threat_selector_service`) and switch `get_or_create_model_for_submission` de-dup to `product_id`.
5. **Frontend:** version selector on the products page; group/annotate versions on the models page; correct the `1:1` comments in `lib/db.ts` / `lib/types/models.ts`.
6. **Data + schema hygiene:** repair product 190 (merge or keep-as-versions), add the `product_id` index, and reconcile the PAT-326 migration with the live schema (record the constraint drop).
7. **Update `backend/db/AGENTS.MD`** to state N:1 and the chosen "current model" rule.

## 7. Appendix

### 7.1 Call-site inventory (product↔model joins)

Product-side joins that must not fan out (the class that broke PAT-410):
- `backend/services/api.py:2015` — `GET /products` (**fixed**, LATERAL latest)
- `backend/services/api.py:2643` — `_activate_product` model pick (`ORDER BY id DESC`)
- `backend/services/products_threats_service.py:121-163` — model creation with `product_id`
- `backend/services/basis_threats_service.py:137` — model creation (no `product_id`)
- `backend/services/threat_selector_service.py:104` — model creation (no `product_id`)
- `backend/services/threat_selector_service.py:162` — `threat_provenance -> products` (N-safe)
- `backend/services/basis_threats_service.py:447` — `products.process_flag`

Model-side joins (one product per model — N-safe):
- `backend/services/api.py:1037`, `:1075` — `GET /models`, `GET /models/{id}`

DB objects: `public.product_sle_after_mitigation`, `public.ENTERPRISE_RISK_TOP_5_SLE`, `public.model_product`, `public.PROJECTS`, `public.WCRT`, `threat.v_threat_countermeasures_with_class`, `public.THRIM`.

Frontend: `routes/products/+page.svelte`, `routes/models/+page.svelte`, `routes/model-risk/[model_id]/+page.svelte`, `routes/enterprise-risk/[org_id]/+page.svelte`, `lib/db.ts`, `lib/types/models.ts`, `lib/modeStore.ts`.

### 7.2 Verification queries

```sql
-- products with more than one model (the PAT-410 fan-out condition)
SELECT p.id, count(*) AS model_rows
FROM public.products p
JOIN threat.models m ON m.product_id = p.id
WHERE p.deleted_at IS NULL
GROUP BY p.id HAVING count(*) > 1;

-- models missing a product_id but named for a product (name-only link)
SELECT id, name FROM threat.models
WHERE product_id IS NULL AND name LIKE '%+PRODUCT%';

-- confirm the unique constraint is absent (should return 0 rows)
SELECT conname FROM pg_constraint
WHERE conrelid = 'threat.models'::regclass AND contype = 'u';

-- current schema/index state of threat.models
SELECT indexname, indexdef FROM pg_indexes
WHERE schemaname = 'threat' AND tablename = 'models';
```

### 7.3 Open questions

- Was model `244` (no `+PRODUCT` suffix, created the same day as the PAT-326 migration) meant to be superseded by `1814`, or is it a distinct model? Its `product_id` predates the `+PRODUCT` convention, so it may have been set manually.
- Should the CARD/GENERATE flow keep writing into the active model, or create/append to a per-product version?
- Does `products.sle_after_mitigation` need to become a trigger/view (currently a manual one-time backfill)?

## 8. Outcome

**Closed 2026-12-03.** No N:1 work was implemented under PAT-411; this document stands as the impact analysis. Rationale: the live data is still effectively 1:1 (only product 190 has two models), so reworking "current model" resolution, the product-SLE roll-up, the link-creation paths and the frontend outweighs the benefit today.

State at closure:

- `GET /products` uses the PAT-410 `LATERAL ... ORDER BY m.updated_at DESC, m.id DESC LIMIT 1` stopgap, so the products page is correct for the current data. Product 190's second model (1814) is simply not shown.
- The other "latest" definition (`_activate_product`, `ORDER BY id DESC`) and the active-model path are unchanged.
- `product_sle_after_mitigation` still sums across a product's models; no double-count occurs today because model 1814 contributes 0.

Next step: **full model versioning is tracked in a separate backlog task** (created in Linear). When that work starts, the decision list in §5 and the staged plan in §6 are the intended starting point.

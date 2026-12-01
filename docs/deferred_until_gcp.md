# Deferred Until the GCP Migration

**Decision (2026-12-01, Phase 3.5 Slice 1):** the researcher-attestation
half of Phase 3.5 (plan sections 1/6/7's `RESEARCHER_ATTESTATION` entry
point, evidence upload, and the queue UI's attestation-review side) is
**deferred until after** the planned infrastructure migration:
Render → Cloud Run, Neon → Cloud SQL, and a real object-storage backend
(Google Cloud Storage) for uploaded evidence. Only the `REVIEWER_DIRECT`
entry point (Slice 1) and the read-only "unverified" badge/count
(Slice 1b) shipped before this deferral.

The `AffiliationAttestation` table (migration
`backend/analytics/migrations/20261201_affiliation_attestation.sql`)
already carries the full schema for both entry points, including the
`RESEARCHER_ATTESTATION`-only columns (`ResearcherUserID`,
`AttestationChoice`, `EvidenceURL`, `EvidenceImageDataURI`, `UnlinkAction`)
— **so no schema rework is needed** when this work resumes; only
application code (service/views/serializers/notifications for the
attestation-submission and attestation-decision endpoints, plus the
frontend submission form and the queue UI's attestation side) is
deferred. One exception: `EvidenceImageDataURI` is a **placeholder**
column from Slice 1 planning, superseded by the decision below — see
item 2.

## Decision (2026-12-01): PDF evidence is REQUIRED

This overrides the earlier Slice-1-planning note that evidence would be
"image only (no PDF)." When the researcher-attestation flow is built
(after the GCP migration), evidence works like this:

- The researcher uploads a **PDF**, accepted up to **~20 MB**.
- The server keeps only the **first 2 pages** (trimmed with `pypdf`,
  already a project dependency — see `affiliation_verifier.py`), stored
  as a PDF in **Google Cloud Storage**, not in Postgres.
- An uploaded **image** and/or a **URL** are optional *additional*
  evidence alongside the required PDF — never a substitute for it.
- Upload validation: check the magic bytes (`%PDF-`) before accepting a
  file as a PDF; reject anything encrypted or that `pypdf` cannot parse.
- **Al-Baha auto-detect hint**: run the same text-matching this
  engagement already built for `affiliation_verifier.py`
  (`detect_albaha_in_text()` / `ALBAHA_IDENTIFIERS`) against the trimmed
  2 pages' extracted text at upload time, and show a hint ("this looks
  like it does/doesn't mention Al-Baha") to both the researcher (before
  they pick ALBAHA/NOT_ALBAHA) and the reviewer (in the queue's detail
  panel) — a UX nudge only, **never an auto-decision**; the reviewer still
  makes the real call.
- **Downloads are restricted** to `review_affiliation` holders (in the
  attestation's own tenant) and the attesting researcher themselves — no
  one else, including other researchers, can download another
  researcher's evidence file.

### Schema consequence

`AffiliationAttestation.EvidenceImageDataURI` (added in the Slice 1
migration) was planning-stage scaffolding for the now-superseded
image-only approach and is **not** the column this feature will actually
use. At GCP migration time, replace it with a real storage-backend/
object-key design — most likely a separate `AffiliationEvidence` table
rather than inline columns on `AffiliationAttestation`, since one
attestation can now carry up to three pieces of evidence (PDF + optional
image + optional URL), not one:

```
AffiliationEvidence
    EvidenceID       SERIAL PK
    AttestationID    FK -> AffiliationAttestation
    Kind             'PDF' | 'IMAGE' | 'URL'
    StorageBackend   e.g. 'gcs'
    StorageRef       the GCS object key (or the URL itself, for Kind='URL')
    Sha256           integrity/dedup check on upload
    SizeBytes
    AlbahaDetected   boolean | null -- the auto-detect hint's own result,
                     stored so the reviewer's detail panel doesn't need to
                     re-run detection on every page load
```
This is a sketch for that future design discussion, not a decision made
now — no migration adds this table today.

## Items deferred

1. **Researcher attestation** (Phase 3.5 Slices 2-3 as planned): the
   researcher-facing submission flow (ALBAHA / NOT_ALBAHA / NOT_MY_PAPER,
   with the evidence described above), the reviewer's approval/rejection
   of those attestations (including the `NOT_MY_PAPER` →
   `Authors."UserID" = NULL` unlink, never a delete — see the migration's
   own column comments), and the attestation side of the review queue UI.
   The `REVIEWER_DIRECT` side (Slice 1) and its `SUPERSEDED` fan-out logic
   are **not** deferred — already shipped, and already correctly handles
   a future `RESEARCHER_ATTESTATION` row superseding once this work
   resumes (no retrofit needed).

2. **PDF evidence support and its storage.** See the decision above for
   what is required (PDF, first 2 pages, magic-byte validation, the
   auto-detect hint, restricted downloads) and the schema consequence
   (`EvidenceImageDataURI` is a placeholder to be replaced, likely by a
   separate `AffiliationEvidence` table).

3. **The GCS storage backend itself.** Needs its own infrastructure
   decision when the migration happens: bucket layout/naming, lifecycle
   policy (evidence files have no retention requirement stated yet —
   decide one), and the access-control mechanism behind "downloads only
   by `review_affiliation` holders and the attesting researcher" (signed
   URLs with a short TTL vs. a backend proxy endpoint that itself checks
   the permission/ownership before streaming the file — the latter is the
   safer default unless signed-URL scoping is proven tight enough).

## What is NOT deferred

- `REVIEWER_DIRECT` (Slice 1): shipped.
- The read-only "unverified (pending review)" badge + per-researcher
  pending count on the profile (Slice 1b): shipped, frontend-only, no
  evidence/upload involved.
- Official KPIs: unaffected by any of the above, before or after this
  deferral — they were, are, and remain `AffiliationVerified = TRUE`-only
  (`backend/analytics/stats.py`, `backend/analytics/public_views.py`).

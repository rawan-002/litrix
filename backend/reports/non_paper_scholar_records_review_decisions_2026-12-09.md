# Non-paper Scholar-records review -- decisions (2026-12-09)

Production audit (`non_paper_scholar_records_audit_2026-12-09.sql`) reviewed by hand: 65 distinct candidates.

## Approved for exclusion (34 rows)

See `non_paper_scholar_records_approved_exclusions_2026-12-09.csv` -- the exact input to
`apply_non_paper_exclusion_fix.py`. Breakdown:

| ExcludedReason | PaperIDs |
|---|---|
| committee_or_editorial | 4560, 4836, 5056, 5506, 5509, 5512 |
| reviewer_acknowledgement | 6148, 6152, 6155, 6157 |
| book_front_back_matter | 7881, 7884, 7885, 7946, 5497 |
| proceedings_volume | 4241 |
| venue_name_as_title | 5052, 5457, 5507, 5956, 6187 |
| publisher_footer_as_title | 4007, 6040, 6042, 6069 |
| garbled_record | 6068, 6154, 6193, 6582, 5795 |
| erratum | 6708, 5965, 7494, 7574 |

5 of these 34 have `AffiliationVerified = TRUE` today: **7881, 7884, 5965, 7494, 7574**. They are
included in the exclusion deliberately -- the "verified_true" total drops from 1092 to 1087 as a
result. `apply_non_paper_exclusion_fix.py` does NOT skip `AffiliationVerified = TRUE` rows (unlike
`apply_wrong_doi_fix.py`'s `manual-review` protection) -- this CSV is itself the human review that
protection exists to defer to.

## Left for human review -- NOT excluded, NOT touched by any tool

**5003, 5034, 5600 (likely misattributed classic LDA paper), 5510, 7994.**

These matched one or more audit signals but were not clear enough to approve automatically. No
code or data change acts on them. Revisit by hand, or feed a future, separately-approved CSV
through the same apply tool.

## Follow-up logged, not fixed here

**7494 (Source=Scopus) and 7574 (Source=Scholar) are the same corrigendum.** Duplicate detection
missed this Scopus/Scholar pair -- both are being excluded in this round (both are in the approved
list above, under `erratum`), so the immediate junk-data problem is handled, but the underlying gap
in cross-source duplicate detection (it should have merged these two rows, or at least flagged the
collision, before either reached `AffiliationVerified = TRUE`) is unaddressed. Worth a dedicated
look at `backend/tools/` or wherever Scopus/Scholar merge logic lives, separately from this task.

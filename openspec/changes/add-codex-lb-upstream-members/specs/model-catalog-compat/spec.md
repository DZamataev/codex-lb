## ADDED Requirements

### Requirement: Member catalogs gate member eligibility

Each process MUST fetch every active member's catalog from `GET <origin>/backend-api/codex/models` on its own
schedule, without redirects, outside the plan-grouped registry. A member MUST be eligible for a model only when the
slug is in its catalog; a never-fetched member is ineligible, and after a failed fetch the previous catalog stays
usable for at most 3600 s.

#### Scenario: Slug outside the member catalog

- **WHEN** a request names a model that is not in the member's catalog
- **THEN** the member is not selected for it

### Requirement: Members bypass canonical additional-quota gating only

Members MUST be exempt from canonical additional-quota gating but keep their own standard quota gating. Public
`/models` listings MUST NOT change because of member catalogs.

#### Scenario: Quota-gated model in a member catalog

- **WHEN** a model is canonically additional-quota gated and present in a healthy member's catalog
- **THEN** the member is eligible for it and our `/models` listing is unchanged

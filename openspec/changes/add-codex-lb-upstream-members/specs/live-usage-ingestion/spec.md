## ADDED Requirements

### Requirement: Member responses are not ingested as live usage

Responses served by a codex-lb member MUST NOT feed live usage ingestion or the HTTP bridge rate-limit publisher;
member quota is learned only from the member usage poll.

#### Scenario: Member stream carries rate-limit data

- **WHEN** a member-served response stream contains `codex.rate_limits` data
- **THEN** no live usage row or published snapshot is written from it

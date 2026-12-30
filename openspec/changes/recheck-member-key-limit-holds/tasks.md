## 1. Implementation

- [x] 1.1 Admit a poll-originated `key_limit` hold to a usage poll every 1800 seconds
- [x] 1.2 Log each recheck
- [x] 1.3 Update the operator documentation and the superseded wording in the open member changes

## 2. Verification

- [x] 2.1 Regression through the usage updater: held, still exhausted, raised
- [x] 2.2 Failed recheck, rejected key, process restart, request-confirmed hold
- [x] 2.3 Strict OpenSpec validation

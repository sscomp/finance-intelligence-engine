# FIE Release Management 與 Production Registry

生效原則（Owner 2026-12-12 核准）：**GitHub master 負責開發整合，Release 負責固定交付版本，Production Registry 負責記錄機台實際運行版本。**

本文件為文件治理變更；不授權部署、服務重啟、資料庫操作、功能啟用或權限調整。

## 1. 三個獨立基線

| 層級 | 權威來源 | 規則 |
|---|---|---|
| Development / integration | GitHub master | 經 PR、review、CI 持續前進；不得把 master tip 等同 production |
| Release / delivery | Git tag + GitHub Release | 指向核准的完整 commit SHA；記錄 tree、artifact/dependency evidence、CI、限制、release notes；不移動、不覆寫既有 tag，修正採新版本 |
| Current production | 每主機的 deployment receipt + 本清冊 | 以實際啟動之 runtime identity、service、checkout/artifact identity、驗收證據及觀測時間為準；未確認時標 UNKNOWN，不推定等於最新 Release |

Release publication 與 production cutover 分別管理。發布 Release 不代表部署成功，也不授權新部署。既有 release 目錄與回復基線保持不變。不得為統一目錄而移動或覆寫現行 runtime。

## 2. REL-R4 固定交付紀錄（2026-12-12）

| 欄位 | 值 |
|---|---|
| Repository | sscomp/finance-intelligence-engine |
| Integration branch | master |
| Release engineering ID | REL-R4 (December 2026; not Phase 6.7B R4) |
| Application version | 6.1.0 |
| Approved delivery commit | f49fed0ac9e99113fbb86dce927e47dac90fbe98 |
| Approved tree (existing release evidence) | 811e4ce20871b3d9e8a2d4cfab362d9b82d77282 |
| Source PR | [#8](https://github.com/sscomp/finance-intelligence-engine/pull/8), merged |
| CI | [ci](https://github.com/sscomp/finance-intelligence-engine/actions/runs/48367160688) and [t2-yfinance-offline](https://github.com/sscomp/finance-intelligence-engine/actions/runs/48367160800), 3/3 jobs successful |
| Release tag | proposed: v6.1.0-rel-r4 (internal traceability label, SemVer prerelease syntax; not created) |
| GitHub Release | pending Draft publication; no Releases found at inventory on 2026-12-12 |
| Owner release decision | CLOSED (owner declaration) |
| Independent production acceptance | PARTIAL (post-cutover receipt missing) |

Historical tag `fie-6.7b-r4` is an annotated tag referring to commit `9c3be3a6c471b8309cd4e23f3e24c0d46035c242`, a different October 2026 release; do not move or reuse it. No new tag or release created by this document.

### Draft Release notes (proposed)

Title: FIE 6.1.0 — REL-R4

- Evidence freshness and PIT safety guards; source snapshots and passage citation verification; guarded synthetic industry-flow replay; raw layer fixture date correction.
- PR #8 merged, scoped CI 3/3 PASS. Do not claim full regression green: historical RC2 full discovery 2,821 tests / 13 failures / 6 errors / 111 skips; later scoped retests passed.
- Existing staging and preparation evidence retained. Owner declared REL-R4 closed; independent post-cutover production acceptance remains PARTIAL until dated closure receipt is supplied.
- Strict PIT HOLD; Phase 6.7B FROZEN; unverified model features OFF; new Live Fetch OFF; self-collected data APPROVED; paid data OPTIONAL/NON-BLOCKING. No new worker/scheduler or PostgreSQL upgrade authorized. Legacy schedules are not newly authorized by this release record.
- No deployment triggered or authorized by publication. No credentials, raw production logs or sensitive data in release assets.

Create a draft only against the full approved delivery SHA, not the moving master branch; verify absence of naming collision, then verify tag's peeled commit when it is actually created. A draft may not create a tag until publication. Publish only under separate approved release decision; do not label latest production as independently verified until evidence is reconciled.

## 3. Production Registry — initial inventory

As of 2026-12-12 (Asia/Taipei). This is an evidence-aware inventory, not a live monitor.

| System | Host / service | Release target | Intended / candidate SHA | Actual running SHA | Verification |
|---|---|---|---|---|---|
| FIE | Abacus-M2 / fie-http.service | REL-R4 | f49fed0ac9e99113fbb86dce927e47dac90fbe98 | UNKNOWN | OWNER CLOSED; independent acceptance PARTIAL |
| FIE | Abacus-M2 / legacy checkout (not a second running service) | legacy source | 5b48495c1f9ca73d65830079e573b52d1a84cf84 | Not established | checkout preserved; not verified as safe rollback |

Candidate checkout identity and legacy checkout identity were observed by the prior read-only Codex job; recovered by Claude. Candidate existence does not establish running code. Historical stop/preparation receipts dated Dec 10 are not post-cutover evidence. Current PID, service state, loaded code identity, health/auth checks, DB compatibility, zero migration, fresh recovery point, backup timer and Hermes T2 status are not independently confirmed in closure. Do not reopen engineering or dispatch further verification solely for this registry.

Evidence references:
- M2JOB-20261212-60d78866850f311847c7eb32565a413c: read-only, REQUIRED_TOOL_FAILED, final summary recovered from existing job output.
- M2JOB-20261212-3eae7555f2f3f65eeef7dc8c2be043d6: read-only, completed, PARTIAL; no dated post-cutover receipt found in scoped directories.
- Historical original/prep SHA256 catalogues 2/2 and 13/13 per recovered report; not a final cutover receipt.
- Missing: dated Owner post-cutover acceptance/closure report and evidence catalogue. Accept existing evidence from Muse/Dot; no new production probes are requested here.

## 4. Registry maintenance contract

Dot (or designated orchestrator) maintains this record through documentation PRs or a later approved deployment registry mechanism. This document does not create any scheduler or automatic polling. Each record contains:

- repository, integration branch, release ID/tag, full delivery commit and tree, artifact/dependency identity;
- environment, host, service, actual runtime commit/artifact identity and observed timestamp;
- deployment receipt ID, deployment time, actor/authorization, service invocation/PID where appropriate, sanitized acceptance verdict and evidence reference;
- previous deployment/rollback reference and compatibility status;
- state: proposed, staged, deployed-reported, verified-running, unknown, superseded or failed; independent verification status tracked separately.

Update the registry after each approved deployment or rollback; preserve prior records. A git HEAD in a mutable checkout or an application version string alone is not sufficient runtime identity. Use the actual service process, its start-time artifact identity and a dated acceptance receipt. If evidence is missing or stale, keep UNKNOWN/PARTIAL rather than infer. Never store credentials, connection secrets or raw sensitive logs. Use existing authorized read-only evidence only; operational changes require separate owner authorization. No changes to AEE Runtime Bridge, Muse Inbox or other systems under this document.

## 5. Release lifecycle

1. Merge reviewed change to master; observe required CI.
2. Fix approved delivery SHA and evidence; prepare Release notes and unique tag.
3. Publish approved Release (not a moving branch). Record scope and test limitations.
4. Obtain independent deployment authorization; stage, validate, cut over and accept according to existing production runbook.
5. Update Production Registry with actual runtime evidence and retain the previous baseline. Rollback is a separate authorized operation; confirm database compatibility.
6. Continue development on master without silently changing production.

Reference: [GitHub Releases](https://github.com/sscomp/finance-intelligence-engine/releases) · [Tags](https://github.com/sscomp/finance-intelligence-engine/tags) · [Production runbook](production-runbook.md).

This is a new documentation policy and initial registry only. No service, schema, data, scheduler, configuration or deployment changes.

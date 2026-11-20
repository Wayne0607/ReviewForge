# Finding-level delivery architecture

Status: authorized implementation, not quality or cost acceptance. 2026-11-16.

The opt-in [independent-work design and evaluation](review-delivery-independent-work.md) describes scheduling discovery alongside independent verification and checkpointing individual editorial decisions.

## Accepted product contract

- Each independently confirmed defect produces one separate comment beneath the PR. There is no aggregate findings comment. Retries/restarts reconcile the same finding's comment instead of posting duplicates.
- A finding survives independent attempted refutation before delivery. A different defect discovered during verification is a new finding, not acceptance of the original claim.
- The model chooses investigation, decomposition, evidence interpretation and semantic verdicts. The controller owns identities, immutable source provenance, persistence, transport and delivery.
- Core roles are a lead reviewer and an independent adversarial verifier; focused research assistants are delegated only for concrete questions. They have separate sessions. Shared notes are navigation, never original evidence.
- Coverage/progress and each finding's disposition/delivery are independent. A missing rule or unfinished region cannot erase an unrelated accepted finding. Zero findings is a legitimate outcome.

## Implementation boundary

Implement a single opt-in `review_delivery` mode in `reviewforge.review_delivery`. Preserve legacy and historical v4/v4.2 checkpoint semantics. Reuse byte-preserving pinned source tools and physical request metering, not the old decision/scope/integration state machines. No production-default change, live GitHub posting, paid model benchmark or full-PR evaluation is part of coding acceptance.

The lead sees its task, relevant work and retrieved materials; not a complete historical board plus repeated custom action schemas. Normal reads do not require a progress declaration. Full originals stay durable and are retrievable without rerunning the original operation.

## State and validity

Persist a run binding (repo, PR, comparison base, head, source environment, model/config identity); findings and their explicit semantic revisions; original sources/navigation; session reads; shared research; independent verdicts; durable delivery outbox and receipts. IDs and concurrency revisions are controller-assigned and hidden from ordinary model submissions.

Reading/searching/adding a note must not increment a finding revision. Record read holders separately from the explicit premises used by a verdict. A changed claim or relevant counterevidence reopens only the affected finding. Existing acceptances are not resampled on a normal restart. Preserve old versions and late-response fencing. Shared source storage does not imply the independent verifier received its originals: record successful model-request delivery by session before accepting cited evidence.

Verdicts are `accept`, `reject`, or `needs_evidence`, with a concrete missing fact, attempted sources and recovery condition for the last. The verifier owns attempted refutation and semantic judgment. The controller validates source identity, snapshot binding, hashes and actual delivery. It does not infer a defect from matching a rigid prose template. Acceptance and delivery intent commit atomically; formatting, coverage and unrelated drafts are not semantic vetoes.

## Delivery and recovery

Use a separate PR discussion comment for each accepted finding, with fixed-commit source links; an inline changed-line anchor is optional. The comment contains only the independently approved finding, including its concrete trigger/impact and relevant code locations. No later model may silently rewrite its semantics.

Bind delivery to repo/PR/head/finding identity, freeze a deterministic marker and body, reconcile remote receipts before ambiguous retries, and retain unknown outcomes. Check live PR head before writes. A network failure retries delivery, not investigation or a stored verdict. Changes to an already delivered finding update or explicitly supersede the same comment; do not publish stale revisions.

When an independently rechecked finding is rejected, update its original comment with an explicit withdrawal and retain the previous body. If rechecking ends with missing evidence, mark the same comment as awaiting evidence and show the concrete recovery condition. These corrections to an existing authenticated comment may proceed after the head changes or the PR closes; they cannot create a new comment. New or revised accepted findings still require the current open PR head. GitHub head reads and writes are not atomic; retain the receipt and check the head again after writes.

## Coding acceptance

Tests must exercise the actual new entry/runtime and pinned adapters with deterministic model substitutes and HTTP mocks. Cover: one accepted finding while another is blocked; two distinct findings yield two comments; same finding restart/retry yields one; no inline anchor; refutation and concrete missing policy; source reads/notes do not invalidate a verdict; independently delivered original evidence; source isolation and changed hashes/head; persisted sessions and late responses; ambiguous HTTP writes and reconcile-only recovery; delegated research returning to the original question; legacy dispatch unchanged.

Report offline mechanism results separately from real discovery/false-positive/token results. Retain all physical attempts and unknown usage. No artificial token/request/reading cap; relay latency is not a quality metric. Saved cases and small real samples precede any future full PR.

## Execution ownership

- State worker: `review_delivery/contracts.py`, `review_delivery/store.py`, store-focused tests. Publish a concise Python API early for the other workers.
- Agent worker: `review_delivery/agents.py`, `review_delivery/runtime.py`, `review_delivery/tools.py` as needed, corresponding runtime tests. Coordinate the store API with the state worker.
- Publication worker: `review_delivery/publication.py`, narrow additive GitHub-client methods, publication/HTTP tests. Coordinate outbox interfaces with state worker.
- Main agent: new package entry/product integration, config/dispatch, joint entry tests, this document and final verification. Do not modify the existing uncommitted `docs/v4.2-delivery-plan.md` or user artifacts.

## Operator contract

Select `pipeline_v4.mode: review_delivery` (or `REVIEWFORGE_PIPELINE=review_delivery`) to use this entry. Unlike the historical local-only v4.2 experiment, this explicit mode delivers accepted findings through GitHub discussion comments. It reuses the configured `v42_reviewer` and `v42_verifier` model routes and their relay idle timeout/retry policy. The new mode has no combination of historical v4.2 behavior flags.

State lives next to the service database under `review-delivery`, or in the explicitly selected `REVIEWFORGE_DELIVERY_STATE_DIR`. Reuse the same directory on recovery. Repo/PR/base/head, original snapshot identities, external captures, model configuration, publication actor and kernel digest are frozen. A changed binding is a reported partial result, not automatic checkpoint migration or resampling.

Ordinary tokens resolve the comment author's immutable account ID with `GET /user`. Installations that cannot do that may explicitly supply the trusted account ID as `github.bot_user_id` or `GITHUB_BOT_USER_ID`. Another user's copied comment marker is never a publication receipt.

Completed original-source responses become available to an agent for citation after a successful model request containing them, independently for each session. The shared store is not shared understanding. A small finding index preserves known identities; detailed claims, notes and retained sources are selected or queried. Progress snapshots remain durable and can be read back.

Startup failures write a current partial report. A normal retry preserves accepted verdicts and recovers existing outbox work. Existing reject/needs-evidence corrections for the known frozen run can be recovered before the open/current-head gate for new investigation. Two controllers cannot run the same frozen review concurrently.

### Reviewing an amendment to a finding

On a new `review_delivery` run, set `REVIEWFORGE_DELIVERY_VERDICT_TEXT=public-text-4` to enable amendment review. Each independent verification freezes the candidate text, the preceding draft and its disposition, the effective approved version, and the last published approval when available. The verifier receives the exact changes between distinct texts as sentence-sized prose edits and intact fenced code blocks. A new approval must cover every change with an explanation and citations to evidence received in that verifier's own session. This also applies when the previous draft was withheld before the first publication.

Replacing an approved text requires the verifier to identify the affected passage in the approved version and substantiate why the new wording corrects or materially qualifies it. A proposed rewrite can be declined while retaining the original approval. Retaining a sound public version leaves its comment in place. Invalidating that version requires evidence and the exact affected wording from the approved text, and issues a correction on the existing comment. A successful amendment uses the existing comment ID. The report exposes the current candidate's state and its effective approval separately. A withheld candidate can remain unresolved while an earlier comment stays valid.

For a v4 missing-evidence verdict, the ledger derives `attempted` from delivered sources in the independent session. It records the snapshot side and original ranges, literal check scopes and counts, and other receipt IDs. The model supplies the missing fact and recovery condition. Check artifacts retain their own completeness and gap counts. These records describe the evidence available to the verifier, while the verifier remains responsible for interpreting its meaning.

### Evidence gaps across revisions of a finding

Set `REVIEWFORGE_DELIVERY_VERDICT_TEXT=public-text-5` on a new `review_delivery` run to enable this rule. A persisted `needs_evidence` verdict identifies a fact that the independent verifier could not establish. Later verification of the same finding receives the originating verdict ID, missing fact, recovery condition and original candidate wording. An intervening request to revise the draft cannot settle that fact. The review also receives the complete current candidate in individually addressable text units.

Before accepting, the verifier accounts for each inherited premise. To establish a premise, it cites independently delivered original material, quotes the passage that supplies new evidence, and explains its applicability. To approve a draft that no longer relies on the premise, it identifies the affected wording in the originating draft and reviews every unit of the current text, including the title and unchanged statements. A conditional defect needs original code supporting the conditional consequence. This judgment applies to the exact approved text. A subsequent edit that restores dependence on the premise needs its own justification.

The ledger checks identities, independent delivery, exact quotations and completeness of the submitted reviews when it commits the verdict and publication intent. The independent verifier judges whether the passage actually establishes the fact and whether the candidate still asserts it anywhere. Saved positive and negative controls exercise those judgments separately.

### Checking the exact wording of a disputed comment

Set `REVIEWFORGE_DELIVERY_VERDICT_TEXT=public-text-6` on a new `review_delivery` run. When the primary verifier proposes that an amendment no longer depends on a previously missing premise, a separate editorial session reads the entire candidate and the cited originals. When a proposed amendment is withheld and the primary verifier wants to retain an earlier approval, the session checks the earlier text that readers would still see. It checks each assertion against the evidence and considers whether the same evidence could hold if that assertion were false.

The editorial session can substantiate the text, identify an exact passage with a counterexample and a supported narrower claim, or record a specific evidence gap. The ordinary finding workflow applies the result. An unsupported retained comment can be corrected at its existing comment ID. The ledger records the independent session, source deliveries and decision. A change in citation ordering alone does not entitle the same text and evidence to a new decision.

With `public-text-7`, a proposed approval that relies on removing an inherited premise starts two independent sessions. The first receives the candidate and disputed facts and selects the exact assertion most relevant to each dispute. It can identify verbatim preceding conditions that govern the assertion. The second receives the selected text, those conditions and the corresponding originals. Its support decision must cite exact excerpts. Following paragraphs and the first verifier's interpretation are excluded from this second input. Both selections and decisions are durable across restarts. When reviewing a request to retain an existing approval, this version uses the whole-comment check described above.

With `public-text-8`, the checker covers every body paragraph of a disputed amendment. A separate session checks the assertions, local qualifications and cited originals for each paragraph. Each checked unit and its disposition are recorded. The verifier can return a specific objection linked to the inherited gap even if a preceding paragraph also contains an error. An eligible candidate whose body passes also receives a title check.

With `public-text-9`, the primary verifier's proposed decision in a disputed amendment can receive an additional review before it becomes the durable verdict. This includes its reason, grounds for approval, change reviews, inherited premise reviews and treatment of an earlier approval as applicable. A separate session checks the proposed statements against the originals. If the proof overstates the evidence, the original verifier can correct the identified reasoning once. The candidate text and cited evidence stay frozen, and completed editorial decisions can be reused. The ledger preserves the original proposal, objections, correction and resulting decision. An exhausted review pauses with the finding and session identifiers. A lead with newly received evidence can use the existing finding challenge to resume.

With `public-text-10`, the proposed verdict defines each inference once, with its text and source IDs. The reason for the verdict, its triggers and limits, and the decisions about changes and inherited premises refer to those definitions. Each material passage in the public comment must have a supported basis. A separate session checks both the definition and how each part of the verdict uses it. A correction to a definition therefore reaches every reference. The verifier can also withdraw a proposed approval when an objection undermines its basis. A grounded objection can return the finding for revision even when the same reply endorses other points. Those endorsements grant no approval.

The verdict and its inferences are saved together. When rendering a comment or a recovery request, the consumer resolves its references against that verdict. A missing reference blocks publication. The controller can verify the identities and the exact text and evidence each reviewer received. A reviewer can still accept an incorrect inference about that evidence. The saved controls score that judgment separately from the persisted disposition and writes. [Implementation and control results](finding-delivery-shared-inference-2026-11-20.md)

With `public-text-11`, the first independent reviewer sees the exact body units alongside their proposed inference references. Before signing, this reviewer can identify a unit that needs an additional inference already in the proposal. The author confirms the specific additions, and the updated graph goes through independent review. A signed graph is immutable. Each paragraph reviewer sees the verdict's frozen original evidence and the distinction between inferences linked to the paragraph and other available inferences. A missing link discovered after signing can pause the verification. It cannot by itself establish that the public wording is false.

With `public-text-12`, approval after supplemental input identifies the inference and exact source excerpt that resolve the active evidence gap. The controller binds this use to the finding, its current revision, the prior verdict that opened recovery and the actual supplemental document. A supported inherited premise can supply the same inference and excerpt. The independent reviewer must sign its application to the active gap and cite the supplemental original. Ordinary approvals have no recovery step.

With `public-text-13`, the independent reviewer who signs the inference graph also identifies the exact conditions in the public comment that govern each assertion. The paragraph reviewer receives these conditions, including those stated earlier in the comment. To support a factual assertion, the reviewer records its decisive premises, quotes the linked original code or the public condition that supplies each premise, and explains how the consequence follows from the code. An objection to a conditional claim must explain how its counterexample satisfies the stated conditions. A finding whose claim is too broad can return to the lead for narrower wording under the same finding ID. The controller checks quotation, source identity and delivery. The model judges whether the quotation actually proves the claim.

With `public-text-14`, the paragraph reviewer can challenge a condition signed during inference review. A `revise` or `needs_evidence` decision can quote the exact signed condition and explain why the public wording asserts it as a fact or why it does not govern this assertion. The counterexample must still satisfy the other signed conditions. This path returns the disputed wording to the existing finding. A support decision cannot use a condition objection.

### Supplying material for a current finding

Use the run directory, finding ID and revision, and current verdict ID from the local report. For `needs_evidence`,
the verdict identifies the fact to establish. From `public-text-3` through `public-text-14`, the same command also accepts a current `revise`
verdict when the submitter names the disputed premise of the original public text in `--disputed-premise`.
Capture the versioned external document as UTF-8 and use the SHA-256 of its exact bytes.

```text
reviewforge supply-finding-evidence --state-dir STATE_DIR --run-id RUN_ID --finding-id FINDING_ID --finding-revision REVISION --gap-verdict-id VERDICT_ID --document DOCUMENT --source-url HTTPS_URL --source-revision SOURCE_VERSION --sha256 DIGEST
```

For `revise`, pass its verdict ID in `--gap-verdict-id` and append `--disputed-premise "PREMISE"`.

This local command records the captured bytes, declared source URL and version, and capture time. It queues one
new independent verifier for the original finding revision. Repeating the identical submission while that revision
is current returns its original IDs with `already_queued`, including after verification. The command uses the run lock
and accepts new material against the active verdict. A `revise` submission must contain bytes that no earlier verifier
of this revision received as original material. A different URL or version label alone does not reopen the finding.
For `public-text-3`, if the reviewer has updated the finding, the command exits 2 and reports `stale_finding_revision`
on stderr as JSON with the current `finding_id`, `finding_revision`, and `state`. The original binding, PR snapshots,
and historical verdict remain available for audit.

Resume the same review using the original configuration and state directory. Redeliver the original signed GitHub PR
event for a review reported as partial. A run left marked `running` by a process interruption follows the
service's existing stale-run retry window. The normal review entry applies its fixed base/head and actor checks before
starting the queued verifier and checks the frozen kernel digest. For a new `revise` submission, intake also checks the
digest before queuing work. Intake alone makes no model requests or GitHub writes.

The recovery verifier sees the persisted gap or prior revision request and the provenance of the new material. It must
independently read the captured original and judge its authority and applicability. For `revise`, it also rechecks the
prior counterexample and the complete frozen public text. Approval cites the new original as support for the premise
and preserves the exact reviewed wording. The URL and source version are operator-supplied provenance. The command
validates the local capture's bytes. The recovery verifier evaluates the publisher's authority. A verifier that still
sees a material gap can record a new `needs_evidence` verdict with its own recovery condition. Until new material is
supplied, the original `revise` disposition follows the ordinary amendment path.

Subsequent recovery sessions for that revision can read its earlier captures. The lead, unrelated sessions, and verifiers
of an amended finding revision do not inherit access. If the amended revision still needs the external document, its
verifier records a new disposition before the operator supplies the appropriate capture for that revision.

HTTP response loss, 408, 5xx and corrupt receipts remain uncertain and reconcile-only. Explicit rejected writes return to intended state; rate-limit and Retry-After delays survive restarts and finding revisions. This deliberately does not promise exactly-once effects across an unknowable remote write: unknown outcomes remain visible until reconciled.

## Session source residency and reading cycles (2026-11-17)

The [Go saved-case diagnostic](finding-delivery-validation-2026-11-17.md) disproved
the assumption that every agent reliably calls `retain_source` and `set_progress`
before an earlier native exchange is omitted. Memory maintenance is therefore a
controller responsibility rather than a prerequisite for investigation.

An original read by a session is automatically resident in that session until
`release_source`; a subsequent read restores it. Residency reconstructs from
durable tool receipts and explicit release/retain events, including after process
restart. It does not import another session's reads or automatically retain
navigation/notes. Preparing resident originals for a request does not prove the
model received them: citation eligibility still requires the successful model
response and its persisted source-delivery receipt. Finding revisions do not
change. Previously persisted pending request messages are replayed unchanged.

Each resident source's full bytes appear once in a projected request. A native
tool receipt whose original is already present keeps its source identity and
provenance and points to the working set instead of duplicating those bytes. The
full unmodified tool receipt remains in the durable session history. Explicit
release removes the source from future working sets; all originals remain
available for authenticated rereading.

Each session also sees a deduplicated navigation index of its prior read/query
operations, source handles and completeness/error receipts, without repeated raw
bodies. Query results remain navigation; this index never grants citation rights.
This keeps agents aware of completed investigation steps without requiring a
separate model-authored memory update.

Individual successful read actions are compared within an unchanged material basis: source
availability, this session's read identities, investigation focus, distinct visible
model observations, findings,
verdicts, research and distinct shared notes. A batch containing only previously
completed actions first adds a
visible correction naming the resident originals and inviting comparison, a new
investigation, or the model's own conclusion/concrete gap. Repetition after that
correction returns an explicit partial result without inventing a semantic
verdict. Recombining previously completed actions does not constitute progress.
Distinct reads are unlimited; this is not a token, request, or evidence
quota. An intervening non-reading exchange or a changed material basis starts a
fresh sequence. Test execution is not classified as a plain source-reading loop.

The warning/halt is persisted with its exchange. Restarting an unchanged halted
session does not silently resume spending. New available material or an updated
investigation focus can reopen it. Existing accepted findings, independent
verdicts and their outbox work survive a reading-cycle halt. Product kernel
digests fence changed implementations from old frozen runs; no historical
checkpoint or interrupted provider attempt is upgraded in place.

## Provider-native conversation continuity (2026-11-17)

Conversation protocol is a per-role, frozen part of the new kernel's model
binding. Generic providers retain the existing visible workspace projection.
OpenCode Go DeepSeek uses the existing OpenAI-compatible non-streaming adapter
that preserves the provider-returned `reasoning_content` field. The provider's
[thinking tool-call contract](https://api-docs.deepseek.com/guides/thinking_mode/)
requires that field to accompany prior assistant/tool exchanges. The historical
v4.2 SSE adapter intentionally strips it; that adapter and historical policies
are unchanged.

For these native sessions, actual model requests persist the ordered assistant
and tool exchanges from that session, including its own returned continuation
state. No other agent's native state is imported. This state is opaque protocol
data: it is not a shared note, original source, semantic verdict or published
comment. Only the independently delivered pinned originals can support citations.
Go requests use a truthful ReviewForge User-Agent and a stable provider session
derived from run plus persistent conversation identity. Other models/hosts do
not inherit DeepSeek's native-state policy.

Resident originals still appear once, referenced from their native tool receipts.
Explicitly released historical source bodies can become source handles only
after successful delivery. Newly requested results remain available in full even
when released in the same batch. Navigation remains navigation and its native
tool results remain in the conversation unless explicitly released; a compact
query index does not replace newly delivered results. Previously persisted
pending requests, including native continuation fields, are replayed unchanged.

Native continuation does not change model, temperature, thinking effort, output
capacity, source gates, semantic tools, retry accounting or publication rules.
It does not enable a provider's thinking mode or fabricate missing provider
state. A protocol change requires a new bound run, not an upgrade of an old
checkpoint. Default legacy mode and production settings remain unchanged.

Lead and research completion gaps must identify the missing fact, checked sources
and the specific authoritative input that allows recovery, including a request
for that input. Merely describing absence does not tell the recipient how to
resume. These remain free-text tool arguments, with no prose-template validator
or extra evidence-gathering step; independent `needs_evidence` verdicts retain
their existing explicit missing-fact/attempt/recovery fields.

## Original excerpts accompanying diff navigation (2026-11-17)

The native-session retest produced valid findings but exposed an evidence-delivery
assumption: a model reading the diff would separately ask for both source sides.
One defect replicate instead compared a head original against base diff navigation.
The frozen original-base acceptance criterion rejected it despite the correct
defect and local comment. No source gate or rubric was relaxed.

Only the new delivery kernel enriches `read_diff`: controller-compiled pinned
hunk ranges select actual `read_source` excerpts from each nonempty base/head
side. Overlapping ranges are merged; an original already resident in this same
session can cover a requested range. Original bytes, side, revision, hashes and
source IDs remain separate from the diff's navigation ID. Missing or structural
material remains a concrete gap, and cannot suppress the navigation result or
become original evidence. Empty hunk sides do not manufacture source lines.

The compound receipt is persisted intact. Workspace-only sessions project its
original bodies once in the working set. Native append sessions keep each body
in its first tool reply, with duplicate references pointing to that reply.
Another session receives no delivery credit or working-set entry from these
reads; only its own successful model request proves delivery. Reading never
changes a finding revision. The old pinned gateway and historical kernels retain
their existing semantics; changed source hashes require a fresh evaluation run.

## Chronological native conversation (`native-append-1`)

The first native projection rebuilt every request with a changing working-set
message before the entire assistant/tool history. The full-PR diagnostic proved
that its append/cache assumption was false: two consecutive requests shared
only their first two complete messages; 780,741 serialized characters had a
shared prefix of only 11,635 characters. The interrupted main review reported
7,057,565 input tokens with just 428,032 cached input tokens (about 6.1%).
This is separate from defect-discovery quality; it does not explain by itself
why the lead deferred its first candidate until late in the exploration.

For new native sessions, requests instead preserve every previously submitted
workspace update at its actual chronological position, then append the returned
provider state, tool results and changed navigation state. Original bodies stay
in their first native tool reply; an identical source ID later points to that
reply. The current working-set update contains added/released source handles
and changed focus/finding/note state, not another copy of bodies or the complete
query history already present in native exchanges. The controller persists both
the state snapshot used to calculate the delta and the exact update messages.

Without an explicit release, each subsequent actual request and provider wire
message array extends the preceding submitted array unchanged. Explicit release
can prune previously delivered historical bodies; newly read material remains
fully deliverable before it can be reduced to a released handle. Restart replays
an already prepared request exactly. Provider continuation remains session-local
and never becomes original evidence. Generic workspace-only sessions and old
frozen kernels retain their earlier policies. This requires a fresh source/run
binding; provider cache hits and quality improvements still need live validation.

## Closed scopes for absence premises (`closed-scope-2`)

The completed `f345926` replay disproved a second assumption: authentic original
citations and independent delivery do not establish sufficient coverage for a
negative claim. Its missing-translation finding was true on post-run complete
inspection, but the verifier relied on an incomplete search and partial catalog.
The previous boundary checked source identity, not declared negative premises.
The authorized repair keeps semantic judgment with the model and makes scope
completeness a controller-checkable obligation.

Every native verdict explicitly supplies `absence_claims` (an empty array when
no essential negative premise is used). Each premise identifies its fact,
structured scope `{side, glob}`, and cited original source IDs. A complete source
file, or contiguous originals covering all its lines, can support a bounded
file-level absence judgment. A partial excerpt, search result, shared note,
unavailable source or ordinary test log cannot. Proof references must also be
verdict citations and have reached this verifier's successful model request.
Validation and the normalized premise record commit with the verdict/outbox;
failure leaves the same finding/revision available for supplementary evidence.

The first live retest showed that a free-text scope still allowed an authentic
complete `app.py` to be described as repository-wide proof. Its mechanical
gates passed, but root semantic review stopped progression before any full PR.
The revised controller stores the complete path/body-hash manifest once per
snapshot, validates its digest against the frozen binding, and expands each
structured scope against it. Every selected file must have a complete original
byte reconstruction matching its bound hash, or belong to an independently
delivered, complete zero-match literal check covering that file. A full file
cannot close a multi-file scope. Failure identifies the actual missing paths.
Positive or incomplete check artifacts may accompany other evidence but do not
close any scope; unrelated positive evidence remains usable.

The delivery kernel's `check_text` checks an exact, case-sensitive literal in
every file matching an explicit glob at pinned head/base. It uses the complete
content-hashed snapshot, without search exclusions or result caps. Its immutable
test artifact records the snapshot digest, predicate, selected paths/body hashes,
all match positions and concrete gaps. Binary/unreadable files and an empty
selection cannot prove content absence. A complete zero-match artifact proves
only that literal is absent in those files; it is not proof of missing behavior,
an unknown external requirement, or the authority of the chosen scope. The
verifier must establish those semantic connections from relevant code/config.

Check artifacts have no repository file path and cannot manufacture a pinned
code link. An accepted finding must also cite original triggering code; a check
artifact alone is rejected before committing the verdict/outbox. Published
locations identify real repository files, while derived scope proofs remain
auditable with the verdict.

The controller does not parse prose to guess whether a model has omitted a
negative premise, nor certify arbitrary programs with literal search. Required
declaration and model instructions address that semantic responsibility; saved
adversarial real-model cases and manual premise review still test adherence.
This is a bounded evidence guarantee, not a formal verifier of all natural
language judgments. Unrelated incomplete navigation does not block positive
evidence or accepted findings. Notes/reads do not change finding versions,
supplementary evidence returns to the same finding, and already accepted old
verdicts are not silently reclassified. New source bindings are required; old
checkpoint and legacy semantics remain unchanged.

Acceptance first exercises late/sibling keys, true absence, unreadable scopes,
independent delivery, same-finding recovery, atomic persistence and restart.
Then fixed real-model small gates precede three preselected PR replays. Comments
remain local, physical failures/unknown usage remain in accounting, and no
main/production-default change is authorized by this validation.

# `conductor_queue.py` usage

Generated from argparse by `distribution/tool_usage.py`; do not edit by hand.
Rules for when and why to run it stay in the owning Skill listed in [SKILL.md](../../SKILL.md).

Every subcommand with options also accepts: `--project-root PROJECT_ROOT`, `--runtime-home RUNTIME_HOME`, `--project-id PROJECT_ID`.

## `responsibility`: Query required tasks, pending instructions and completion blockers
Required: `--request-id REQUEST_ID`

## `register-required`: Atomically register an authorized required-task manifest
Required: `--input-json INPUT_JSON`, `--request-id REQUEST_ID`

## `resume-required`: Reconcile durable required tasks without launching a provider

## `role-pools`: Query canonical area role counts and exact task verification bindings

## `performers`: Query each domain's one logical performer, employment, current task, sessions and resolver state

## `memory-search`: Search memory within a reader's ownership scope; results point to their sources
Required: `--reader-json READER_JSON`, `--query QUERY`

## `memory-reindex`: Rebuild the memory search index from the recorded entries

## `configure-role`: Capture an existing role model and permission setting for an area
Required: `--input-json INPUT_JSON`

## `processing-policy`: Set the processing policy inherited only by newly accepted requests
Required: `--input-json INPUT_JSON`

## `hire-role`: Hire or reuse an attributed role with captured settings; native session starts on assignment
Required: `--input-json INPUT_JSON`

## `enroll-worker`: Adopt an explicitly attributed idle Work session with matching settings
Required: `--input-json INPUT_JSON`

## `pool-config`: Configure captured domain employment limits and idle reuse
Required: `--input-json INPUT_JSON`

## `init`: Create a chat with its captured policy (idempotent; a different policy conflicts)
Required: `--chat-id CHAT_ID`
- `--policy-json POLICY_JSON`: Captured policy JSON; default is the fake development policy

## `ingest`: Accept one conversation/control/lifecycle/progress input
Required: `--chat-id CHAT_ID`, `--class {control,conversation,lifecycle,progress}`, `--input-json INPUT_JSON`

## `snapshot`: UI projection snapshot with its replay cursor
Required: `--chat-id CHAT_ID`

## `replay`: UI projection rows after a cursor; repeated state collapses to its latest version
Required: `--chat-id CHAT_ID`
- `--after AFTER`

## `metrics`: Measured accept/route/conductor/response/UI latencies and queue depths (ms)
- `--chat-id CHAT_ID`

## `quarantined`: Poison deliveries and inputs kept for operator recovery

## `requeue`: Make one quarantined delivery ready again after a fix
Required: `--subscription {conductor,executor,ui,memory}`, `--event-seq EVENT_SEQ`

## `recover`: Requeue abandoned turns and list uncertain attempts (no worker is started)

## `demo`: Run a development scenario with the fake conductor and workers; prints the result
- `--chat-id CHAT_ID`
- `--conductor-delay CONDUCTOR_DELAY`: Fake conductor model latency in seconds
- `--checkpoint-tokens CHECKPOINT_TOKENS`
- `--tokens-per-turn TOKENS_PER_TURN`
- `--burst BURST`: Progress events per worker step in the flood scenario

## `enqueue`: Accept one chat input for an agent (idempotent by its dispatchId); it waits until a run takes it
Required: `--agent AGENT`, `--input-json INPUT_JSON`

## `withdraw`: Withdraw an input still waiting for an agent, or dismiss one whose start failed
Required: `--agent AGENT`, `--item-id ITEM_ID`
- `--expected-revision EXPECTED_REVISION`: Refuse when the input changed since the screen showed it

## `promote`: Put an input still waiting for an agent ahead of its other waiting inputs; it leaves first with the next batch
Required: `--agent AGENT`, `--item-id ITEM_ID`

## `queue`: An agent's queue: listed inputs with canWithdraw, why they wait and the batch that leaves next
Required: `--agent AGENT`

## `take`: Freeze the batch that may leave now under one dispatch id for exec.py send --dispatch-id
Required: `--agent AGENT`
- `--answer`: Send the waiting inputs as the answer to the open decision

## `enqueue-take`: Accept chat inputs for an agent in order (as enqueue), then take the batch that may leave now (as take)
Required: `--agent AGENT`
- `--answer`: Send the waiting inputs as the answer to the open decision
- `--input-json INPUT_JSON`: One input as for enqueue; repeat for several, recorded in order before the take

## `start-failed`: Record that a batch's send failed before any run took it
Required: `--agent AGENT`, `--dispatch-id DISPATCH_ID`, `--code CODE`
- `--message MESSAGE`: The refusal's message

## `requests`: Every input whose request has not ended: stage, next actor, reason and stall

## `route`: Decide which owner of a conductor chat takes a message, log the decision and with --enqueue queue it
Required: `--agent AGENT`, `--input-json INPUT_JSON`
- `--chat-id CHAT_ID`: The chat the routing log names (default: the first session)
- `--state-json STATE_JSON`: State the caller holds: {"owners"?: [{"agentId", "busy"?, "messages"?, ...}], "canAdd"?: bool, "recent"?: [], "outputs"?: []}
- `--router-answer-json ROUTER_ANSWER_JSON`: A router answer the caller already has (replay); no provider runs
- `--router-timeout ROUTER_TIMEOUT`: Seconds before a router turn counts as stalled (default: none)
- `--enqueue`: Queue the message in the ledger for the chosen owner

## `reroute`: Move a conductor chat's queued inputs whose owner is now hidden, closed or busy to a free owner
Required: `--agent AGENT`
- `--chat-id CHAT_ID`: The chat the routing log names (default: the first session)
- `--state-json STATE_JSON`: State the caller holds: {"owners"?: [{"agentId", "busy"?, "messages"?, ...}], "canAdd"?: bool, "recent"?: [], "outputs"?: []}

## `target`: A conductor chat's held target: read it, or hold #N (owner AN) or #0 (automatic) from a message or a number
Required: `--agent AGENT`
One of: `--text` | `--number`
- `--chat-id CHAT_ID`: The chat the routing log names (default: the first session)
- `--text TEXT`: A message; one starting with #N holds that target and returns the rest as body
- `--number NUMBER`: Hold #NUMBER directly (0: automatic assignment)
- `--message-id MESSAGE_ID`: The message the target came with, for the routing log

## `owner-detach`: Make an owner of a conductor chat a single: it leaves the chat's owners and owners' room, keeps its session
Required: `--agent AGENT`, `--session SESSION`, `--actor {human}`

## `owner-join`: Make a single an owner of a conductor chat with the next number; it keeps its session and records
Required: `--agent AGENT`, `--session SESSION`, `--actor {human}`

## `designation`: The project's one conductor chat: on or off, its chat and first session, demoted chats

## `conductor-on`: Turn the conductor on: reopen the recorded conductor chat, or designate this chat when none is
Required: `--chat-id CHAT_ID`
- `--agent AGENT`: That chat's first session, once it exists
- `--flows-file FLOWS_FILE`: JSON list of the extension's flow records (agentFactory.controlCenter.messageFlows)
- `--deleted-chat DELETED_CHAT`: A chat the Human deleted from the chat list (repeatable); it is never kept or chosen

## `conductor-off`: Turn the conductor off; the designation stays, so ON reopens the same chat

## `conductor-recover`: Keep one conductor among the flow records' conductor chats and demote the others
Required: `--flows-file FLOWS_FILE`
- `--deleted-chat DELETED_CHAT`: A chat the Human deleted from the chat list (repeatable); it is never kept or chosen

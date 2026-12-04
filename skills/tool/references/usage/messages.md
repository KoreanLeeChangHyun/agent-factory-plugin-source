# `messages.py` usage

Generated from argparse by `distribution/tool_usage.py`; do not edit by hand.
Rules for when and why to run it stay in the owning Skill listed in [SKILL.md](../../SKILL.md).

Every subcommand with options also accepts: `--project-root PROJECT_ROOT`, `--runtime-home RUNTIME_HOME`, `--project-id PROJECT_ID`.

## `peers`: List your room's members with status; a conductor also sees the other conductors
- `--agent AGENT`: Whose team to list; defaults to the calling agent run

## `send`: Send a message to another agent of this project
Required: `--to TO`
One of: `--message` | `--message-file`
- `--message MESSAGE`: Message text
- `--message-file MESSAGE_FILE`: UTF-8 file holding the message text
- `--reply-to REPLY_TO`: Message id this answers
- `--actor {human}`: Required outside an agent run; an agent run never sends as the Human

## `post`: Post to your room (or a conductor to the project room or its chat's owners' room): every member receives it, and members named with @agent-id receive the full text
One of: `--message` | `--message-file`
- `--message MESSAGE`: Post text
- `--message-file MESSAGE_FILE`: UTF-8 file holding the post text
- `--room ROOM`: project for the project room or owners for your conductor chat's owners' room (conductors); otherwise a run posts to its own room
- `--actor {human}`: Required outside an agent run

## `reserve`: Owner: reserve one later start of yourself, to check back on work the user already gave you (one-time; at most 3 pending, 1 minute to 24 hours ahead)
Required: `--note NOTE`
One of: `--in` | `--at`
- `--in MINUTES`: Minutes from now
- `--at AT`: ISO 8601 time, such as 2026-11-11T15:30:00+09:00
- `--importance {high,normal,low}`: How closely the chat watches the time: high every 5 seconds, normal every 10, low every 30

## `reservations`: List pending reservations of your conductor chat's owners
- `--room ROOM`: Outside an agent run: the chat's owners' room
- `--all`: Also fired, skipped and cancelled ones

## `unreserve`: Cancel a pending reservation: an owner its own, the Human any
Required: `--id ID`
- `--room ROOM`: Outside an agent run: the chat's owners' room
- `--actor {human}`: Required outside an agent run

## `reservation-done`: The chat only: record a reservation it started or let go
Required: `--room ROOM`, `--id ID`, `--status {fired,skipped}`
- `--actor {human}`: Required: only the Human's chat records this

## `numbers`: Human only: record the owner numbers a conductor chat shows (A01, A02 …) so its owners can call each other by them
Required: `--room ROOM`
- `--set A01=AGENT_ID`: Every owner's number, replacing earlier ones
- `--actor {human}`: Required: only the Human's chat records numbers

## `owners`: Show the owner set: per conductor chat its owners' numbers, labels, closed and hidden owners, the project's display limit and the allowed actions

## `owner-add`: Human only: number a new owner session of a chat (<primary>-c<N>) before its first message
Required: `--room ROOM`, `--agent AGENT`
- `--actor {human}`: Required: only the Human's chat changes the owner set

## `owner-close`: Human only: close a numbered owner session; the chat's primary session stays open
Required: `--room ROOM`, `--agent AGENT`
- `--actor {human}`: Required: only the Human's chat changes the owner set

## `owner-open`: Human only: reopen a closed owner session
Required: `--room ROOM`, `--agent AGENT`
- `--actor {human}`: Required: only the Human's chat changes the owner set

## `owner-label`: Human only: name the area an owner session is responsible for; an empty label removes it
Required: `--room ROOM`, `--agent AGENT`, `--label LABEL`
- `--actor {human}`: Required: only the Human's chat changes the owner set

## `owner-limit`: Human only: the project's owner display limit; open owners past it are hidden and receive no room copies
Required: `--count COUNT`
- `--actor {human}`: Required: only the Human's chat changes the owner set

## `rooms`: Human only: list the project's rooms with entry counts

## `room`: Read a room: posts, claims, change notices and the direct messages kept there
- `--room ROOM`: project for the project room or owners for your conductor chat's owners' room (conductors); otherwise a run reads its own room
- `--limit LIMIT`: Newest entries to show; 0 shows all

## `dms`: List the one-to-one conversations of a Main session with Main sessions of other chats (singles), the newest first
- `--agent AGENT`: Outside an agent run: whose conversations; a run lists its own

## `dm`: Read the one-to-one conversation with a Main session of another chat; write to it with send --to
Required: `--with AGENT_ID`
- `--agent AGENT`: Outside an agent run: whose side of the conversation; a run reads its own
- `--limit LIMIT`: Newest entries to show; 0 shows all

## `claim`: Conductor: claim files or directories your performers are about to change; an overlap with another conductor's claim is reported to both at once
Required: `--paths PATHS`, `--intent INTENT`

## `release`: Conductor: release your claims when that work is done
One of: `--claim` | `--all`
- `--claim CLAIM`: Claim id to release (repeat for several)
- `--all`: Release every claim you hold
- `--actor {human}`: Required outside an agent run

## `change`: Conductor: announce a finished change other conductors may depend on (an interface, message format or shared file)
Required: `--paths PATHS`
One of: `--message` | `--message-file`
- `--message MESSAGE`: What changed and what others must adapt
- `--message-file MESSAGE_FILE`: UTF-8 file holding the notice

## `status`: Conductor: the project status board, per working conductor its working performers and claims

## `inbox`: Read messages addressed to the calling agent; shown messages count as delivered
- `--agent AGENT`: Outside an agent run: whose inbox to view (read-only)
- `--all`: Include messages already delivered
- `--peek`: Show without marking them delivered

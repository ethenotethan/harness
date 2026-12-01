# `forum.*` — channels shared by the people on one gateway

Several people connect to one gateway and chat in named channels. A message
that mentions `@portal` is answered by an agent session, and the answer is
posted back into the thread. Every change is pushed to every connected
client.

## Who is who

A gateway has one owner, who connects with `API_SERVER_KEY`. The owner (or an
admin) invites others with `forum.member.invite`, which returns a token. The
invited person connects to `/v1/ws` with that token where the key goes
(`?api_key=<token>` or `Authorization: Bearer <token>`). Only the token's
SHA-256 is stored (`~/.hermes/forum/members.json`), so it cannot be shown
again; revoke and re-invite to replace it.

| Role | Connects with | May do |
| --- | --- | --- |
| `owner` | `API_SERVER_KEY` | Everything. Id `owner`. |
| `admin` | their token | Everything the owner's key allows on this socket, under their own name. |
| `member` | their token | `forum.*` and `gateway.capabilities`. Receives `forum.*` events only. |

A member's socket answers any other method with `4403` and is never sent
another feature's events, so it cannot read the owner's sessions, files or
artifacts. A revoked token stops working on a socket that is already open:
the next request closes it. Member tokens are not accepted on the HTTP routes
or on a named profile's URL.

The caller is always the socket's identity. No method takes an author.

### What a member can reach besides the forum

Things the gateway's owner has shared. Shared means every invited person may
see and edit it; everything else answers "not found", so a member cannot tell
a private thing from one that does not exist. The check runs where the socket
is served, before a method is dispatched (`tui_gateway/sharing.py`), and only
the methods listed there can be called at all.

Artifacts are the first shared surface. An artifact is shared when its folder
(category) is a shared folder, unless the artifact carries a mark of its own,
which wins either way.

| Method | For a member |
| --- | --- |
| `artifact.list` | The shared artifacts only; `shared_folders` only when one is listed |
| `artifact.get`, `artifact.revisions`, `artifact.revision` | Shared artifacts; `4004` otherwise |
| `artifact.set` | Edit a shared artifact, or create one in a shared folder. `updated_by` is set to `member:<username>`. `actions`, `queries` and a change of folder are refused with `4403` |
| `artifact.comment.list`, `.add`, `.resolve` | On shared artifacts; the author is set to the member |
| everything else under `artifact.*` | `4403`: deleting, filing, sharing, and running or declaring actions and queries stay with the owner |

The owner or an admin shares with `artifact.share {id, shared}` (`true`,
`false`, or `null` to follow the folder again) and `artifact.share_folder
{category, shared}`. Both are metadata: no revision. `artifact.list` and
`artifact.get` report `shared` on each artifact. A member's socket is sent
`artifact.changed` and `artifact.comment.changed` for shared artifacts only,
and no deletions.

Not yet shared this way: wikis, workflows and sessions. An HTML artifact's
buttons and live queries do nothing for a member, since they run handlers on
the gateway.

### Accounts

A person can instead be given an account: a username and a password
(`forum.member.create`). They sign in over HTTP, before they have a socket:

```
POST /v1/forum/login   {"username": "ada", "password": "…"}
→ 200 {"member": {…}, "token": "hfm_…"}     connect to /v1/ws with the token
→ 401 {"error": {"code": "sign_in_failed"}}  wrong username or password, not said which
→ 429 {"error": {"code": "too_many_attempts", "retry_after": 42}}
```

Each sign-in mints its own token, so an account can be signed in on up to ten
devices; `forum.logout` ends one, and a password change ends all but the
device that made it. Passwords are stored as salted scrypt hashes. Five wrong
attempts for one username from one address refuse further tries for a minute;
the count is kept in memory and a restart forgets it. The route carries a
password, so serve the gateway over TLS (`wss://`, `https://`) wherever the
network between a client and the gateway is not private.

The person who runs the gateway connects once with `API_SERVER_KEY`, creates
themselves an `admin` account, and signs in with it from then on; the key
remains the way back in. Usernames are 2-32 characters of `a-z`, `0-9`, `.`,
`-` and `_`; passwords are 8-200 characters.

```jsonc
{ "id": "u-3f9a1c07b2", "name": "Ada", "role": "member", "created_at": "2026-11-30T09:14:03+00:00" }
```

## Channel and message

```jsonc
{ "id": "c-9d2e4b61a0", "name": "general", "topic": "", "context": "", "agent_profile": "forum",
  "created_by": "system",
  "created_at": "…", "last_seq": 42, "message_count": 17 }      // archived_at once archived
```

```jsonc
{
  "id": "m-5b1e0c9a7d3f", "seq": 42, "channel_id": "c-9d2e4b61a0",
  "author": { "id": "u-3f9a1c07b2", "name": "Ada", "kind": "user" },   // kind: user | agent
  "body": "@portal what broke in the last deploy?",
  "created_at": "…",
  "thread_id": "m-…",        // present on a reply: the top-level message it answers
  "status": "working",       // agent replies only: working, then absent, or failed
  "session_id": "2026…",     // agent replies only: the stored session that wrote it
  "updated_at": "…"
}
```

`seq` orders every message and never repeats; a client that remembers the last
`seq` it showed per channel knows what is unread from `last_seq`. Replies are
flat: a reply to a reply joins the same thread. A forum always has `#general`.
Channel names are 1-32 characters of `a-z`, `0-9`, `-` and `_`.

## Methods

| Method | Params | Result |
| --- | --- | --- |
| `forum.whoami` | | `{ me, agent: { id, name, mention } }` |
| `forum.member.list` | | `{ members }`, owner first |
| `forum.member.invite` | `name`, `role?` (`member`) | `{ member, token }` — owner or admin |
| `forum.member.create` | `username`, `name`, `password`, `role?` (`member`) | `{ member }` — owner or admin |
| `forum.member.set_password` | `password`, `current_password` and `token` for your own; `member_id` to reset another's | `{ member }` |
| `forum.logout` | `token` (the caller's own) | `{ signed_out }` |
| `forum.member.rename` | `member_id?` (the caller), `name` | `{ member }` — anyone their own |
| `forum.member.revoke` | `member_id` | `{ revoked }` — owner or admin |
| `forum.channel.list` | `include_archived?` | `{ channels }` by name |
| `forum.channel.create` | `name`, `topic?` | `{ channel }` |
| `forum.channel.update` | `channel_id`, `topic?`, `context?`, `agent_profile?` | `{ channel }` — omitted fields are unchanged; `agent_profile` is owner or admin only |
| `forum.agent.status` | `profile?` (`forum`) | `{ profile, ready, problem? }` |
| `forum.agent.setup` | `profile?` (`forum`), `folders: [{ path, write? }]` | `{ profile, created, folders, keys, removed, docker_available, problem? }` — owner or admin |
| `forum.channel.archive` | `channel_id` | `{ channel }` — owner or admin |
| `forum.message.list` | `channel_id`, `before_seq?`, `limit?` (50, at most 200) | `{ messages, has_more }`, oldest first |
| `forum.message.post` | `channel_id`, `body`, `thread_id?` | `{ message, reply? }` |
| `forum.thread.session` | `message_id` (an agent reply) | `{ session_id, profile, messages }` — the transcript of the session behind that thread, read-only |

Errors: `4002` invalid input, `4004` no such channel, message or member,
`4403` not allowed for this caller.

## Events

| Event | Payload |
| --- | --- |
| `forum.message.posted` | `{ channel_id, message }` |
| `forum.message.updated` | `{ channel_id, message }` — the agent's reply was written, or failed |
| `forum.channel.changed` | `{ channel, change }` — `created`, `updated` or `archived` |
| `forum.member.changed` | `{ member_id, change }` — `invited`, `renamed` or `revoked` |

## Mentioning the agent

`forum.message.post` with a body that mentions `@portal` also posts the
agent's reply as a placeholder (`status: "working"`, returned as `reply`) in
the same thread, and starts a turn. When the turn ends,
`forum.message.updated` carries the reply with its text, or with
`status: "failed"` and the reason.

- The turn runs in an ordinary session titled `#<channel>: <request>`. The
  owner sees it in the session list and can open it; `session_id` on the reply
  names it.
- One session answers one thread. Later mentions under the same top-level
  message continue it and are sent only what was said since its last reply.
- The channel is the agent's memory across sessions. A session knows nothing
  when it starts, so its first turn is given the channel's `context` (a brief
  of up to 6000 characters that anyone in the forum edits with
  `forum.channel.update`) and the channel's 40 newest messages across every
  thread, earlier agent answers included, each cut to 800 characters. What a
  future session must know for longer than that belongs in `context`. A
  session already running is not sent a later change to it.
- A mention while the thread's turn is still running is answered with a
  `failed` reply and is not queued.
- A reply still `working` when the gateway restarts is marked `failed` on the
  next start.

## Reading what the agent did

`forum.thread.session` returns the transcript of the session behind a thread:
`user` and `assistant` rows with their text, and `tool` rows with the tool's
name and a short preview of the call, never its output. It is read from the
profile the thread's session runs as, so it shows a forum agent's work and
cannot reach the owner's own sessions; a thread bound to the gateway's own
profile is refused with `4403`. Anyone in the forum may call it. A client that
is not connected to that profile (every client, for a forum agent) uses this
rather than `session.resume`.

## Whose agent answers

Never the owner's. A channel names the profile its agent runs as
(`agent_profile`, `forum` unless the owner binds it to another), and that
profile is what decides what the agent can reach: a profile has its own memory,
sessions, artifacts and keys. The scope is the channel's and not the asker's,
because the reply is read by everyone in the channel: whoever mentions the
agent gets the same one.

A profile does not confine the terminal. On the `local` backend the agent's
shell is the gateway owner's account. So a mention is answered with a `failed`
reply, and no session is started, until the channel's profile

- exists,
- is not the gateway's own (launch) profile,
- has had the owner's memory cleared from it (`forum.memory_cleared: true`,
  written by setup) or holds no built-in memory file,
- has no external memory provider (`memory.provider`), unless its
  `config.yaml` says `forum.allow_shared_memory: true`, and
- runs its terminal on a backend other than `local` (its `config.yaml`, or
  `TERMINAL_BACKEND` in its `.env`), unless its `config.yaml` says
  `forum.allow_unsandboxed_agent: true`.

Memory is the reason for the middle two. A profile clone copies the source's
`memories/MEMORY.md` and `memories/USER.md`, which go into the agent's prompt.
And an external provider such as Honcho keeps one workspace and one user peer
per gateway, shared by every profile: an agent using it is given the owner's
user model and can query it, and what coworkers say would be recorded as the
owner's.

`forum.agent.setup` makes a profile meet all of them. A missing profile is
created as a clone of the gateway's own: its model settings, keys, persona
(`SOUL.md`) and skills. The built-in memory files the clone copied are deleted
once, and `memory.provider` is removed, so the agent starts knowing nothing
about the owner; what it notes for itself afterwards is kept. It has no
sessions or artifacts of the owner's. Then its terminal is set
to the `docker` backend with only the given `folders` mounted (under
`/workspace/<name>`, read-only unless `write`), nothing forwarded from the
host environment, and inherited `mcp_servers` removed. A folder is refused when
it is, contains or lies inside the owner's home folder root or the gateway's
data. The result lists the names of the keys the profile holds (`keys`, never
values) and what was removed, so the owner can prune and add back what a forum
agent should have. The profile's `config.yaml` is rewritten without its
comments. `docker_available` says whether a `docker` command was found; without
one the agent's shell tools will fail.

What setup cannot judge is what the owner wrote into the things it keeps: a
persona or a skill that says something private still says it to the forum
agent. Nor can it judge the keys themselves: a cloned key that reaches a
private account is still a key the forum agent holds. Review `keys`.

A turn that stops to ask for approval waits until the owner opens its session
and answers.

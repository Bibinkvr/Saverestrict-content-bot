# Architecture

## Core Goal

Reliably forward messages at minimal cost under unstable accessibility (private sources, restricted forwarding, banned channels) with resumable progress.

## Dual-Client Responsibilities

- `Bot Client`: Command entry point, task feedback, target delivery
- `UserBot Client`: Restricted-source reading, media downloading, discussion group access

Design principle: **UserBot reads, Bot writes**. UserBot participates in write operations only when required by a fallback strategy, minimizing account risk.

## Module Boundaries

- `bot/handlers.py`
  - Command registration
  - Permission checks
  - Private-chat link resolution entry point
- `bot/link_parser.py`
  - Parse public/private links, forum topics, and comment parameters
- `core/message_logic.py`
  - Message classification (`text`/`media`/`album`/`empty`, plus media type & caption resolution)
  - Album candidate detection and forwarding unit grouping
- `core/forwarder.py`
  - Strategy fallback execution for single messages and albums
- `core/syncer.py`
  - Historical message fetching, resume support, and task progress/ETA
- `core/monitor.py`
  - Real-time event listening and album buffering
- `core/rate_limiter.py`
  - Global rate limiting and `FloodWait` backoff
- `db/models.py`
  - Task and message-mapping persistence

## Unified Message Classification

`private link`, `/sync`, and `/monitor` share the rules in `core/message_logic.py` to prevent logic drift:

- Whether a message can be sent as file media
- Whether it is treated as part of an album
- How historical messages are grouped into forwarding units

## Strategy Chain

Both `forward_message` and `forward_album` follow:

1. Bot direct
2. UserBot read + Bot write (with UserBot server-side copy fallback for private unrestricted sources)
3. UserBot download + Bot upload
4. Failure marker (`#fail2forward`)

## Data Model

- `tasks`: task definition, status, checkpoint
- `message_map`: source-to-target message ID mapping

`sync` relies on `last_synced_msg_id` to support resuming after pauses or restarts.

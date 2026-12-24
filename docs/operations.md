# Operations Guide

## 1. Common Workflows

### Private-Chat Link Resolution

1. User sends a `t.me/...` link in private chat
2. Link is parsed to extract source chat/msg
3. If it is a comment link, resolve the linked discussion group first
4. Forward to private chat using the unified strategy chain

### /sync

1. Parse source link (and optional target)
2. Resume fetching history from `last_synced_msg_id`
3. Build single/album units and forward
4. Persist `message_map` and progress continuously

### /monitor

1. Parse source link and register event handler
2. Process new messages as they arrive
3. Buffer items sharing a `grouped_id` briefly and send as a single album

## 2. Reading Logs

- `Strategy 1 (Bot direct) succeeded`
  - `forward` mode typically uses `forward_messages`
  - `copy` mode typically uses `send_message` / `send_file` or `drop_author` forward
- `Strategy 1 album: Bot unable to fetch messages`
  - Bot has no visibility into the source (common for private discussion groups)
- `Strategy 2 album: ... media object is invalid`
  - Media handle cannot be reused across accounts; falls back to UserBot server-side copy or Strategy 3
- `Strategy 3 (Download + Upload) succeeded`
  - Read succeeded via UserBot and delivered by downloading and re-uploading

## 3. FAQ

### Why do a channel post and its comments use different strategies?

The post may be in a public channel where the Bot can read directly, while comments live in a linked discussion group that may be private to the Bot.

### Why do FloodWait errors happen?

`copy` mode sends new messages/media requests rather than zero-cost native forwards. High-volume media transfers can trigger Telegram rate limits.

Recommendations:

- Increase `forward_interval`
- Adjust `batch_pause_every`
- Increase `batch_pause_time`

## 4. Security Recommendations

- Keep UserBot primarily read-only
- Avoid joining/leaving large numbers of groups rapidly with UserBot
- Persist `sessions/` with restricted file permissions
- Use least-privilege accounts in production

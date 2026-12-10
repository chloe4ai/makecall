# makecall

A small self-hosted service that makes phone calls for you. Give it a number and a task in plain language. An AI voice places the call, handles the conversation (phone menus, hold, being talked over), hangs up when it's done, and leaves a short report: what happened, the facts it learned, and what you still need to do.

It speaks English and Mandarin, and it can switch mid-call. You can drive it from a REST API, a CLI, or as an MCP server, so Claude or another agent can make calls for you.

中文简介见[文末](#中文简介)。

> **Status: v0.1, early.** The test suite covers the relay protocol, the agent loop and the API with a fake model and fake Twilio, and the Claude request shape was checked against the real SDK. It has not yet completed a live call end to end. Expect to tune the voice and timing on your first few calls.

```text
you / Claude ──REST or MCP──▶ makecall ──REST──▶ Twilio ──PSTN──▶ ☎ the other side
                                 ▲                  │
                                 └──── websocket ───┘  ConversationRelay: Twilio does
                                     text ⇄ speech      speech-to-text and text-to-speech,
                                                        makecall sends text to Claude and back
```

## What a call looks like (illustrative)

```bash
makecall call +14155550100 "Ask if they have a table for 4 this Friday at 7pm. If yes, book it under Chloe." \
  --context "Name: Chloe Tan. Callback number: +1 415 555 0199. 6:30-8pm also fine." \
  --on-behalf-of Chloe
```

```text
call_3f1c…  dialing +14155550100 ...
  status: ringing
  status: in-progress
  status: completed

result: completed

Booked a table for 4 on Friday at 7:15pm under Chloe; 7pm was full. They hold tables 15 minutes.
  - Reservation: Friday, 7:15pm, party of 4, under "Chloe"
  - Confirmation number: 4471
```

## What it will and will not do

**Will**
- Say in its first sentence that it is an AI assistant calling on your behalf and that the call is transcribed.
- Share only what you put in `context`, and only as much as the task needs.
- Press keys through phone menus, stay quiet on hold, leave a short voicemail when that makes sense.
- Stop talking when it's interrupted, and know which part of its sentence the other side actually heard.
- Hang up when the task is done or clearly can't be done, then write a report.

**Will not**
- Make up details it wasn't given (account numbers, dates of birth, card numbers). It says you'll follow up.
- Agree to payments, purchases, cancellations, or anything else beyond what the task explicitly allows.
- Dial outside the allowed country prefixes (default `+1` only), premium-rate area codes (900, 976), or N11 service codes.
- Record audio. Twilio recording is off; only the text transcript is kept.
- Run more than `MAKECALL_DAILY_CALL_LIMIT` calls per key per day, or longer than `MAKECALL_MAX_CALL_MINUTES`.

## Responsible use

This is for calling businesses and offices on your own behalf: restaurants, clinics, customer service lines, a store to check stock. It is not for telemarketing or calling people who haven't agreed to hear from you. In the US, the FCC treats AI-generated voices as "artificial" under the TCPA, so autodialed AI calls to consumers' phones generally need their prior express consent. Several states, California among them, require everyone on a call to consent to recording; the assistant's opening disclosure is there for that reason. Check the rules where you and the people you call are.

## Setup

You need a Twilio account with a voice-capable number, and an Anthropic API key.

1. **Twilio.** Buy a number with Voice. In the Console, open Voice settings and accept the AI/ML features addendum that ConversationRelay requires. Trial accounts can only call numbers you have verified.
2. **Deploy somewhere public.** Twilio has to reach the server over HTTPS and WSS. With Fly.io:

   ```bash
   # edit the app name in fly.toml first
   fly launch --no-deploy
   fly volumes create makecall_data --size 1
   fly secrets set MAKECALL_PUBLIC_URL=https://<app>.fly.dev \
     TWILIO_ACCOUNT_SID=AC... TWILIO_AUTH_TOKEN=... TWILIO_FROM_NUMBER=+1... \
     ANTHROPIC_API_KEY=sk-ant-...
   fly deploy
   ```

   Any host that runs the Dockerfile works. For local testing, `makecall serve` behind a tunnel (cloudflared, ngrok) is enough; set `MAKECALL_PUBLIC_URL` to the tunnel's https URL. Run **one** instance: live calls are held in the process and the database is a SQLite file.
3. **Make an API key** on the server: `fly ssh console -C "makecall keys create me"`, or `makecall keys create me` locally. The key is shown once.

All settings are environment variables; see [.env.example](.env.example).

### Rehearse before you dial

```bash
uv sync
ant auth login   # or set ANTHROPIC_API_KEY
uv run makecall simulate --task "Ask whether the clinic has a cancellation slot this week" \
  --context "Patient: Chloe Tan, DOB not to be shared" --language en-US
```

You play the person who picked up. Type what they say; an empty line is silence; `/press 1` simulates a keypress. The agent is the same code that runs on a real call, with no phone involved.

## Using it

### REST

```bash
curl -X POST https://<app>.fly.dev/v1/calls \
  -H "Authorization: Bearer $MAKECALL_API_KEY" -H "Content-Type: application/json" \
  -d '{"to": "+14155550100", "task": "Ask what time they close on Sunday.", "language": "en-US"}'

# block up to 120s for the result
curl "https://<app>.fly.dev/v1/calls/call_3f1c...?wait=120" -H "Authorization: Bearer $MAKECALL_API_KEY"
```

| Endpoint | |
|---|---|
| `POST /v1/calls` | Place a call. Body: `to`, `task`, optional `context`, `language` (`en-US` / `zh-CN`), `on_behalf_of`, `max_minutes`, `callback_url` (https; gets the finished record by POST) |
| `GET /v1/calls/{id}` | Status, transcript, and `outcome` once `done` is true. `?wait=N` blocks up to N seconds |
| `GET /v1/calls` | Recent calls for this key |
| `POST /v1/calls/{id}/hangup` | End a call in progress |

Interactive docs are at `/docs`. Keys go in `Authorization: Bearer …` or `X-API-Key`.

### MCP

The server speaks MCP over streamable HTTP at `/mcp`, with the same key as a bearer token.

```bash
claude mcp add --transport http makecall https://<app>.fly.dev/mcp \
  --header "Authorization: Bearer $MAKECALL_API_KEY"
```

| Tool | |
|---|---|
| `place_call` | Dial and start the conversation |
| `wait_for_call` | Block until the report is written (up to 10 min) |
| `get_call` | Current state and transcript |
| `list_calls` | Recent calls |
| `hang_up` | End a call in progress |

The server's MCP instructions tell the client to confirm the number and what will be said with you before placing a call.

### CLI

`makecall call <number> "<task>"` places a call through a running server (`MAKECALL_URL`, `MAKECALL_API_KEY`) and prints the report when it's done.

## How it works

- **One call, one Twilio ConversationRelay session.** makecall creates the call with inline TwiML pointing Twilio at its websocket. Twilio transcribes the other side and sends text; makecall streams Claude's reply back token by token, and Twilio speaks it. Keypresses, language switches and hang-up are websocket messages too.
- **One Claude request per turn**, streamed, with four tools: `press_keys`, `wait`, `switch_language`, `end_call`. Tool inputs are validated before anything happens on the line; an invalid one goes back to the model as an error.
- **History is append-only.** Interruptions, keypresses and tool results become notes on the next turn rather than edits to earlier ones, which keeps the prompt cache valid across the call. If the other side talks while a reply is still being generated, that turn is cancelled and its input carried into the next one.
- **Hang-up waits for the goodbye.** It estimates how long the last sentence takes to say before sending `end`, and an interruption during the goodbye doesn't cancel it.
- **Afterwards**, a second request turns the transcript into a structured report (`completed` / `partially_completed` / `not_completed` / `voicemail`, summary, key facts, follow-ups), written in the language of the task. Calls that never connected get a report without a model call.
- **Webhooks are checked twice:** a per-call random token in every callback URL, and Twilio's request signature.

### Latency

Every turn waits for the model's first token, so the model choice is what you hear as the pause before each reply. The default is `claude-opus-5-5` at `low` effort. `MAKECALL_MODEL=claude-sonnet-5-5` or `claude-haiku-5-5` answers faster and is cheaper, but holds a complicated call less well. Rehearse with `makecall simulate --model …` to compare.

## Development

```bash
uv sync
uv run pytest
```

Tests use a scripted fake model and a fake Twilio, so they run offline and cost nothing.

## 中文简介

makecall 是一个可以自己部署的 AI 外呼服务：给它一个号码和一句话任务，它用 AI 语音打过去，自己过电话菜单、等候、被打断也能接上，事情办完就挂，最后给你一份结构化报告（结果、要点、你还要做什么）。

- 支持英文和普通话，对方说另一种语言时会中途切换。
- 开场第一句就说明自己是代你打电话的 AI 助手、通话会转成文字；只说你在 `context` 里给它的信息，不编造，不替你付钱或答应任何承诺。
- 三种用法：REST API、命令行，或者作为 MCP 服务器接进 Claude（`/mcp`，同一个 API key）。
- 打真电话之前可以先用 `makecall simulate` 在终端里演练，你来扮演接电话的人。
- 需要 Twilio 号码（打开 ConversationRelay）和 Anthropic API key；Twilio 要能从公网访问到服务，最省事的是部署到 Fly.io（见上文 Setup）。
- 默认只允许拨 +1，屏蔽 900/976 付费号码和 N11 服务号码，每个 key 每天默认最多 20 通、每通最长 10 分钟。

适合打给商家和机构办事（订位、问营业时间、查库存、问诊所有没有空档），不要用来做推销或者打给没同意接听的个人；美国 FCC 把 AI 语音外呼算作 TCPA 下的「人工语音」，打给个人手机一般需要对方事先同意。

## License

MIT

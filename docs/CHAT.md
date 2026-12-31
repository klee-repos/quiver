# Chat with the desk over Telegram

You talk to Quiver Desk in a private Telegram chat. The desk answers questions about the
book, the companies, the filings, and the trades. It sends proposals as cards with buttons.
Nothing trades unless you tap **Approve**.

`deploy/runner/chat_bridge.py` runs the chat. The unit is `quiver-chat.service`. It is
always on, and it is the only process that polls the bot token.

## Why Telegram

The box has no public inbound port (an IAP-only firewall). The Telegram Bot API supports a
long poll: the box connects out to Telegram over HTTPS. So the chat needs no public
endpoint, no phone number, and no SMS registration.

## The conversation

### Intake

1. The bridge long-polls `getUpdates` (5 s) for messages and button taps.
2. It accepts an update only from a private chat, from a `from.id` in
   `TELEGRAM_ALLOWED_CHAT_IDS`, with `chat.id == from.id`. Any other sender gets "Not
   authorized. Your chat id is NNN." once. Then the bridge ignores that sender.
3. The bridge stores each owner message in `chat_messages` before it moves the update
   offset. A crash re-delivers the update, and a unique index drops the duplicate. No
   message is lost.
4. On start, the bridge processes the backlog in order. Telegram holds updates for 24 hours
   while the bridge is down.
5. A forwarded message gets "I don't act on forwarded messages. Just type it to me
   yourself." and runs no turn. A forwarded text is not the owner's own words, so it must
   never reach `decide_words` or count as a typed yes. A message with no text (a photo, a
   sticker) gets a line that says the desk reads text only.

### The reaction

The chat runs on telegrammar (a shared chat library; see "The chat library" below). It puts
one reaction on each of your messages. telegrammar's reactor picks the emoji for what the
message says (the classifier model, `QUIVER_CLASSIFIER_MODEL`), from the emoji that Telegram
allows as reactions. The desk has no `react` tool.

- A typed decision ("yes, approve") that Python decides gets 👍 when it acts and 🤔 when it is
  refused. The reactor does not replace that reaction.
- The bridge records each reaction in `chat_messages.reaction`.

### Short messages

- The desk's reply is the message. telegrammar splits it into short bubbles (one paragraph is
  one bubble). The desk has no `say` tool.
- Model text goes out as plain text, with no `parse_mode`: HTML from a model reaches you as
  text, and a link always shows its URL.
- Python's notes and cards go through the outbox (`lib/desk/outbox.py`), which waits at least
  0.8 s between messages to one chat. A card the desk makes in a turn goes out after the
  desk's last bubble, so the card is the newest message.
- telegrammar sends the typing action while a turn runs.
- An agenda item sent as written (the desk said nothing, or its turn failed) uses the
  outbox's renderer (`render_model_text`).

### One thing at a time (the agenda)

Background work never blasts you. The analyst's reports and cards, the drift check and the
close brief wait on the agenda (`lib/desk/agenda.py`). The desk brings them up
one at a time, like an assistant with a list.

- When you are free, the bridge opens the next item and the desk tells you about it in its
  own words. The item's card comes right below. You are free when nothing is open, no turn
  runs, no trade you tapped is still at the broker, no fresh card waits on you, and your last
  act is old enough: 4 s after a tap, 2 minutes after the desk's last reply.
- The next item comes up after you deal with the open one. A tap on its last card
  closes it. "Next", "skip" or a decision in chat closes it too, and the desk can bring up
  the next one in the same reply. An item with no card (the brief, a report) closes when you
  answer it. With no reply, the open item ends 4 hours after it came up, so the next one can
  come up; its card stays in the chat with its buttons. Only the newest close brief waits: a
  new brief replaces an older one that has not come up.
- Urgent things do not wait forever: a trade card, research you asked for, a weaker thesis
  on a holding, or the results of a holding takes over an item you left unanswered for 20
  minutes.
- When the desk says it will send the analyst's read later, it first marks that read
  (`promise_read`), so the read comes up first as soon as it is ready. With no read on the
  way, the desk does not promise one.
- Nothing is lost quietly. If a card expires before its item comes up, the report still comes
  up, with a note. A failed analysis comes up too.
- "Later" puts one item back in line for some hours. "Hold the rest for an hour" stops new
  items until then.
- Ask "what's left?" and the desk answers from the agenda: how many things wait, and the
  next one or two.
- Order: a trade card, research you asked for, a thesis that got weaker on a holding, and the
  results of a holding come first. Then the change cards, a thesis that got stronger on a
  holding, the other reviews and the close brief. A news check that changes nothing is not
  brought up: the close brief covers it.
- Ask to see a card again and the desk sends it as the newest message. The old copy says
  "Moved down" and its buttons stop working.
- These still come at once, because they answer what you just did: a tap answer, the fills,
  a new card after a price move, and the trade card after you confirm a change.
- `/stop` during the desk's telling of an item stops it, puts the item back in line and holds
  the list for an hour.
- `/status` shows how many items are open, waiting and fyi.

### Plain English

The desk and the analyst write for a reader with no finance training, and they talk like a
partner, not a report. Their prompts (`prompts/desk.md`, `prompts/analyst.md`) follow the
agent-persona skill's written voice: lead with the view, give the one or two facts that
explain it and what they mean for you, use full connected sentences, and end with the one
thing the desk needs from you. No labels ("Good:", "Value:"): `report` refuses a line or a
sentence that starts with one, and the prompts forbid them. No counters, no recaps. Words
stay common and sentences short, but a thought is never chopped into fragments. A finance
term gets a plain explanation the first time it appears in a message, and the prompts name
one word for each idea (for example "what one share is worth", not "fair value"). The cards
(`lib/notify.py`) use the same words; a thesis card is short paragraphs.

### The price ladder

Ask what the desk thinks of a name, how it looks now, or whether to buy, add or sell. The
desk answers with the price ladder (`price_ladder`). First its view: where today's
price sits against the cases, and what the plan says. Then one line per price, cheapest
first: the price, its name (if things go badly, a good price to buy more, the middle case,
today, a good price to sell some, if things go very well), what you pay as a multiple of a
year of sales, and what you bet on at that price. Then what it would take: how much sales
must grow before today's price costs what the bad case costs now, with the inputs and their
limits (a year of sales taken from one quarter, a share count that changed). Python computes
every number; the desk does no arithmetic.

### Research on request

Ask about a ticker ("look into NVDA"). The desk gives the facts it has, then calls
`load_company` (when the name is not loaded) and `start_deep_dive` with your question as the
focus. The analyst reads the annual and quarterly reports, the latest results release and the
results call, records the facts with exact quotes, values the company, and files its report
with a thesis card. Research you asked for comes up first on the agenda. A name with no SEC filings cannot be loaded. The desk runs at most
6 deep-dives a day.

To review each holding at once, run `tick.py desk-review` on the box. It queues one deep-dive
for each position in the newest snapshot, largest first, with the 6-a-day limit off. Each
review ends with keep, buy more, sell some, or sell all, and a card when a change is due.

### Turns

One turn runs at a time. Messages that arrive during a turn wait. The next turn takes all of
them together. A turn has 600 seconds. On a timeout the bridge stops the turn and sends:
"That took too long, so I stopped. Ask again, or ask me for a deep-dive." Long work goes to
`start_deep_dive`, which runs in the worker and reports back.

The turn input starts with a `<desk_updates>` block. It lists what the desk already sent
or did since the last turn: monitor events, analyst messages, proposals, and fills. Your
messages follow it:

```
<desk_updates since="2026-10-27T18:40:00Z">
[14:40 ET · monitor] ANET filed an 8-K, item 2.02 (results). Analysis queued.
[15:02 ET · proposal #41] Buy $412 of CEG. Waiting on your tap until 4:00 PM ET.
</desk_updates>
<owner message_id="5512" sent="15:10 ET">what do you think about the ANET numbers?</owner>
```

The bridge escapes `<` and `>` in all embedded text, so quoted text cannot forge a tag. The
desk does not repeat an update unless you ask.

### Turns and memory

Each turn is one `claude -p` process (telegrammar's `ClaudeCLI`), with the desk tools over
MCP (server name `desk`) and the `WebSearch` built-in. There is no resident session. The
turn input holds the conversation of the last day from telegrammar's `chat.db`
(`state/chat/chat.db`), the context blocks (`desk_updates`, `owner_rules`, `lessons`, the
agenda, `bring_up`), and your new messages with their message ids. The desk retrieves each
older fact from the research memory with tools.

- **Intake** (`at_least_once`): each owner message is stored in `chat.db` before the offset
  moves, and in `chat_messages`. A crash in a turn leaves the message for the next start.
- **During a turn:** a tap runs at once. A message is read at once, so a typed decision acts
  at once; other text joins the next turn.
- **Offline taps:** a tap in the first batch after more than 60 s with no good poll (the poll
  time is in `bridge_state.last_poll_at`) gets "I was offline when you tapped. Tap again." and
  changes nothing.
- **First start:** the bridge copies the last day of `chat_messages` into `chat.db` once.

### The chat library

`deploy/runner/chat_bridge.py` makes a telegrammar `Chat`. `DeskTools` (a telegrammar
`Toolbox`, in `chat_bridge.py`) holds the desk tools and the hooks: commands, taps, typed
decisions, the agenda, the context blocks, and the mirror to `chat_messages`. Only
`approvals.handle_tap` and `approvals.handle_words` approve a card. A card goes out only
through `outbox.send_card`.

- `python deploy/runner/chat_bridge.py ask "TEXT"` runs one desk turn in the terminal with the
  service's own builder. Nothing goes to Telegram. It exits non-zero on an agent error.
- The live healthcheck's `chat_tools` check runs `ask --deny-tools "reply with exactly:
  CHAT_OK"`.

### Errors

- **Auth** (the token is invalid or expired): "My Claude login stopped working. Rotate
  CLAUDE_CODE_OAUTH_TOKEN (see docs/DEPLOY.md)." The bridge also sends one `auth_error`
  page (stage `desk`).
- **Usage or spend limit:** the desk quotes the limit text from the error.
- **Any other error:** "I hit an error: \<first line>". The full error goes to
  `logs/desk/bridge.log`.

## Commands

Python answers these without a model turn:

| Command | Effect |
|---|---|
| `/status` | Snapshot age, pending proposals, the agenda counts, the last monitor run, the halt state, and the Robinhood login state. |
| `/clear` (also `/reset`, `/new`) | Empties the conversation history in `chat.db`. The research memory and `chat_messages` stay. |
| `/stop` | Stops the running turn. |

`/help` and `/start` give a one-line summary of the desk and these commands.

## The tools by role

D = the desk agent (`quiver-chat`, Sonnet 5.5). A = the analyst (`quiver-worker`, Opus
5.5). `lib/desk/tools.py` holds every tool. Each tool takes typed input and returns compact
JSON.

Both roles also have four built-in tools: `Read`, `Grep`, `Glob`, and `WebSearch`. `Read`,
`Grep`, and `Glob` work only inside `lib/`, `deploy/`, `docs/`, `prompts/`, `tests/`, and
on `tick.py`, `config.yaml`, `EXECUTE.md`, `SNAPSHOT.md`, and `README.md`. A `Grep` or `Glob`
on the repo root is denied, because it would reach `state/` and `.env`.

**Read tools (D, A):** `portfolio_view`, `refresh_portfolio`, `get_quotes`, `get_book`,
`list_companies`, `get_company`, `search_research`, `list_filings`, `get_filing_sections`,
`get_document`, `get_financials`, `get_metrics`, `run_valuation`, `price_ladder` (the
company value and the multiples of sales and profit at each price, on one share count),
`get_technicals`,
`get_transcript`, `get_etf_lookthrough`, `get_events`, `get_proposals`, `get_track_record`,
`get_attribution`, `get_settings`, `ledger_query` (one read-only `SELECT`, at most 200
rows), `screen_companies`, `get_learning` (the graded record of every forecast, the lessons
and your rules).

**Write tools that need no tap:**

| Tool | Role | Effect |
|---|---|---|
| `remember`, `forget` | D | telegrammar's memory tools: a short note in `chat.db` that each turn reads. |
| `report` | A | Files the analyst's report on the job's agenda item. Sends nothing. |
| `bring_up_next` | D | Opens the next agenda item and returns its report and cards. Only after you spoke in the turn. |
| `close_item` | D | Closes the agenda item you dealt with. Its card stays open until you tap it or it expires. |
| `defer_item` | D | Puts an agenda item back in line for 1 to 72 hours. |
| `hold_agenda` | D | Stops new agenda items for 0 to 24 hours (0 lifts the hold). |
| `show_card` | D | Sends a pending card again as the newest message. |
| `promise_read` | D | Marks the analyst's coming read on a ticker, so it comes up first. Refused when no read is on the way. |
| `load_company` | D, A | Loads a company or an ETF: filings, sections, XBRL, metrics, transcript. A new name gets `status='candidate'`. |
| `fetch_document` | D, A | Fetches a web page and stores its text, so the desk can quote it later. |
| `record_finding` | D, A | Stores a fact only if its quote is in a stored document. |
| `add_note` | D, A | Stores a note: a one-off fact or preference. |
| `add_rule` | D | Stores a standing rule you state ("always", "never", "keep X at"). It cites your message. Every desk turn and every analyst job sees it. |
| `retire_rule` | D | Retires a rule when you drop or change it. |
| `retire_lesson` | D | Retires a lesson you disagree with. You outrank any lesson. |
| `set_research_status` | D | Sets `candidate`, `watch`, or `rejected` with a reason. Never `holding` or `dropped`. |
| `log_news_event` | D, A | Creates a `news` event from a stored news document with a feed date in the last 7 days. |
| `start_deep_dive` | D | Queues a deep-dive for the analyst, with an optional `focus` (the owner's question). One at a time per ticker, at most 6 a day. |
| `record_verdict` | A | Closes an event's analysis: `intact`, `strengthened`, `weakened`, or `broken`, with the analyst's chance that the name beats SPY over the window. Python grades that chance later. |
| `record_forecast` | A | A deep-dive's chance that the name beats SPY over 90 days. |
| `curate_lessons` | reflect | Adds or retires lessons. Python checks each change. |
| `withdraw_proposal` | D, A | Withdraws a pending proposal that the desk made. |

**Proposal tools (you tap):**

| Tool | Role | Input |
|---|---|---|
| `propose_trade` | D, A | `tickers`, `origin` (an event or your message), `fraction` (0.25, 0.5, or 1.0, for a trade you ask for), `rationale`, `evidence` |
| `propose_change` | D, A | `change` (one of the seven kinds), `rationale`, `evidence` |

No tool approves, executes, places, or cancels an order. No tool edits a file, runs a shell
command, or changes code. A test (`tests/test_desk_tools_static.py`) parses
`lib/desk/tools.py` and enforces this.

The desk proposes a trade on its own only when an event shows a change. When you ask for a
trade, the desk passes your message id as the origin, and the card quotes your message word
for word.

### The plan follows the conversation

A request in chat moves the plan. Only an order waits for a tap.

- "Buy $50 of VRT", "sell half my SMH", "take VRT to 9%": the desk sends one trade card with
  the size you asked for. The card says how the plan moves ("VRT goes from 7.0% to 8.8% of
  the account and cash goes from 18.0% to 16.2%") and the cash before and after. **Approve**
  sends the order; the plan moves with it when it fills. **Reject**, an expired card, or an
  order that is never placed moves nothing. New numbers after a price move keep your size.
- "Buy more VRT": the desk works out a size with you on Python's numbers (`plan_trade`),
  says where the money comes from, and sends the card.
- The plan's cash share never blocks a trade you ask for. The $5 buffer and a set
  `cash_floor_pct` still do. When cash is short, the desk says how much can be spent and
  asks which holding to sell.
- "Make VRT 9%", "add NVDA at 5%", "a good price to buy more is $200": the change applies at
  once, with no Confirm card. Python sends a short note with the exact numbers ("I changed
  the plan as you asked: VRT from 7.0% to 9.0% and SGOV from 18.0% to 16.0% of the
  account."), then the trade card, if a trade follows. When no trade follows, the desk says why.
- A risk setting (`set_risk`) and lifting a halt (`resume_trading`) still need **Confirm**.
- A change the analyst proposes is still a card with **Confirm**.

## Taps and cards

### The cards

The outbox sends each proposal as a card in plain prose: the exact orders, the dollars, the
effect on the book, the reason, and the evidence. Example:

> Proposal #41. Buy $412 of CEG, about 1.6 shares at $257.03. That takes CEG from 7.4% of
> the book to its 9.0% target. Why: the Q3 10-Q raised data-center PPA backlog and the price
> is under the agreed buy-below of $260. Evidence: finding #212 (10-Q MD&A), reverse DCF now
> implies 8.1% FCF growth against 14% in the thesis. Open until 4:00 PM ET.

| Card | Buttons |
|---|---|
| Trade | **Approve**, **Reject** |
| Change | **Confirm**, **Reject** |

The seven change kinds:

| Kind | What it changes |
|---|---|
| `add_company` | Adds a name to the book with a target weight and an entry rule. |
| `drop_company` | Sets a name's target to 0 and its status to `exiting`. |
| `set_weights` | Changes target weights and bands. |
| `set_risk` | Changes one setting in `desk_settings` (for example `requote_tolerance_pct`). |
| `set_premise` | Writes a new premise version and the goal. |
| `set_thesis` | Writes a new thesis version and its buy-below and trim-above levels. |
| `resume_trading` | Lifts today's daily-loss halt. It never touches the `KILL` file. |

A confirmed change that implies a trade sends a second card with its own **Approve**
button. A Confirm never approves a trade. A plan change from your own message applies at
once, with no change card (see "The plan follows the conversation").

### What happens on a tap

The bridge handles a tap at once, in its own task. It does not wait behind a running turn.
`lib/desk/approvals.handle_tap` runs these checks in order. The first failure answers the
tap and stops:

1. The button data parses. Your user id is on the owner list. The chat, the message, and
   the nonce match the proposal.
2. The proposal is `pending`. Otherwise the answer gives its current state.
3. The proposal has not expired. A proposal expires at the close of the current session.
4. For **Approve** on a trade: no `KILL` file, and the day the order goes is not halted.
   Otherwise the proposal stays open and the answer gives the reason in a popup.
5. One conditional `UPDATE` claims the proposal. A second tap gets "Already approved".

Then the bridge replaces the buttons with the result: "Approved", "Rejected", "Expired",
"Price moved", or "Replaced by #N".

**Approve works at any hour.** When the market is closed, or closes in less than 6 minutes,
the tap approves the trade and holds the order. The desk sends it at 9:40 AM ET of the next
session, and says so: "Approved. The market is closed now, so I send #41 at 9:40 AM ET on
Thursday, November 5." The buttons become "Approved, sends Thu 9:40 AM ET" and **Cancel**.
Tap Cancel before 9:40 AM ET to stop the order. After 9:40 AM ET it is too late to cancel,
and the desk says so. At 9:40 AM ET the broker re-quotes each leg
as always. If a price moved more than `requote_tolerance_pct` overnight, you get new numbers
with new buttons, and nothing is placed.

On **Approve**, the desk answers "On it. Checking the price now." The broker runner
re-quotes each leg. If a price moved more than `requote_tolerance_pct` (1.5% to start), the
desk sends new numbers with new buttons and places nothing. Otherwise the broker places the
checked orders and the desk tells you the fills. If the broker has not started 3 minutes
after your tap, the desk tells you: "The broker has not started #41 yet."

**An old tap does not act.** If the bridge was offline for more than 60 s before a batch of
updates, each tap in that batch changes nothing. The bridge answers "I was offline when you
tapped. Tap again." and keeps the buttons.

**A "yes" in chat approves the card**. A reader model says what a typed reply means
(`lib/desk/reading.py`, `prompts/reply_reader.md`): approve, reject or neither, and which card.
It is a call of its own with no tools. It sees only the owner's message and the card's checked
fields. Python then decides the card as a tap does, with no desk turn
(`approvals.handle_words`). A reply that names neither the act nor the card ("yes", "do it")
decides only when the card is the desk's last message, and a mere "ok" or "sure" approves
nothing. A reply with more in it, or a yes to a question after the card, goes to the desk,
which calls `approve_card` with the owner's message id; the reader reads the same message
again. A question never approves, and neither does a condition, a change or a delay. If the
reader fails, nothing is decided and the buttons still work.

## The research memory

The ledger stores everything the desk reads or says:

- every filing section, earnings release, transcript, news article, and fetched web page
  (`documents`);
- every finding, with its exact quote and the id of its source document (`findings`);
- every note, for example an owner preference (`notes`);
- every chat message, in both directions (`chat_messages`);
- every thesis version, premise version, event, verdict, and proposal.

Four SQLite FTS5 tables index the text: `documents_fts`, `findings_fts`, `notes_fts`, and
`chat_messages_fts`. The nightly ledger backup covers all of them.

**`search_research`** searches them. Its input is `query`, and optionally `ticker`, `kinds`
(`document`, `finding`, `note`, `chat`), `since`, and `limit` (at most 20). It returns BM25
hits with a snippet, the source, the date, and the id. The desk runs it before it says it
does not know. So you can ask "what did ANET say about AI back-end networks last quarter?"
or "why did we add GEV?" in any later conversation.

**Exact quotes.** `record_finding` stores a fact only if its quote appears in a stored
document. Python checks the quote. Each number the desk states names its source: a filing
and section, a finding id, or a metric.

## What the desk learns

The rules in short:

- **Each call is a forecast.** Each analyst verdict, each deep-dive and each card writes the
  chance that the name beats SPY over a fixed window: 30 days for a headline or a price
  level, 90 days for the rest. The window starts at the next close, so the call cannot see
  any of it.
- **Python grades it.** After the close, `tick.py learn-grade` reads the market closes and
  marks each forecast at 30, 90, 180 and 365 days. At the end of the window the forecast is
  right or wrong, with a Brier score (0.25 is a coin flip; lower is better). No model writes
  a grade. Cards you rejected are graded too, so you can see what they would have done.
- **The desk keeps lessons.** When 5 or more forecasts have resolved, a weekly reflect job
  reads them and adds or retires short lessons. Python checks each one: it cites at least 3
  graded forecasts, it repeats no other lesson, and it says nothing about approvals or
  limits. Each lesson counts how often the calls that used it were right. A lesson that does
  worse than a coin flip retires by itself. The review comes up on the agenda: "What I
  learned from N graded calls."
- **Your rules win.** Say "from now on…" or "never…" and the desk stores it with `add_rule`.
  Python then sends you a short notice with the rule's exact words, so a rule you did not
  give is seen at once. Every desk turn and every analyst job sees your rules, and a rule
  wins over any lesson. A rule about approvals or limits is refused: a limit is a risk card.
  Say "drop that rule" or "I disagree with that lesson" to retire one.
- **Ask how it is doing.** "How good have your calls been?" makes the desk answer from
  `get_learning`. With fewer than 20 graded calls it says the sample is too small to judge.

Nothing here can size, approve or place a trade. The learning code is on the research side
of the decision wall.

## The walls

The chat runs a model over untrusted text (filings, news, web pages). These walls keep it
off the order path. [README.md](../README.md#the-nine-walls) lists all nine.

1. **No broker.** The unit hides `state/claude-config` (the Robinhood OAuth) and
   `/etc/quiver` at the kernel level (`InaccessiblePaths=`). The desk uses its own config
   dir, `state/claude-desk`, with no MCP server registered. The SDK options set
   `strict_mcp_config=True` and `setting_sources=[]`.
2. **A fixed tool set.** The session has only the four built-in tools and the desk's typed
   tools. `Bash`, `Write`, `Edit`, `NotebookEdit`, `WebFetch`, and `Task` do not exist in it.
   A `PreToolUse` hook allows a call only for a tool on the role's allowlist. It confines
   file reads to the repo by realpath and denies the secret paths
   (`lib/desk/guard.py`). If the hook fails, it denies.
3. **No secrets in the model process.** At start, the bridge reads its secrets into a
   `Secrets` object. Then `scrub_process_env()` deletes every `os.environ` key outside a
   short allowlist, before the first SDK client starts. No tool returns a secret.
4. **Approval only by the owner.** `lib/desk/approvals.py` is the only code that approves:
   `handle_tap` for a tap, `handle_words` for the owner's typed "yes". Python
   reads the owner's stored message; a model never decides the intent. The desk's
   `approve_card` only names a card and an owner message of the turn.
5. **Owner allowlist by user id.** A message or a tap counts only from an owner `from.id`,
   in a private chat with that id.
6. **SSRF-safe fetch.** `fetch_document` refuses private and metadata addresses and pins
   the checked address.

The chat unit writes the ledger, so `ReadWritePaths=` includes `/opt/quiver/state`. The
kernel does not make the chat process read-only. The tool set keeps the desk off the order
path. The chat unit cannot write `/var/log/quiver`, so it cannot forge the `tick.log` lines
that the alerts read.

**Remaining risks:**

- A person who holds your Telegram session can chat with the desk and tap Approve. Turn on
  Telegram two-step verification (Settings → Privacy and Security → Two-Step Verification).
- Telegram bot chats are not end-to-end encrypted. Positions and P&L pass through Telegram,
  and the ledger stores the chat.
- A prompt injection in a filing, an article, or a web page can make the desk propose
  something. It cannot execute anything: you see every proposal and tap it yourself.

## One-time setup

### 1. Create the bot and get your chat id

1. In Telegram, send `/newbot` to **@BotFather**. Pick a name and a username. BotFather
   gives you a bot token like `123456789:AA...`. Keep it secret.
2. Send any message to your new bot.
3. Get your numeric chat id. Message **@userinfobot**, which shows your id. Or, when the
   bridge runs with another id on the list, message the bot: it answers "Not authorized.
   Your chat id is NNN." The bridge does not start when the list is empty.

### 2. Put the values in `.env`

```
TELEGRAM_BOT_TOKEN="123456789:AA..."
TELEGRAM_ALLOWED_CHAT_IDS="NNNNNNNNN"     # comma-separated for more than one
```

Both are required. `setup.sh` stops without them. The same bot sends the outbox messages,
the close brief, and every page. `TELEGRAM_ALERT_CHAT_IDS` (optional) sends the pages to
other chat ids.

### 3. Push them and deploy

Follow [docs/DEPLOY.md](DEPLOY.md): `./deploy/gcp/bootstrap-gcp.sh` pushes the secrets,
Terraform grants the box read access (`locals.secrets` lists both keys), and `setup.sh`
writes `/etc/quiver/quiver.env` and starts `quiver-chat.service`. To change a value on a
running box, use the `quiver.env` refresh in docs/DEPLOY.md, then
`sudo systemctl restart quiver-chat.service`.

## Operating it

```bash
journalctl -u quiver-chat.service -f              # the bridge output
tail -f /opt/quiver/logs/desk/bridge.log          # one JSON line per event
sudo systemctl restart quiver-chat.service        # after a quiver.env change
```

Read the recent chat from the ledger:

```bash
sudo -u quiver sqlite3 -readonly /opt/quiver/state/ledger.db \
  "SELECT role,source,reaction,substr(text,1,60) FROM chat_messages ORDER BY id DESC LIMIT 6;"
```

Do not stop the chat for long. It is the only path for taps. Taps that arrive while it is
down act as old taps when it starts (see "What happens on a tap").


## Orders, cancels and Robinhood from the chat

- **Approve in words.** Reply "yes, approve", "do it" or "approve 51". The reply is read
  and the card decided; the buttons still work. "cancel" stops an order held for the open. A
  question or a condition goes to the desk.
- **Limit and stop orders.** "Buy 2 VRT at 195 or less, good till cancelled" or "put a stop on
  CEG at 240". The card shows the shares, the price and GTC.
- **Cancel an open order.** "Cancel my VRT order". The desk reads the open orders, then sends
  a cancel card; say yes.
- **Ask Robinhood anything it can answer.** Open orders, realized profit, tax lots, price
  history, analyst ratings, earnings dates, option chains, watchlists, alerts, scans. The
  answer takes about a minute (one broker run). Watchlist and alert changes run at once.

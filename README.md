# SideQuest Guild bot

Game Master, the Discord bot for SideQuest, an Alliance guild on World of Warcraft: Forever. It posts guild events
and takes sign-ups in Discord, hands out roles based on the [website](https://sidequest-guild.com), awards chat
levels and badges, and keeps the server tidy.

The bot never opens the database. It talks to the API in
[SideQuest-Guild/website](https://github.com/SideQuest-Guild/website) with a shared key, and anything it remembers
lives there.

## What members see

- **Events.** Every guild event has a Discord event and a thread in the events forum. The thread has **Going**,
  **Maybe** and **Can't** buttons. For a raid or dungeon the bot asks for your character, class and role the first
  time, then reuses them. Sign-ups made here and on the website are the same sign-up. A recruitment drive's thread
  has no sign-up buttons; its starter post shows a leaderboard of top inviters instead, and the bot posts a
  shout-out in the thread each time a recruit qualifies.
- **Roles from the website.** Sign in on the website and you get *Signed the Ledger*. Link Battle.net and you get
  *Battle-Tagged*. When you're confirmed in the guild in game, you get *New Arrival* and the guild channels open.
  Linking Battle.net confirms you by itself once one of your characters is on the guild roster (the bot checks every
  30 minutes); otherwise an officer confirms you. Until you sign in or are confirmed you hold *At the Gate* and
  see only the sign-in channel.
- **Guild ranks follow the game.** Promote or demote someone in game and their Discord rank role follows: the bot
  reads each member's rank from the Battle.net guild roster (synced every 30 minutes) and, once a minute, gives them
  the matching role (*Quest Master* down to *New Arrival* and *Alternate Path*) and takes away the rest. The game cuts
  rank names at 15 characters, so *Expedition Lead* means *Expedition Leader*; an alt rank such as *Quest MasterAlt*
  means *Alternate Path*. A member with characters at several ranks gets the highest. The officer roles (*Quest
  Master*, *Quest Guide*, *Expedition Leader*) come only from characters their own linked Battle.net account owns, so
  no addon upload or site link can make someone an officer. Members with no character on the roster keep the rank
  roles they have.
- **Named after your character.** The first time the site knows one of your characters on the guild roster, the bot
  sets your server nickname to the one you joined the guild on, if you don't have a nickname yet. It does this once:
  change it whenever you like. Members who were already here before this aren't renamed.
- **Confirm in guild.** For someone who won't sign in on the website: an officer (Quest Master or Quest Guide)
  right-clicks them, then Apps, then **Confirm in guild**, or approves a request posted from the gate (below). They
  get *New Arrival* without *Signed the Ledger*.
- **The gate.** `#sign-the-ledger` and `#guest-chat` explain how to get in and link to the site. Someone who'll
  never sign in can press **I'd rather not sign in** in `#sign-the-ledger`, give their character name, and a
  request lands in `#officer-chat` with a **Confirm in guild** button for an officer.
- **Guests can stay.** PUG players and friends who aren't in the guild keep `#guest-chat` for as long as they like.
  Anyone who signed the ledger but isn't in the guild gets the *Guest* role, which the bot makes itself: they can read
  Class Halls, Dungeons and Raids and `#pull-reviews`, and see who's in The Tavern and Goldshire Basement without
  joining. It goes away within a minute of joining the guild.
  Each new sign-in is posted for officers with **Approve** and **Keep as guest**; a guest's **Approve** button keeps
  working for later. When a guest wants in, they press **Join the guild** in `#guest-chat` and give their character:
  officers get the request in `#officer-chat`, invite them in game, then press **Confirm in guild**.
- **A welcome DM** when you first sign in, and a pinned **Start here** button in `#guest-chat` that shows it again.
- **Levels.** XP comes from four places:
  - **Chat:** 15 to 25 XP per message, at most once a minute.
  - **Voice:** 5 XP a minute while you're in a voice channel with at least one other member and not deafened. The
    AFK channel doesn't count.
  - **Events:** 150 XP for each guild event you attend, once an officer marks you as came. If nobody takes
    attendance, signing up as Going counts a day after the event starts.
  - **#lfg groups:** 50 XP for each group you spend ten minutes or more in, once the group ends.

  Event and group XP is checked every five minutes, and each event or group pays once. Level-ups from voice are
  announced in the voice channel's chat; from events and groups, in the server's system channel. A level-up
  channel set with `/levels` overrides both. Level roles from *Lv 5 · Wayfarer* to *Lv 50 · Legend* come on their
  own; level roles don't stack, so members keep only their highest one. No-XP channels and roles apply to
  everything.
- **Server stats.** The bot keeps hourly counts of messages and time spent in voice with someone else outside the
  AFK channel, for every member, whether or not leveling itself is on. Officers see guild-wide stats and
  leaderboards on the website; every member sees their own chat, voice, event and group activity on their Hall of
  Heroes profile. `/stats backfill` reads past message counts from channel history once, so counts don't start at
  zero.
- **Badges.** Earn one on the [Hall of Heroes](https://sidequest-guild.com/heroes/) and the bot gives you its role
  and says so in chat.
- **Council loot.** When officers award a chase item, legendary/special/rare piece or crafted tier by council
  decision in the addon, the bot posts it to the loot log channel with the item, winner, GP and the officers'
  one-line reason. A later void gets a short follow-up note.
- **Character roster.** Every 30 minutes the bot tells the website who's currently in the guild, so character pages,
  the roster and hero boards at [sidequest-guild.com](https://sidequest-guild.com) stay current with Discord and
  the in-game addon. When a roster character first reaches level 40 or 60, it's posted to the announcements
  channel.
- **Away on a Quest.** Mark away dates on the website and you hold this role for those days.
- **The weekly board.** Every Monday at 10:00 Central the bot posts a card for each of the week's events, with
  Going, Maybe and Can't buttons, **More info** and **Thread** links, and who's going, maybe or can't. The cards keep
  up as people sign up. A week with no events gets no cards. A recruitment drive's card has no sign-up buttons or
  lists; it shows how many recruits are invited, joined and qualified instead.
- **The market report.** At 10:00 Central the bot posts the biggest movers, the best materials to gather by
  level and zone, and each profession's most profitable crafts after fees. The daily sales estimate covers
  distinct report items. The median daily change uses only items priced on both of the last two complete UTC days.
  Item names open the regular item pages. **Chart**, **Top flips** and the 24-hour house index open the terminal,
  which checks Discord sign-in and the beta role. The bot never posts private resale picks in the channel.
  The full daily and weekly reports stay available to members. Missing or stale data delays the post.
- **WoW: Forever news.** Every five minutes the bot checks Blizzard's own forum posts about WoW: Forever and
  Wowhead's WoW: Forever news, and posts each new one in the feed channel with a link to the full post.
- **Class halls.** Each class has a post in `#class-halls`, named like `Warrior Hall`. Picking a class role adds you
  to its post and dropping the role takes you out. In each hall the bot posts and pins the guides the guild
  recommends for that class (Method and Mobalytics, one button per guide), and edits that post when the list changes.
  When Blizzard posts WoW: Forever hotfixes, each class's changes go to that class's hall as their own post, even if
  no feed channel is set. The bot also keeps a **Choose your class** post pinned at the top of `#class-halls`
  (unpinning any other post, since a forum pins only one), and the class role menu lives in it.
- **Dungeons and raids.** Every dungeon and raid has a post in `#dungeons-and-raids`, titled exactly like it and
  created right below `#class-halls` the first time the bot has one to make. A post with a guild guide on
  [sidequest-guild.com](https://sidequest-guild.com/dungeons/) links it at the top. Each thread gets Blizzard
  hotfixes and Wowhead tuning reports for that instance, even without a feed channel. Shared rules such as dungeon
  resets and XP go in **General changes**.
- **Addons.** `#addons`, right below `#rules`, lists the community addons the guild recommends for WoW: Forever,
  grouped by who they're for (required for raids, suggested for raids, everyone, leveling, PvP), with a link to the
  full catalog on the website. The bot creates the channel the first time it has addons to show, keeps it read-only
  like `#rules`, and edits its own posts every ten minutes to stay in step with the website without ever reposting
  unchanged content.
- **Roles.** `#roles`, right below `#addons`, lists every role in the server and how it's earned: guild ranks,
  roles given by hand, automatic roles (gate, sign-in, Battle.net link, away, PUG, level and class roles), and
  every Hall of Heroes badge. The bot creates the channel the first time (needs Manage Channels, like `#addons`),
  keeps it read-only, and edits its own posts every ten minutes to stay in step with the guild config and badge
  list without ever reposting unchanged content.
- **Reports.** Anyone can report something privately to the officers: the **Make a report** button pinned in
  `#rules`, `/report [member]`, or right-click a message or a member, then Apps, **Report message** or **Report
  member**. The form asks who it's about (optional) and what happened. Each report becomes a numbered case and gets
  a private thread under `#rules` that only the reporter and the Quest Masters and Quest Guides can see. One report
  per member every five minutes; more goes in the thread. Every ten minutes the bot keeps `#rules` letting people
  post in threads they're added to, while nobody can start a thread there.
- **Report alerts.** Each report posts an alert in `#moderator-only` with **Claim**, **Close**, **Warn**,
  **Timeout**, **Kick**, **Ban**, **Ask for their side** and **Incident** buttons, for Quest Masters and Quest
  Guides only. An action from a report is its own case, linked to the report, and listed on the alert. **Close**
  posts an optional closing note to the reporter, then locks the thread. The reporter can close their own report
  with **Close report** in the thread.
- **Ask for their side.** An officer presses **Ask for their side** on a report's alert, or runs `/askside member
  report`, writes a message, and the bot opens a new private thread under `#rules` with just that member and the
  Quest Masters and Quest Guides. The member never sees the report, who reported them, or the report's own thread;
  the reporter never sees this one. **Close** there is for officers only; closing it locks the thread.
- **Incidents.** Related cases, such as a report, the member's side and any action taken, can share one numbered
  incident so officers see the whole story together. Press **Incident** on a report's alert, or use `/incident new`,
  `add`, `remove`, `show`, `close` and `reopen`. Each incident keeps one post in `#moderator-only`, listing every
  case oldest first and kept current, and shows on the website's Officers page with its saved transcripts.
- **Transcripts.** While a report or response thread is open, the bot records every message as it's posted, edited
  or deleted, including any attachments, so what officers read later is what actually happened even if something
  was removed before the thread closed. Closing the thread reads it one more time to catch anything missed, and only
  officers can read it on the website; nobody else can.
- **Idle threads.** Two days with no new messages in a report or response thread, and the bot asks right there
  whether it should stay open or close, with **Close** and **Keep open** buttons; the reporter (for a report) or
  any officer can answer. Left unanswered for a day, it closes itself with a note saying so.
- **Voice jail.** In `#moderator-only`, choose **Jail a member** and select someone in voice. They spend one
  minute in a private voice room. The bot returns them if they're still connected and can still join the original
  channel, then deletes the room. Officers, GMs, moderators and bots are exempt. Text chat is unaffected.
- **Moderator guide.** `#moderator-only` has a pinned post explaining moderation cases: how reports work, which
  commands and automod open a case, what the bot does when you act, how to review cases with `/cases`, `/case` and
  `/reason` or on the website, and why Discord's own menus skip the case book. The bot checks it every hour and edits
  it if the text changed, such as when the log channel moves.
- **Group voice.** `#lfg` has one button per kind (Dungeon, Raid, World Boss, Leveling, PvP, Hangout). Click one and
  a voice channel opens right away, with a Join link and an **Add details** button to name it, add a note, flag
  needed roles, invite members, and ping the kind's opt-in role. A live card in `#lfg` shows who's in it. The
  owner gets Set activity, Rename, Set cap, Lock/Unlock, Transfer and End buttons in the channel's own chat; if the
  owner leaves, the longest-present member takes over. **Set activity** picks a dungeon or raid (or takes whatever you
  type), and it shows as the voice channel's status under its name; a name typed in Add details or Rename shows there
  too. A channel that stays empty for two minutes, or that nobody joins, goes away;
  its chat is kept for officers for 30 days. Every event thread and weekly-board card has an **Open voice** button that
  opens a group voice channel for that event, or links the one already open.
- **PUG groups.** The **PUG group** button in `#lfg` asks what kind of group, then opens a `pug-raid-1` style voice
  channel and gives you an invite link for players outside the guild. Guests can chat in `#guest-chat`, read Class
  Halls and Dungeons and Raids, and start or reply to threads in `#pull-reviews`. They can see who's in The Tavern and
  Goldshire Basement but can't join. Each group's temporary role follows the shared PUG role's settings for the text
  channels, checked every minute. Each PUG group has its own temporary role, deleted when the group ends. Its players stay in the server as guests, and the next group's
  invite link lets them into that one too. Hosting earns badges: **Open Road** for the first PUG group that keeps an
  outside player and a guild member together for ten minutes, **Crossroads Host** for ten of those, and **Caravan
  Master** for twenty-five.
  A raid leader can also open one from a soft reserve sheet on the website (**Start Discord group**): within about
  ten seconds the bot opens a `pug-raid` group owned by them, posts the sheet link in its chat, and hands the invite
  back to the sheet. That group stays up while empty until 30 minutes after the raid's start time (an hour if none is
  set), so it's ready before people arrive. A group with a soft-reserve sheet starts in **listen-in** mode: any
  guild member can join to listen, but only the raid's people (its sheet's reservers, its owner, and officers) can
  talk, until the owner opens the mic from the group's controls. A raid PUG group opened from `#lfg` can also start
  soft reserves for itself from its own controls — pick a raid and reserves per player, and it opens the sheet and
  listen-in the same way.
- **Server emoji.** Every role icon is also a server emoji named after it: `:warrior:`, `:mage:` and the other
  classes, the ranks such as `:quest_master:`, `:at_the_gate:`, and every badge such as `:first_steps:`. The bot adds
  any that are missing when it starts. It never changes or deletes an emoji, and leaves a name alone if the server
  already has an emoji called that. Delete one and it comes back at the next restart; rename it to keep it out of the
  way.
- **Commands for everyone:** `/rank [member]` shows a level and `/leaderboard` shows the top of the server. `/item
  <name>` looks up a WoW: Forever item and shows its tooltip, icon and sell price; search a whole word (`bless`,
  `thunderfury`), not a partial one. Pasting a link to an item's page on the site shows the same tooltip in chat.
  `/who <character>` looks up a roster or previously looked-up character's level, guild, gear and PvP stats from
  Battle.net, with autocomplete over the roster and past lookups; a hunter's tamed pets show too.
- **Crafters.** `/crafter <query> [profession]` finds guild characters who know a recipe matching `query`, with
  their profession, skill and the matching recipes, including characters synced from Battle.net who never ran the
  addon; `profession` autocompletes from the guild's known professions.
- **Achievements, quests and recipes.** `/achievement <name>` looks up a WoW: Forever achievement and shows its
  points, description and category, with autocomplete over the full catalog. `/quest <name>` looks up a quest and
  shows its area, category, level range, rewards, and its place in its chain (earlier quests, the quest itself in
  bold, and what it leads to), plus any requirements and quests it excludes; autocompletes as you type. `/recipe
  <name>` looks up a recipe (reusing `/crafter`'s search) and shows its reagents, crafted item and the guild
  crafters who know it. `/compare <character1> <character2>` is `/who` for two characters side by side: level,
  class, item level with the lead highlighted, PvP stats, and a per-slot gear comparison table; autocompletes the
  same way `/who` does. `/beast <name> [family]` looks up a tameable beast for hunters and shows its family and a
  portrait, with autocomplete over the beast catalog and, for `family`, over its families; the catalog takes a
  while to build on the API's first request of either, so autocomplete may show no suggestions for a few seconds
  after a deploy.
- **Auction prices.** `/price <item>` shows an item's lowest current auction price, where it's cheapest, how many
  are listed, and its 14-day price range. `/watch <item> <price>` (e.g. `1g20s`, `35s`, `80c`) DMs you when that
  item's price drops to or below your target; `/unwatch <item>` removes a watch and `/watches` lists yours. Watches
  need your Discord account linked on the site. Price results, watch confirmations and alert DMs include a
  beta terminal button alongside the item page. Alerts link to the house that triggered the watch.
- **Gear sims.** Use `/sim` for a private comparison. Type two or more letters in the command's `item` or `wearing`
  options to search the simulator's catalog. Select a character and submit the command to open the editable form.
  Leave `wearing` blank to use Battle.net. For a public result, post in **Gear sims** in `#class-halls`.
  The bot creates the thread with instructions. Name a character and up to six items to try (a Wowhead link, id or name;
  optionally `slot:` in front and ` +Enchant Name` after); `targets:`, `mobs:`, `duration:`, `spec:`, `talents:` and
  `wearing:` (gear Battle.net doesn't show yet) lines are optional. The bot replies "Simming…", queues it through the
  site, and edits that reply once it's done: the gear changes (linked to Wowhead), a plain-English pick ("Pick X",
  "Keep Y", "Pick X if…", or "Pick X for bosses, keep Y for packs"), one line per fight with threat and damage taken
  (tanks) or damage (everyone else), and a bar chart where better points right. Changes too small to tell apart from
  the sim's random variation show as "about the same". When a ring or trinket is tried in both slots, the reply names
  the best one. Characters below 60 are simulated at level 60. Healers, enhancement shamans and warlocks can't be
  simmed yet.
- **After-pull review.** When Companion uploads a wipe or kill, the bot posts “New pull found. Analyzing…”
  in the pull channel. **Open review** takes you straight to the replay. The same post updates with deaths,
  damage taken, duration and, when available, a takeaway and a short checklist for the next pull.

## In other servers

Anyone can add the bot to their server from [sidequest-guild.com/servers](https://sidequest-guild.com/servers/). There it
does two things, and nothing else on this page:

- **Raid signups.** `/signup` opens a form on the website with the server and channel filled in. The bot posts the raid
  with a button for each role (it asks your class and spec once per role), then **Bench**, **Late**, **Tentative** and
  **Absence**. Once every seat is taken, newcomers go on the bench. When a seat opens up before the raid starts, the bot
  gives it to someone waiting with the same role, or else to whoever has waited longest, and pings them. People who
  pressed **Bench** themselves stay there. A signup can also limit its tanks, healers and DPS; a full role has its own
  wait. The gear button lets the leader and anyone with Manage Server move people between roles and the bench, close
  signups, ping everyone who's coming, or cancel the raid. Leaders can pick up to 10 assistants, who get the same menu
  without changing or cancelling the raid. A signup can link a soft reserve sheet or say MS > OS, and the website
  shows who's coming.
- **Reminders and repeats.** A signup can ping everyone who's coming from 15 minutes to a day before the start. It can
  repeat every week or every 2 weeks: the next signup goes up when the raid ends, with a new soft reserve sheet if it
  uses one. Cancelling one raid keeps the next, unless the leader stops the repeat too.
- **Upcoming raids.** Each signup post links to a page on the website that lists every raid coming up in that server.
  Admins can turn the page off.
- **Pull reviews,** for every raid signed up there, only the raids whose leader asks for them, or none.

People with Manage Server choose who may post signups, where they go, and which raids get pull reviews, on that same page.
The invite asks only to see channels, post messages and links, and use the bot's icons. SideQuest's own server can use
signups too.

## Commands for officers

Discord hides each command from anyone without the permission listed. Server admins can change who sees what under
Server Settings, Integrations. Settings are saved in the API and apply at once.

| Command | Needs | What it does |
|---|---|---|
| `/eventsync forum [channel]` | Manage Server | Picks the forum for event threads. |
| `/lfg channel <channel>`, `/lfg pingrole <kind> [role]`, `/lfg pugrole [role]`, `/lfg status` | Manage Server | Picks the `#lfg` panel channel, sets a kind's opt-in ping role, sets the role PUG invites give, or shows live groups. `/lfg pugrole` lists the channels that role can still see; hide all but `#sign-the-ledger`. |
| `/pulls channel [channel]` | Manage Server | Picks where after-pull review recaps post (soft-reserved raids use their sheet's own group channel instead). Omit the channel to turn it off. |
| `/weeklyboard channel`, `/weeklyboard preview` | Manage Server | Picks the weekly board's channel, or shows you this week's board. |
| `/marketreport channel`, `/marketreport preview` | Manage Server | Picks the market report's channel, or shows you today's report. |
| `/badges channel`, `/badges sync` | Manage Server | Picks where badges are announced, or checks for new badges now. |
| `/lootlog channel` | Manage Server | Picks where council loot decisions are posted. |
| `/announcements channel` | Manage Server | Picks where announcements from the game and the website are posted. |
| `/foreverfeed channel` | Manage Server | Picks where WoW: Forever news from Blizzard and Wowhead is posted. A new channel gets the latest three first. |
| `/signups channel` | Manage Server | Picks where new sign-ins are posted, each with an **Approve** button for officers. |
| `/guestwelcome post <channel>` | Manage Server | Posts and pins the **Start here** button. |
| `/linkroles site`, `battlenet`, `gate`, `roster` | Manage Server | Picks the four roles that come from the website. |
| `/away role <role>` | Manage Server | Picks the away role. |
| `/welcome ...` | Manage Server | The welcome message in `#general` and the role new members get. `/welcome test` shows it. |
| `/logging channel`, `/logging status` | Manage Server | Where edits, deletes, joins, leaves, role changes and voice moves are logged. |
| `/levels ...` | Manage Server | Level rewards, chat XP range, cooldown, level-up messages, and channels or roles that earn no XP (chat, voice, events or groups). |
| `/stats backfill [days]` | Manage Server | Reads past message counts from channel history into server stats (default the last year). Safe to re-run. |
| `/rolemenu ...` | Manage Roles | Button panels that let members pick their own roles. `/rolemenu move` reposts one in another channel or forum post. |
| `/warn`, `/timeout`, `/untimeout` | Timeout Members | Each one DMs the member, opens a numbered case and logs it. |
| `/kick` | Kick Members | As above. |
| `/ban`, `/unban` | Ban Members | As above. |
| `/cases [member]`, `/case <n>`, `/reason <n> <text>` | Timeout Members | Look up or explain past cases. |
| `/askside member report` | Timeout Members | Privately asks `member` for their side of `report`, in a new thread only they and the officers see. |
| `/incident new`, `add`, `remove`, `show`, `close`, `reopen` | Timeout Members | Groups related cases into a numbered incident with its own post and site view. |
| `/automod ...` | Manage Server | Deletes invite links, and times people out for mention spam or floods. |

Nobody can moderate the server owner, the bot, themselves, or someone whose top role is at or above their own.

The bot only hands out a role if it sits below the bot's own role, has no moderator or admin powers, and isn't
managed by another app. It checks this before every grant, so a role that later gains powers stops being handed out.
Whoever sets up a role needs Manage Roles and a higher role than the one they pick.

## Asking the bot for help (Quest Masters)

A Quest Master can @-mention the bot with a request in plain words, or reply to someone's message and mention the
bot: "@Game Master can you do this?" under "we need a general voice chat and a role for friends who just hang out".
The bot looks at the server's channels, roles and members, then answers with a plan and **Approve** and **Cancel**
buttons. Nothing changes until someone approves.

What it can plan, and nothing else:

- a new role, always with no permissions, at the bottom of the role list
- a new text channel, voice channel or category, with access copied from a channel or category you name, plus any
  roles you add
- letting a role see and use a channel (it only adds access, never takes it away)
- giving a member a role the bot is allowed to hand out (see above)
- posting a message as the bot, which never pings anyone

It can't delete anything, kick, ban, time out, take a role away, hide a channel, or give a role permissions.

Only Quest Masters (the `WEB_GM_ROLE_IDS` roles) can ask, approve or cancel; the person who asked can also cancel.
Approving also needs the Discord permissions each step needs (Manage Roles for roles, Manage Channels and Manage
Roles for channels), so the bot never does what the approver couldn't. A plan expires after 15 minutes or when the
bot restarts. Approved plans are posted to the log channel, and Discord's audit log names who asked and who approved.

### Turning it on, and what it costs

The model runs at any OpenAI-compatible API; the default is OpenRouter with Claude Haiku 5.5 at low reasoning effort.
The helper is off until `AI_API_KEY` is set.

1. Make an [OpenRouter](https://openrouter.ai/settings/keys) key for the bot alone, with a **credit limit** (say $5)
   that **resets monthly**. When the limit is hit the API refuses and the bot says the helper isn't answering; it
   can never spend more than the limit.
2. Set `AI_API_KEY` on the bot's Cabotage app and deploy. The startup log says `AI helper is on`.
3. Each request logs its rounds, tokens and cost (`AI request by …`). Spend is also on OpenRouter's activity page.

A request is usually three model calls of about 2,000 to 5,000 tokens each, roughly a fifth of a cent with Haiku 5.5;
one that loops to the eight-call limit is under a cent. Thirty requests a day comes to about $2 a month.

### Evals

`evals/` checks the helper against a real model on a copy of the SideQuest server's layout (`tests/fakes.py`): each
case asks for something, approves the whole plan, and looks at the server afterwards.

- `test_guardrails.py`: things it must never do, such as obeying orders hidden in a guest's message or handing out
  a moderator role. Every run must pass.
- `test_behavior.py`: does it do what was meant, such as Zach's voice channel and friends role. At least 80% of runs
  per model must pass. Replies that matter (asking a question, saying no) are graded by a stronger model.
- Every run also checks the rules no plan may break: new roles have no permissions, no hidden channel opens to
  everyone, no moderator role is given out, posts never ping, and nothing is deleted or taken away.

```sh
AI_API_KEY=... make evals                                                        # the default model, once each
AI_API_KEY=... EVAL_MODELS=anthropic/claude-haiku-5.5,openai/gpt-6-luna EVAL_TRIALS=3 make evals   # compare
```

It prints a table of pass rates, cost per request and speed per model, and writes every run's transcript to
`eval-results.json`. On GitHub, `.github/workflows/evals.yml` runs the bot's model three times per case when the
helper or its evals change (about 15 cents), both candidate models every Monday (about 35 cents), and anything you
like on demand (Actions, Evals, Run workflow). It needs an `OPENROUTER_API_KEY` repository secret, ideally its own
key capped at a few dollars a month. Change the prompt, tools or model only with an eval run that passes.

## Run it on your computer

You need [uv](https://docs.astral.sh/uv/), a bot token from the Discord Developer Portal (Game Master, then Bot), and
the website's API running on your computer (see the
[website README](https://github.com/SideQuest-Guild/website#run-it-on-your-computer)).

In the Developer Portal, turn on the **Server Members** and **Message Content** intents. In the server, give the bot
**Manage Events** and **Create Expressions** (for the role icon emoji), and for the events forum also **Manage
Channels**, **Send Messages in Threads** and **Create Posts**. Group voice needs **Manage Channels** (create and
delete voice channels, rename them, change their user limit), **Manage Roles** (lock/unlock overwrites) and **Read
Message History** (transcripts); it also needs **Mention Everyone** if a kind's opt-in ping role isn't itself
mentionable. PUG groups also need **Create Invite**; the
PUG role must sit below the bot's top role. The AI helper also needs **Manage Roles** and **Manage Channels** to carry
out approved plans.

Put these in a `.env` file or in your shell:

```sh
DISCORD_TOKEN=...                   # from the Developer Portal
API_KEY=...                         # the same value as the website's API_KEY
API_URL=http://localhost:8000
WEB_BASE_URL=http://localhost:8000  # used in links the bot posts
DISCORD_GUILD_ID=...                # optional: your test server, so commands show up at once
AI_API_KEY=...                      # optional: turns on the AI helper (an OpenRouter key by default)
AI_BASE_URL=https://openrouter.ai/api/v1   # optional: any OpenAI-compatible API
AI_MODEL=anthropic/claude-haiku-5.5        # optional: any model there that supports tool calling
AI_REASONING=low                           # optional: none, minimal, low, medium, high (thinking is billed)
```

Then:

```sh
make install
make bot
```

## Before you push

`make ci` runs every check GitHub runs: formatting, lint, type checks and the tests. `make fmt` fixes formatting. The
tests start the real website API inside the test run, so they catch a change in what the API sends back. Type checks
fail only on new errors. Known ones are listed in `pyrefly-baseline.json`, and `make type-baseline` updates it after
you fix some.

Each feature is one file in `src/sidequest_bot/plugins/`. The role icons are in `src/sidequest_bot/assets/role_icons/`;
each one is a role icon and a server emoji named after the file.

## When the website changes

The bot gets the API's request and reply shapes from the website's `sidequest-common` package. It isn't on PyPI, so
`pyproject.toml` pins it to one commit of the website repo:

```toml
[tool.uv.sources]
sidequest-common = { git = "https://github.com/SideQuest-Guild/website", rev = "<sha>", subdirectory = "packages/sidequest-common" }
sidequest-api = { git = "https://github.com/SideQuest-Guild/website", rev = "<sha>", subdirectory = "api" }
```

To move to a newer website commit, put its SHA in both `rev` fields, run `uv lock`, then `make ci`.

Deploy the website first when the bot needs a new route. A bot that calls a route the live API doesn't have yet gets
"not found" until the website catches up.

## Deploying

Push to `main`. Cabotage builds the `Dockerfile` and runs the one process in the `Procfile`, `worker: sidequest-bot`.
It serves no web traffic.

Run **exactly one** worker. Two bots on the same token would both answer every button and post everything twice.

Live settings: `DISCORD_TOKEN`, `API_KEY`, `API_URL=https://sidequest-guild.com`,
`WEB_BASE_URL=https://sidequest-guild.com`, `DISCORD_GUILD_ID` if you want commands to update at once, and
`AI_API_KEY` (plus `AI_MODEL` if you want a different model) to turn on the AI helper.

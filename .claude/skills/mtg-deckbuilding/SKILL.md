---
name: mtg-deckbuilding
description: Build, tune, or shop for a Magic: The Gathering Commander deck on the mtgtracker site -- designing a list around a commander, proposing swaps, checking a list against deckbuilding fundamentals (ratios, mana, curve, defense), pricing and budgeting, comparing a store cart, and applying changes to a deck on the site as a new version. Use whenever the user asks to make, improve, cut, upgrade, price, or buy for a deck.
---

# Commander deckbuilding on mtgtracker

Work from the deck's own context, keep to the user's rules, verify with data
instead of memory, and change the live deck only through the site's JSON API,
dry run first.

## Setup

**Running the scripts.** Each script prints its usage with `--help`.
- **Downloaded copy:** run from this skill's folder as `python3 scripts/<name>.py`. It needs Python 3.10+ and one package, `httpx`. `scripts/mtgtracker/` holds the few tracker modules the scripts import.
  - Install it once with `python3 -m pip install -r requirements.txt` (the file sits beside this one). Use the same `python3` you run the scripts with.
  - `ModuleNotFoundError: No module named 'httpx'` means that step was skipped or went to another Python. If the system Python refuses the install ("externally-managed-environment"), make a virtual environment first: `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`, then run the scripts with `.venv/bin/python`.
- **Inside the mtgtracker repo:** run from the repo root as `.venv/bin/python .claude/skills/mtg-deckbuilding/scripts/<name>.py`.

**Token.** The scripts find the site and a token in the environment, or else in a `.env` file. They look for that file in this skill's folder first, then at the repo root. "Download the skill with this token" on the profile page puts it there already; a token downloaded alone gets saved there by hand.
- `MTG_BASE_URL`: the site's address.
- `CF_ACCESS_CLIENT_ID` and `CF_ACCESS_CLIENT_SECRET`: the token, which the scripts send as Cloudflare Access headers.
- `MTG_ACT_FOR`: the user you act for.

Never put these on a command line, print them, or paste them into chat.

**Keeping a downloaded copy current.** `python3 scripts/update.py` compares this copy with the site's current skill and says what differs, and which of those files hold the person's own edits. Run it when a script or an API field described here seems to be missing. (In the mtgtracker repo, `git pull` instead.)
- `python3 scripts/update.py --apply` merges the site's version into this copy with git, on this machine. It keeps the site's versions on a local `upstream` branch and the person's copy on their own branch. Files they never changed are replaced, and their edits are merged.
- **Nothing is uploaded.** The site only hands out its skill; edits made here stay here.
- **Conflicts** (exit status 3): the listed files have `<<<<<<<` / `=======` / `>>>>>>> upstream` markers where the person's edit and the site's change touch the same lines. Show the person each conflict and ask which side they want, or how to combine them. Don't choose for them. Then edit the files, and run `git add -A && git commit --no-edit` in the skill folder. `git merge --abort` puts everything back.
- A folder that is already the person's own git repository keeps its history and branches: `upstream` is added beside them and merged into the branch they are on. A folder inside a larger repository of theirs (a whole `~/.claude` in git) gets no commits: unedited files are replaced and the edited ones are listed for them.
- The first update of a copy has no record of the version it started from, so for each file the person edited the script asks the site for that file's past versions and takes the closest as the starting point. A file rewritten beyond recognition comes up as a conflict.
- It never reads, commits or changes the `.env` or the Scryfall cache. Without git it replaces only unedited files and lists the rest.
- A copy too old to have `update.py`: download `/api/v1/skill.zip` with the token's two headers, unpack it somewhere else, and run that copy's `scripts/update.py --apply --dir PATH_TO_THE_OLD_COPY`.

**Output.** Every script prints text for reading. `decks.py`, `analyze.py`, `check_list.py`, `search.py`, `prices.py`, `value.py`, `who_owns.py` and `tags.py` also take `--json` for one JSON document instead, when you want to pick fields out. Scripts that read a list or names take `-` for stdin, so they pipe: `decks.py 11 --export decklist | check_list.py -`.

**Who you act for.** A token from someone's profile page acts for that person only. Their decks and collection are theirs to change. Friends' decks and copies are read-only views, as they are on the site, and anything aimed at someone else is refused (403).

Check the setup with `python3 scripts/decks.py`, which lists the user's decks with their ids. If it fails:
- **401, or a sign-in page:** the token is wrong or was revoked. The person makes a new one on their profile page.
- **`config`:** `MTG_BASE_URL` isn't set.

## 0. Load the context first

**A typical first look at a deck** is one command, `python3 scripts/analyze.py DECK_ID`. It prints the version and counts, the notes, the commander's exact text, the fundamentals check, the tags and what is still to buy. It only reads. It is the same as these, run one after the other:

```
python3 scripts/decks.py                                      # your decks and their ids
python3 scripts/decks.py DECK_ID                              # version, counts, queue, notes
python3 scripts/cards.py "COMMANDER NAME"                     # the commander's exact text
python3 scripts/decks.py DECK_ID --export decklist | python3 scripts/check_list.py -
python3 scripts/decks.py DECK_ID --export shopping | python3 scripts/prices.py --cap 5 -
```

Read the notes before anything else in that report, then go on from step 1. The steps below say what each part is for.

1. **Read the deck's notes.** Run `python3 scripts/decks.py DECK_ID`, which prints the counts, queued changes and the notes. The notes hold the plan, the user's rules and past decisions. They're private to the deck's owner.
   - Typical rules: a budget cap per card, "don't borrow from friends", "keep my precons intact", play-style likes and dislikes.
   - Honor them without re-asking. If the notes are empty, ask once about budget, play style and borrowing, then write the answers down (step 6).
2. **Get the current list.**
   - `decks.py DECK_ID --export decklist` prints the list as text. Use `--export shopping` for what's still to buy, and `--export borrow-<friend id>` for a friend's borrow list.
   - For every card with its `lot_id`, printing, where it sits, the wanted cards and the Modify queue, call `_api.get(f"/decks/{id}")` (`GET /api/v1/decks/<id>`).
3. **For ownership questions, run `scripts/who_owns.py`.** It asks the site who owns each card and where.

## 1. Start from the commander

- **Read the exact oracle text** of both faces with `scripts/cards.py NAME`, not from memory. For a double-faced card, use `cards.py --set SET --number N`.
- **Name the engine in one sentence.** For example: "make opponents draw, then cast discounted X spells at instant speed."
- **List the rules gotchas.** Typical ones:
  - A double-faced commander that leaves the battlefield comes back front face up, so blink and bounce reset a transform.
  - Commander tax goes up by {2} for each recast from the command zone.
  - Cost reducers only reduce generic mana, which includes X.
  - "Destroy all other creatures" hits your own commander.
- **Color identity covers both faces** and every mana symbol in the rules text.

## 2. Fundamentals checklist (a 99-card list plus the commander)

Use these as guardrails, not as laws. A strong theme can bend them, so say so when it does.

| Slot | Typical | Notes |
|---|---|---|
| Lands | 35–38 | 33–34 with a low curve and 10+ ramp. Count colorless utility lands against your colored needs. |
| Ramp | 10+ | Prefer 2-mana rocks and land ramp. Count catch-up ramp only if opponents usually lead on lands. |
| Card draw / advantage | 10+ | Engines over one-shots. |
| Targeted interaction | 8–10 | Removal plus counterspells, with instant speed preferred. Include some artifact/enchantment answers. |
| Board wipes | 2–4 | Essential if the deck helps opponents (group hug) or plays defensively. |
| Commander protection | 2–4 | Hexproof, indestructible, phasing, or blink if a zone change is fine. |
| Win conditions | 3–5 named | Say how each one actually ends the game. |
| Graveyard hate | 1–3 | Especially if opponents discard, wheel or reanimate. |
| Defense | — | Blockers that can stop fliers, pillowfort, fog, or wipes. Check fliers specifically. |

- **Curve:** average nonland mana value around 3 or less, and most of the deck at 4 or less.
- **Redundancy:** the deck's critical effect, the one that makes the engine run, needs 3 or more sources.
- **Colors:** count colored pips per color and set the basics ratio to match. Each fetch or tutor effect, like Plains fetchers, raises the share of that basic. Watch for tapped lands in a deck that wants to act at instant speed.
- **Hand size:** decks that draw a lot need a way to keep extra cards, like Reliquary Tower, Thought Vessel or Spellbook.
- **Synergy without a pile:** cut cards that only work with one other card unless that pair is the point of the deck.
- **Table fit:** match the user's taste. Avoid stax and locks if they want a fun or casual deck, and say when a card is likely to feel unfun. Wizards' Commander brackets and its "Game Changers" list are a useful shared vocabulary for power level (`cards.py` shows Game Changer status).

Run `scripts/check_list.py` on any candidate list. It checks the count, singleton rule, color identity and legality, and gives an approximate count for each slot. Then reason about the gaps it reports. Its categories are heuristic and read from rules text, so confirm a borderline card by hand.

**Tag the cards with their slot.** A deck on the site has tags per card (`tags` on every entry of `GET /api/v1/decks/<id>`), and its page groups and filters by them. Whenever you work out which cards are the deck's ramp, card advantage, targeted disruption, mass disruption and so on, save that breakdown as tags so the user sees it on the deck page:
- `scripts/tags.py DECK_ID --from-check --plan` shows the tags `check_list.py`'s slots would set: `ramp`, `card advantage`, `targeted disruption`, `mass disruption`, `protection`, `graveyard hate`, `no max hand size`. Without `--plan` it sets them. It only touches those tags.
- Correct what the heuristic got wrong, and add the deck's own roles (`win condition`, `engine`, `sac outlet`), with a file: `scripts/tags.py DECK_ID FILE.json`, where the file is `{"Sol Ring": ["ramp"], "Skullclamp": ["card advantage", "engine"]}`. A card's tags are replaced by the ones given, and `[]` clears them.
- Use the same few tag names across a person's decks. A tag is lowercase, at most 32 characters, and a card takes at most 8.
- Tags are labels, not part of the list: setting them records no version, needs no cut, and works while the Modify page has a queue. `scripts/tags.py DECK_ID` lists them. The site never tags a card by itself.

## 3. Finding cards

- **Search with `scripts/search.py`**, using Scryfall syntax (https://scryfall.com/docs/syntax).
  - Example: `python3 scripts/search.py 'id<=wu legal:commander game:paper o:"until your next turn"'`.
  - The default `--order edhrec` puts well-known cards first.
  - `--max-usd 5` applies a budget cap.
  - A theme usually takes a few searches from different angles, such as the exact phrase, related wordings and the payoffs. Go past the first page when a theme is rich.
- **Respect Scryfall's rate limits** (https://scryfall.com/docs/api/rate-limits): 2 requests a second for search, named, random and collection, and 10 a second for everything else. A 429 locks you out for 30 seconds, and continuing after it risks a ban.
  - The scripts pace every request and stop during a cooldown. Prefer them to your own code. If you must write some, send each request through `scryfall._send` with `scryfall.USER_AGENT`, and never loop on raw `httpx` against `api.scryfall.com`.
  - `cards.py` and `check_list.py` answer known cards from a local cache and fetch the rest in one batch.
  - Prices come from the daily bulk file (`prices.py` downloads it at most once a day), so pricing 100 cards makes no API calls.
  - On "Scryfall asked us to slow down", wait the time it gives before trying again.
- **Check ownership before recommending a purchase.** Run `scripts/who_owns.py <names...>` to see the user's copies and friends' copies, and which deck holds each.
  - A friend's loose copies can be borrowed, unless the notes say otherwise.
  - A copy in another of the user's decks would have to *move*. Say so.

## 4. Budget and shopping

- **Price with `scripts/prices.py`.** It reports the cheapest paper USD printing and flags anything over the budget cap from the notes. `decks.py DECK_ID --export shopping | python3 scripts/prices.py --cap 5 -` prices what's still to buy.
  - Store prices often run 50–100% above market. When you compare a cart, show store price against market price.
- **Apply the user's exceptions explicitly**, for example "over $5 only if it's about the deck's theme". Name each over-cap card and the reason it qualifies.
- **For a store cart:** diff it against the intended list. Report missing cards, extra cards, cards the user already owns elsewhere, out-of-stock lines and markups. The total must reach exactly 100 including basics and borrowed cards.
- **Cheaper routes:** TCGplayer Mass Entry plus cart Optimize is cheapest, Card Kingdom is a single seller, or split the order and buy the big-markup cards online. Ask the local store for a whole-deck discount. Proxy-test cards before buying expensive ones.
- **After the user buys,** record the purchase so the cards become owned lots with their cost.
  - The call is `POST /api/v1/purchases` with `{vendor, date, tax_cents, shipping_cents, total_cents, cart}`. The cart is the store CSV, the checkout text or a `2 Name, $1.25` list.
  - Run it with `?dry_run=1` first and read the reconciliation, any `cards_not_found` names. A line with `needs_printing_because` is still recorded: it just has no printing chosen and shows its card's default printing, which is fine. Then post it for real.
  - It only adds cards to the collection and never changes a deck. `wanted_by` says which decks want them; putting them in a deck is a separate step.
  - **Printings are optional.** A card with no printing chosen shows its default printing everywhere, and nothing needs doing about it: `needs_printing: true` in a deck, purchase or assembly response only means "none chosen" (`default_printing` says which one is shown). Don't treat it as a to-do and don't raise it with the user. Choose printings only when the user asks for it.
  - To choose or change the printing of any owned card (from a purchase, an import or a precon), dry-run, then call `POST /api/v1/printings` with `{pins: [{lot_id, set, collector_number, finish?}], defaults: [lot_id, ...]}`. `pins` replace whatever printing the lot had; `defaults` put lots back on the default printing. The lot ids come from `GET /api/v1/collection`, `GET /api/v1/decks/<id>` or `GET /api/v1/purchases/<id>`.
  - For a whole purchase there is also `POST /api/v1/purchases/<id>/printings` (dry-run first).
    - `cart`: the store's list again, with sets. Each line pins its card's copies that have no printing chosen when the set has one printing of it.
    - `pins`: `[{lot_id, set, collector_number, finish?}]` for the ones a set can't settle, like two Sol Rings in one set. The lot ids come from `GET /api/v1/purchases/<id>`. To correct a printing that's already set, add `replace: true`. For a precon, take the printings from its published decklist.
  - An undo is `DELETE /api/v1/purchases/<id>` and needs a confirm.
- **Costs and prices of owned cards.** Each owned copy (lot) can have a cost basis (`cost_cents`, what it cost) and a recorded price (`price_cents`, what it sold for, with `price_as_of`, the day it was seen, and `price_source`). `GET /api/v1/decks/<id>` and `GET /api/v1/collection` give them per lot, with `gain_cents` and a `value` total, on the user's own cards only. The deck page and `/values` show them.
  - **The site never looks a price up.** You or the user find it, and you record it with its real date and source. Only do this when the user asks for it.
  - `POST /api/v1/lots/prices` with `{as_of, source, updates: [{lot_id, price_cents}]}` records many (a row may carry its own `as_of` and `source`). Always send `as_of`, the day in the user's time zone: the default is the server's day, which is UTC. `source` defaults to "Card Kingdom".
  - **Recording prices efficiently: `scripts/value.py`.** One command prices every owned copy by its own printing and finish. Never loop lot by lot, and never call Scryfall per card.

    ```
    python3 scripts/value.py DECK_ID                 # look first: writes nothing
    python3 scripts/value.py DECK_ID --record        # one dry run, then one bulk write
    python3 scripts/value.py --collection --record   # everything the user owns
    ```
    - Prices come from Scryfall's daily file, downloaded at most once a day and shared with `prices.py`. They are TCGplayer market prices, and the script records them as `TCGplayer`, as of today on this machine (`--as-of` for another day).
    - A copy with no printing chosen gets the cheapest paper printing in its finish, marked `cheapest`: tell the user it may be low. `NO PRICE` means Scryfall has none for that printing and finish. Leave it, and don't borrow another finish's.
    - A price from another source stays unless `--replace-other-sources` (a pasted Card Kingdom list doesn't replace TCGplayer prices either): ask first. Unchanged prices are skipped and keep their old date; `--redate` confirms them as of today.
    - `prices.py` is for cards to buy: the cheapest nonfoil printing by name. Don't record its numbers on owned copies.
  - **Card Kingdom prices come only from the user:** a cart, an order or a list they paste. Don't scrape the store's site or use its price-list API: its terms forbid extraction tools. Turn what they pasted into lines of `name[, set/number][, finish], price` (the price of one copy, no quantities) and record them together:

    ```
    python3 scripts/value.py DECK_ID --from FILE --source "Card Kingdom" --as-of 2026-12-22 --record
    ```
    - `--from -` reads stdin, and `--collection` matches against everything they own. For example: `Sai, Master Thopterist, m19/69, foil, 4.99`.
    - `--as-of` is the day the user saw the prices. Ask if they didn't say.
    - Lines that fit no copy, or could mean several printings or finishes, are listed, and then nothing is recorded. Fix them, or pass `--skip-unmatched` to record the rest.
  - **Name the source truthfully**, always: where the number really came from.
  - A price is for that lot's printing and finish (a lot with no printing chosen: the card in its finish). Choosing another printing or finish clears it. Don't put a nonfoil price on a foil.
  - `POST /api/v1/lots/costs` with `{updates: [{lot_id, cost_cents}]}` sets cost bases. `PATCH /api/v1/lots/<lot_id>` with `{cost_cents?, price_cents?, price_as_of?, price_source?}` changes one lot. `null` clears a number; `0` is a real one (a gift).
  - `POST /api/v1/lots/costs/from-prices` with exactly one of `{deck_id}`, `{import_id}`, `{purchase_id}` makes the recorded prices the cost basis. It fills only cards without one, unless `overwrite: true`: that replaces what the user really paid, so ask first.
  - All of them are all or nothing. Dry-run (`?dry_run=1`) and show the user before posting for real.
- **After recording a purchase, assemble the deck.**
  - `GET /api/v1/decks/<id>/assembly` is the plan:
    - `fill`: a wanted card you now own a free copy of.
    - `swap` and `equip`.
    - `pull`: takes a card out of another deck.
    - `borrow` and `acquire`.
  - Dry-run `POST /api/v1/decks/<id>/assembly?dry_run=1` with `{"line_ids": [...]}` for the fills, swaps and equips (the lines with `default_selected`). Show the user the counts and the pull list, then post it for real. It records one version only if cards were filled or swapped.
  - **Pulls need the user's OK.** A pull empties a slot in another deck, so show which deck it comes from and dry-run `POST .../assembly/pulls`. Only after they agree, repeat it with `?confirm=TOKEN` and the same body.
  - If the plan has changed (409 `stale_plan`), fetch it again and show it again.
- **Shopping list format:** `N Name` per line, front face names only. That's the same as the site's shopping export.

## 5. Proposing and applying changes

1. **Post proposals to the deck's Suggestions page** (`/decks/<id>/suggestions` on the site) with `scripts/suggest.py DECK_ID FILE.json`. Also give a short table in chat: Add | price | Replaces | why. Each change should fix a named gap or improve the engine. Keep the count at exactly 100.
   - First run `suggest.py DECK_ID --list`. Never re-suggest a dismissed card (the server skips them anyway), and treat dismissals as rejected cuts for the notes.
   - Give each batch a short `theme` ("Low-cost creatures") so the user can compare a batch together, and a one or two sentence `reason` per card. When it replaces a card, add `replaces_reason`: one sentence on why that card is the one to cut. Several options for the same `replaces` show side by side. Write each reason from the card's real text (`cards.py`): a wrong number in a reason is worse than none.
   - Scryfall must know the card (unreleased spoilers are refused with `cards_not_found`).
   - The user accepts on the page, which queues the change on the Modify page, and applies it there. While anything is queued, `apply_list.py` gets `pending_changes`, so don't also apply the same swaps through the API.
   - The user can also **swipe through them** at `/decks/<id>/suggestions/review`: like or pass, with an optional note. `--list` shows `+`/`-` and the note. A pass is a dismissal. Read every note as feedback, and put lasting preferences into the deck notes.
   - **For a new deck, use the candidate pool.**
     1. Create the deck with only its commander: `POST /api/v1/decks` (`?dry_run=1` first) with `{"name": "Veyran", "decklist": "Commander\n1 Veyran, Voice of Duality"}`. The commander goes in the decklist text, under a `Commander` line; there is no `commander` field.
     2. Post every plausible card as themed suggestions with no `replaces`; more than 100 is fine. Cover reveal targets, engine, ramp, draw, removal, protection, lands and over-budget upgrades. Skip basics.
     3. Once the user has swiped, build the 100 from the liked cards, and fill the gaps, asking about any pass that leaves a hole.
     4. Apply it with `apply_list.py --target`, which allows adds without cuts for this. To trim a deck that is over 100, add `--shrink` (cuts without adds). Liked cards that reach the list show as `on_list`.
2. **When the user agrees, change the live deck through the API.** Use `scripts/apply_list.py DECK_ID --target LIST`:
   - It diffs the deck against the target list (or takes explicit `--pairs`), then posts one request to `POST /api/v1/decks/<id>/changes` with `expect_version`. Each add is queued as a planned ("to acquire") change, paired with a cut, and everything is applied as **one version** with a note, all or nothing.
   - **It dry-runs first and prints the plan and the diff** (`?dry_run=1` runs the real code and rolls back, leaving no trace). Run it with `--plan` to stop there, show the swaps to the user, and apply only after they agree.
   - The server refuses with `version_conflict` if someone changed the deck since it was read, and with `pending_changes` if the Modify page has a half-built queue. Re-read and tell the user; never clear their queue.
   - Every real change also gets an automatic restore point and a write-log entry, attributed to you in the person's recent activity.
3. **Watch what applying does.** Adding a card the user owns that sits in another deck *moves* it into this deck, and the other deck shows it as away.
   - `apply_list.py` always adds cards by name as planned (to acquire), so nothing moves. To move an owned copy, add it by `lot_id` through `--pairs` (`{"adds": [{"lot_id": 12}], "cuts": ["Island"]}`), and only when the user wants that card moved.
   - Cutting removes only this deck's entry, so it never touches the other deck.
4. **Verify after applying.** `apply_list.py` re-reads the deck and prints `deck now matches the target: True`. Also check with `decks.py` that the version went up by one and other decks' counts are unchanged.
5. **Risky actions need the user's OK.** A call the API marks risky (for example deleting a collection import, `DELETE /api/v1/imports/<id>`) answers `409 confirm_required` with a **preview and a confirm token**. Show the preview to the user, and only after they agree repeat the call with `confirm=<token>`. The client raises `ConfirmRequired` and never confirms by itself. `?dry_run=1` shows the preview without a token.
6. **Change the site only through its API.** Never edit its database or code as part of deckbuilding.

## 6. Write it down

After any decision, update the deck notes, keeping what's already there. Use `decks.py DECK_ID --set-notes FILE` (or `-` for stdin), or the form on the deck page. Record:
- the plan, in one or two lines
- the user's rules and their exceptions
- key rules interactions
- cuts the user rejected, or cards they want kept, so you don't suggest them again
- shopping status: what's bought and what's still needed

Keep the notes short and current. Edit stale lines rather than appending forever.

## 7. Playtesting

The user can play a deck on the site's Play page, against AIs or friends, and every finished game keeps a replay. Read the games before proposing changes to a deck that has some.

```
python3 scripts/replay.py --deck DECK_ID     # that deck's games and their ids, newest first
python3 scripts/replay.py GAME_ID            # one game: turns, commander, damage, hand
python3 scripts/replay.py GAME_ID --log 12-15 --type STACK_ADD,STACK_RESOLVE,DAMAGE,LIFE   # those table turns, in order
python3 scripts/replay.py GAME_ID --board 12 # as table turn 12 began: life, libraries, permanents, the user's hand and exile
```

- **Turns:** the site's turn number counts everyone's turns. The report counts the user's own, and gives the table's beside it. Talk about their own turns.
- **What to look for:**
  - The turn the commander first came down, and what it did before it was removed. If it keeps dying to the same kind of thing, that is a protection or timing gap.
  - Turns with nothing played, and whether that was lands, colors or cards that cost too much.
  - Cards that waited in hand for several turns. Read each one's text (`cards.py`) before blaming it: a counterspell waits on purpose.
  - The turn the damage started, against the clock you expected (step 8).
- **What it can't tell you:** why a card waited, or life lost without damage (a drain): compare the life totals. An "x3" on a spell includes its copies. Ask the user what they were thinking before calling a play a mistake.
- **AIs aren't people.** They block, attack and use removal differently, so a win against them says the deck runs, not how strong it is.
- Write what a game showed in the deck notes in a line or two, with the game's id.
- From a script, `GET /api/v1/games[?deck_id=]` is the list, and `replay.load(GAME_ID)` one game ("Asking your own questions" below).
- A finished game's replay never changes, so it is downloaded once and kept in the skill's `.scryfall_cache/replays/`. `--fresh` downloads it again, and `--clear-cache [GAME_ID]` forgets it. Other games aren't kept.

### Reviewing one game

Start with the report, then answer these from `--log` and `--board`. Leave out what the game has nothing on.

1. **Which list was it?** `GET /api/v1/decks/DECK_ID/efficiency?games=1` has the `version` of each game it counted under `game_facts`, and `GET /api/v1/decks/DECK_ID/versions/N` that list. For a game it left out, compare `started_at` with the versions' `created_at`. For the latest version's new cards: what each one did, and which were never drawn (those say nothing yet).
2. **Milestones, in the user's own turns:** commander cast, its first activation (`STACK_ADD`, "activated"), the first payoff, the first damage, and when each player went out (`--type LIFE`, or `out` on the next `--board`).
3. **The winning turn, step by step:** what was in play before it (`--board`), what was cast and in which order, and the two or three cards it wouldn't have worked without.
4. **Commander removed:** by what, and how many own turns until it was back and doing its job.
5. **Whose damage won it?** In the log, `DAMAGE` ends with whose source it was. Say how much of it was opponents hitting each other.
6. **Exile and suspend decks:** for each card, the own turn it was locked away, the own turn it came out, and the activations between. The log has neither most moves to exile nor counters: use `moves` and `counters` below.

Traps:

- Table turns aren't own turns. `--log` and `--board` take table turns and print both.
- A card can be cast from exile or the graveyard: "never cast from hand" isn't "never used".
- A card left in exile may have been declined on purpose. Ask.
- Say when a judgement is hindsight: the user didn't know the next draw or what the opponents held.

### Asking your own questions

For anything the report, `--log` and `--board` don't answer, use `replay.load` from Python. Don't merge the replay's messages yourself. Run this with `scripts/` on `sys.path`:

```python
import replay
g = replay.load("GAME_ID")       # your own seat; load(id, seat=1) for another, fresh=True to download again

# When was each card locked away, when did it come back, and how many commander activations were between?
used = g.log(type="STACK_ADD", contains=f"{g.me} activated Alaundo the Seer")
for card in {m.card.id: m.card for m in g.moves() if m.to_zone == "exile" and m.card.owner == g.me}.values():
    away = None
    for m in g.moves(card.id):
        if m.to_zone == "exile":
            away = m
        elif m.from_zone == "exile" and away:
            print(card, "|", away.when, "->", m.when, "|", sum(away.ms < u.ms <= m.ms for u in used))
            away = None
    if away:
        print(card, "|", away.when, "-> still there")
for c in g.counters("Sphinx of the Second Sun"):
    print(c.when, c.zone, c.counters)      # my turn 5 (table turn 17), MAIN1 exile {'time': 8}

# What did I have at the end of each of my own turns?
for turn in range(1, 10):
    if states := g.states(my_turn=turn):
        me = states[-1].me
        print(turn, me.life, me.library, len(me.lands), [f"{c} {c.power}/{c.toughness}" for c in me.creatures])

# What did the others do between my turns 7 and 8?
for e in g.log(my_round=7, type=["STACK_ADD", "DAMAGE"]):
    if not e.is_my_turn:
        print(e)
```

- The first example counts activations as they are announced. One made while the card's last trigger was still waiting counts too, so the number can be higher than the counters it had. Cards exiled in other ways (hideaway) are in the list as well.
- **`g`** has `id`, `me` (your name), `status`, `winner`, and four questions. Each returns a list in the order things happened:
  - `g.states()`: the table after every message, hundreds a turn, so take `[0]` or `[-1]`. A state has `me`, `opponents`, `players` and `stack` (texts, the top first).
  - `g.moves(card)`: each zone change, with `card`, `from_zone` and `to_zone`. `card` is a name (every copy) or one card's `id`; without it, every card.
  - `g.counters(card)`: each time a card's counters changed, with `card`, `zone` and `counters` as they were after it.
  - `g.log(type=, contains=)`: the log, with `type`, `message` and `by` (who controlled the source of `DAMAGE` or `MANA`).
- **Two turn numbers, on every result.** `table_turn` counts everyone's turns, as the site does. `my_turn` counts the user's own, and stays 9 through the others' turns until their 10th begins, so check `is_my_turn`, or print `when`: "my turn 9 (table turn 33)" or "after my turn 9 (table turn 34)". Also `phase` (`UPKEEP`, `MAIN1`, `COMBAT_DAMAGE`...) and `ms` since the game began.
- **Filters**, the same on all four, each a value or a list or range: `my_turn=9` is only the user's own 9th turn, `my_round=9` that turn and the others' after it, `table_turn=33`, `phase="MAIN1"`.
- **Undone plays are left out**, as in the report. `undone=True` adds them, marked `.undone`.
- **A player** has `name`, `life`, `out`, `poison`, `counters`, `library` (a number: its cards aren't in the replay) and lists of cards: `hand`, `battlefield` (what they control), `graveyard`, `exile`, `command` (what they own, whoever exiled it), and `creatures` and `lands` from the battlefield.
- **A card** has `id`, `name`, `types`, `type_line`, `mana_cost`, `mana_value`, `text`, `power`, `toughness`, `loyalty`, `keywords`, `counters`, `zone`, `owner`, `controller`, `tapped`, `sick` (summoning sick), `phased_out`, `token`, `commander`, `attached_to` and `exiled_with` (card ids).
- **What can be missing:**
  - A card with `hidden` was seen only from the back: `name` is "a hidden card" or "a face-down card", and it has no text, cost or mana value. Never guess at one.
  - `power`, `toughness` and `loyalty` are `None` on a card without them. `mana_value` is `None` when the card shows no cost (a back face), and counts X as 0.
  - `keywords` is only the ones the table marks (flying, trample, haste...), on creatures in play. Read `text` for the rest.
  - `from_zone` or `to_zone` is `None` where the replay shows no zone: a draw is `None -> hand`, a shuffle `-> None`, a token `None -> battlefield` and back to `None`.
  - When a player goes out, all their cards move to `None` at once. The same happens to yours if you lose.
  - Two messages can have several things between them. A card that left and came back in between (a blink) shows no move.
- **Log types:** `TURN`, `PHASE`, `MULLIGAN`, `LAND`, `MANA`, `STACK_ADD` (cast, activated or triggered), `STACK_RESOLVE`, `COMBAT`, `DAMAGE`, `LIFE`, `DISCARD`, `ZONE_CHANGE` (only from the battlefield to the graveyard or exile), `EFFECT_REPLACED`, `INFORMATION`, `PLAYER_CONTROL`, `GAME_OUTCOME` and `MATCH_RESULTS` (both only at the very end; the "Turn N" there is half the table's number). Draws and counters aren't logged.
- A downloaded file: `replay.Game(replay.read(open(FILE, "rb").read()))`.

### When the user wants to hear about finished games

Only when they ask for it ("tell me when my game ends", "review my games as I play"), run this **as a background command**. It waits without output, so it costs nothing until it exits, and its exit is the news:

```
python3 scripts/wait_game.py --deck DECK_ID    # or without --deck: any of their games
```

- **Exit 0:** one line per finished game. Review each one with `replay.py GAME_ID`, add what it showed to the deck notes, tell the user, and start it again with `--since` and the last id it printed, so a game that ended meanwhile isn't missed.
- **A game marked `ended` or `abandoned`** has no result: say so, and don't count it. `(no replay)` means there is nothing to review.
- **Any other exit** has one line saying why. 5 means no game ended in time (`--timeout HOURS`, 12 by default): start it again with the `--since` it names if the user still wants it. After 3 (the site refused the token, deck or game id) or 4 (the site is down), tell the user instead of starting it again.
- Never poll the site yourself, and never run two at once.

### Reading how a deck has played

When you tune a deck that has several finished games, count over all of them:

```
python3 scripts/efficiency.py DECK_ID                # commander, mana, slots, what to look at first
python3 scripts/efficiency.py DECK_ID --slot ramp    # every card of one slot
python3 scripts/efficiency.py DECK_ID --card "Name"  # everything counted for one card
```

- **Read the commander, mana and slot lines first, single cards last.** A singleton turns up in about one game in five, so after 20 games most cards have been seen four or five times. That is an anecdote to check in a replay, not a rate. Tag the deck first (`tags.py`) if it has no tags: the slots come from them.
- **Two kinds of games.** Newer ones record hands, draws, mana and what became of each spell; for older ones the script reads what was in hand from the replay, and the rest stays unknown. The report says how many of each it has. Lines that start "in the N game(s) that record it" cover only those N: never divide them by all the games.
- **Quote counts:** "stuck in 5 of 7 sightings, the rest of the slot 6 of 44", never "a 71% dead card". "Stuck" is three or more of the user's own turns ending with the card in hand and enough lands for it, whatever their colors.
- **A flag means "open the replays".** It takes 8 sightings and a rate clearly worse than the rest of the slot, and with 60 cards one or two still show up by luck. No flag is the normal answer.
- **Good reasons to look at a cut:** a card often stuck next to its slot, when the replays show why; a slot that arrives too late; mana trouble across the whole deck.
- **Never conclude from this:**
  - that a card is bad because it was never drawn or has few sightings
  - that a card wins or loses games: the win rates are shown with their counts, and at this size the gaps are mostly luck
  - that a wipe, a counterspell or an X spell held in hand is dead
  - that a card with no recorded impact does nothing: static effects aren't recorded, cards drawn and life drained only in newer games, and null means "not recorded", not zero
  - that lands which "paid for no spell" were wasted: what abilities cost isn't recorded, and holding up an answer looks the same
  - that a spell aimed at an opponent's card failed when it removed nothing: an aura or a tap effect isn't meant to, and a creature that shrank to death shows no cause
  - that results against bots carry over to people: the two are separate reports, never added together
- **Before proposing a cut,** open one or two of the games with `replay.py`, read the card's text, and check the deck notes: a card the user wants kept stays. The deck's plan and the card's text outrank these numbers.
- **Propose cuts from this only on the deck's Suggestions page** (`suggest.py`, step 5), with the counts in `replaces_reason`. Never apply one because of these numbers without the user accepting it there.

## 8. Before calling a list done

Habits that help, not rules. The user's notes come first.

- **Work out the clock.** Say how the deck wins from a normal draw: how much damage, or how many spells or triggers, it takes to finish one opponent and then the table, and on which of its own turns. 40 life each, or 21 from one commander. If you can't get to a number, the list is probably short of win conditions.
- **Look for combos among the cards they liked.** Read the liked cards' texts together, not one at a time: untap with mana, death with recursion, copy with enter triggers. Tell the user about each one, including an infinite one they may not want at their table.
- **Compare with EDHREC.** Always offer this before calling a list done.
  - Do the Scryfall part first: `search.py` lists cards by EDHREC rank by default, so a search on the deck's colors and theme shows the popular ones that are missing. That rank is overall popularity, not popularity with this commander: Harmonic Prodigy is very common in Veyran decks, and was missed until someone looked at Veyran's own page.
  - For that, give the user the link to the commander's page: `https://edhrec.com/commanders/<slug>`, the name in lowercase without punctuation and with hyphens for spaces (`veyran-voice-of-duality`). Ask them to open it, select all, copy, and paste the whole page. Then pick out the card names and percentages yourself and compare them with the deck. The paste may be messy. If it's too long, ask for "Top Cards", "High Lift Cards" and the lists by card type (Creatures, Instants, Sorceries and so on).
  - Never request the page yourself, by script or browser: EDHREC's terms don't allow automated requests.
  - A popular card that's missing is a question, not a mistake.
- **Change little until there are several playtests.** One game is mostly luck. Fix what is plainly broken, like the land count or a card that does nothing, and leave the rest until the same problem shows up in three or so games. Then swap a few cards at a time, so the next games say something about the swap.

## Scripts

- `scripts/analyze.py DECK_ID [--json]`: the first look at a deck in one report: version and counts, notes, the commander's text, the check, the tags, the user's cost basis and recorded prices, and what is still to buy. Read-only.
- `scripts/decks.py [DECK_ID] [--owner ID] [--export KIND] [--set-notes FILE|-] [--json]`: the user's decks with ids, one deck's counts, queue, tags and notes, a text list, or new notes.
- `scripts/cards.py NAME... | - | --set SET --number N`: exact oracle text, identity, Commander legality and Game Changer status.
- `scripts/search.py QUERY [--limit N] [--order edhrec] [--max-usd N] [--full] [--json]`: a Scryfall search, one line per card.
- `scripts/check_list.py LIST | - [--commander NAME] [--json]`: count, singleton rule, color identity, legality, slot counts, curve and pips. LIST is a file of decklist text (`Commander` and `Deck` sections, `N Name` lines), or `-` for stdin.
- `scripts/tags.py DECK_ID [FILE.json | - | --from-check] [--plan] [--json]`: list a deck's card tags, or set them from a file or from `check_list.py`'s slots (dry run printed first).
- `scripts/prices.py [--cap 5] [--json] NAME... | -`: cheapest paper USD per card (from Scryfall's daily bulk file, cached for a day in `.scryfall_cache/bulk/`), the total, and anything over the cap.
- `scripts/value.py (DECK_ID | --collection) [--record] [--from FILE|- --source NAME --as-of DATE] [--skip-unmatched] [--replace-other-sources] [--redate] [--json]`: prices for the user's own copies by printing and finish, from the daily file or a pasted list, next to cost basis and the recorded price. Writes only with `--record`, in one bulk call.
- `scripts/who_owns.py [--json] NAME... | -`: every owner's copies of each card, and where they are.
- `scripts/suggest.py DECK_ID FILE.json [--dry-run] [--no-prices] | DECK_ID --list`: post a themed batch of suggestions (prices looked up), or list them with their state and votes.
- `scripts/apply_list.py DECK_ID (--target LIST | --pairs JSON) [--plan] [--note TEXT]`: diff, dry run (printed), then apply as one version with `expect_version`, and verify.
- `scripts/replay.py [--deck DECK_ID] [--limit N] | GAME_ID [--seat N] [--log [FROM-TO] [--type A,B] | --board TURN] | --file REPLAY.jsonl.gz [--json] [--fresh] | --clear-cache [GAME_ID]`: the user's games on the site, or a report on one from its replay: their own turns and what they played on each, when the commander left, damage dealt, and how long cards sat in hand. `--log` prints the game log for those table turns and `--board` the board as a table turn began. Undone plays are left out. Read-only. In Python, `replay.load(GAME_ID)` answers other questions (step 7).
- `scripts/wait_game.py [--deck DECK_ID] [--since GAME_ID] [--interval SECONDS] [--timeout HOURS] [--json]`: waits, printing nothing, until one of the user's games finishes, then prints one line per game and exits. Run it as a background command, only when the user asks to be told. Read-only.
- `scripts/efficiency.py DECK_ID [--slot TAG | --card NAME] [--since-version N] [--no-replays] [--json]`: how the deck's cards played over its finished games: seen, cast, stuck in hand, damage and kills, next to the rest of their slot, with counts and a few flags; from newer games also cards drawn, mana paid, countered and removed (`--card`). Only the user's own decks. The first run downloads the older games' replays and keeps what it needs from them. Read-only.
- `scripts/update.py [--apply] [--overwrite] [--dir PATH] [--json]`: compare this copy of the skill with the site's (`GET /api/v1/skill`) and, with `--apply`, merge the site's version in with git, keeping local edits. Exit status 3 means conflicts for the person. Nothing is uploaded.
- `scripts/_api.py`: the small API client the scripts share (`get`/`post`/`put`/`delete`; raises `ApiError`, or `ConfirmRequired` carrying the preview and token). Import it for any other API call, with `scripts/` on `sys.path`.

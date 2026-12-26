# eBay Merchant for protoAgent

Prepare unpublished US Seller Hub drafts, check prices against sold listings, estimate
profit, and watch for Buy It Now deals. Live revisions require separate opt-in and approval. The plugin never publishes, bids, buys,
contacts buyers or changes orders.

## Existing drafts and live listings

- Compare US offers with `ebay_compare_listings`. Use two or three query variants and
  check matching titles, shipping coverage and reference images before drawing conclusions.
- With a running signed-in US Seller Hub profile, use `ebay_draft_audit` on prepared
  IDs before submitting. It checks local submissions, active listings, feed status and
  the draft folder. A partial page cannot establish absence. Never resubmit on a timeout.
- For photos arriving later, inspect the existing submitted draft with `ebay_draft_photos`.
  Supply the same local ID and Inventory SKU, the observed count and selected direct
  Inventory JPEG or PNG IDs. Each upload is verified after reopening. An uncertain
  attempt stops the batch. Check the saved gallery before taking further action.
- For a published item, ask for a preview with its numeric eBay ID. To make edits,
  enable **Allow approved live listing revisions** in eBay Merchant settings and restart
  the agent. Review the one-time approval in chat. Previews expire after 15 minutes.
  Only your own active US fixed-price items without variations or SKU tracking qualify.
  Supported edits include title, plain-text description replacement, filling a blank SKU,
  USD price, paired Best Offer thresholds and adding approved photos to an eBay-hosted
  gallery. A new cover preserves the old photos. Match the Inventory item by SKU or
  the saved listing link. Price changes with existing offer thresholds require manual review.
  eBay can restrict revisions. Check the readback and never retry an uncertain write.
  See [eBay's revision reference](https://developer.ebay.com/devzone/xml/docs/reference/ebay/ReviseFixedPriceItem.html).

## Start here

Install and enable the plugin in Settings → Plugins. From a terminal, run
`protoagent plugin install https://github.com/protoLabsAI/ebay-plugin`, then enable `ebay`.
Seller reports are available from 0.7.0. Try asking the agent the following.

- “Draft a listing for KIT-1 using its Inventory photos and target. Show me what’s missing.”
- “Save this as an unpublished eBay draft. Leave it for me to finish.”
- “Find used boxed teams under $25 including delivery. Check the contents against the sold comps.”
- “Watch this search, check now, and tell me whether automatic checks are running.”

### Read your eBay account without a browser

Ask “What sold last month?”, “Which listings have gone 30 days without a sale?” or
“What stock needs a listing check?” The read-only US view uses Trading for the seller
profile, all active listings and roughly 90 days of orders. The optional Finances API
adds a signed USD ledger. Net activity includes held credits and label charges. Sale
fees are already deducted. Purchases, payouts and inventory costs are excluded.

Use a production seller OAuth grant with the base api_scope and optionally
sell.finances. Configure the seller token as described below. Enable **Sync my seller
account** for 30-minute background reads while the agent runs. Otherwise a seller
query refreshes on demand. **Watch timezone** sets report dates, defaulting to UTC.
The private seller-snapshot.json in plugin storage omits buyer details. A failed read
can return flagged data up to 24 hours old. To clear it, disable sync and remove that file.

Use Inventory 0.20+ on a host with plugin services for the eBay tab. It compares exact
item IDs and SKUs without writing back to stock. A paid Store subscription is optional.
`ebay_saved_comps` searches past marketplace sold checks locally. Fresh marketplace
sold comparisons still use the browser. Your own sold prices come from `ebay_my_sales`.

For US listing prices, `ebay_listing_research` reads the last 30 days of Seller Hub
Product Research in a hidden tab of the running signed-in eBay profile. It also
checks Browse API offers. Either source can succeed independently. Filter sold
titles manually for matching condition and edition. The condition filter applies
only to asks. Compare item prices and delivered totals separately.

### Get a draft into Seller Hub

Direct uploads use the draft-specific FX_DRAFT feed. Status also reads earlier FX_LISTING
tasks. If processing failed, check the success count and any row errors before acting.
A status check never repeats an upload.

1. Confirm the item, condition, quantity, price basis and numeric US category ID. With
   Inventory installed, the agent can pull the item and photos, and save copy there.
   `ebay_prepare_listing` stages a fixed-price feed locally once it has the category ID.
   The title, condition-first description, quantity, category, SKU and price go into the
   draft with optional condition ID and public image URLs.
   With Inventory 0.20.1+, ask Merchant to upload selected chat or item photos for a new draft.
   `ebay_upload_photos` sends up to 12 approved JPEG/PNG files to eBay Picture Services
   and returns hosted URLs for `ebay_prepare_listing`. It excludes stock photos, cannot
   publish, and does not edit an existing draft. Costs and pricing evidence stay local.
2. Choose how to deliver it. With no API credentials, ask for the CSV and upload it in
   [Seller Hub Reports](https://www.ebay.com/sh/reports/uploads) → Uploads. For direct submission,
   put a production eBay **user** OAuth token with `sell.inventory` scope in Settings → Plugins →
   eBay Merchant → Seller OAuth token. A browser login or application token cannot authorize
   a seller feed. For a refresh token, also enable **Use seller refresh token** and supply
   the matching production App ID and Cert ID. Keep credentials out of chat.
   See [eBay authorization](https://developer.ebay.com/develop/guides/sell/authorization).
3. Ask the agent to submit the draft. `ebay_seller_draft` uses the
   [Sell Feed API](https://developer.ebay.com/api-docs/sell/static/feed/fx-feeds-quick-reference.html)
   with a single [Draft row](https://pages.ebay.com/sh/reports/help/create-listings-bulk/).
   Submission returns a task ID. Check status until eBay confirms one successful record.
   The same staged file reuses its task even after a timeout. On an uncertain or failed
   upload check Reports before uploading a corrected file. A CSV uploaded manually is
   invisible to the plugin, so choose only one delivery method.
4. To fill shipping and returns, set **Draft shipping policy** and **Draft return policy**
   to the exact names from your [business policies](https://www.ebay.com/bp/manage).
   Leave off the listing counts. You can also configure **Draft ship-from ZIP** and
   **Draft ship-from city and state**. These are independent of the delivery ZIP for shopping.
   Pass packed weight and outside dimensions per draft, including as a follow-up.
   Use total ounces (`packed_oz`) and three whole inches (`package_inches` in length,
   width, height order) together on apply or verification.
   For requested account drafts, Merchant follows a
   confirmed FX_DRAFT upload with `apply_policies`. This needs your signed-in US eBay
   browser profile already running. In a hidden tab it checks the first page of Drafts
   for a unique SKU and title, confirms the draft in the editor, and fills blank
   selections. It fills a blank price from the staged row and preserves a manual one.
   Returns and origin are saved and checked before shipping. A fresh read checks both names.
   Use `verify_policies` for a read-only check. If either step fails, review both
   fields in the existing draft. Never upload a second copy to correct them.
5. Review [Seller Hub Drafts](https://www.ebay.com/sh/lst/drafts). Check the policy terms,
   photos, payment, required item specifics and packed weight and dimensions. Publish
   yourself. Record the live URL in Inventory only after publication.

### Find and watch deals

For browser-free monitoring, configure the production App ID and Cert ID and enable
**Use Browse API**. Set **Native sourcing interval (minutes)** to 5–1440. Try 10 initially.
Set **Delivery ZIP** to improve calculated shipping coverage. Open **eBay Deals → New watch**
or ask Merchant to watch a product or seller. Check the interval and latest successful
check in the dashboard. On a Mac, enable **Local macOS deal notifications** and allow
notifications from the local script host. The operating system can suppress banners.
You can always open **Alerts** or ask Merchant to show recent deal alerts in chat.

- Up to 20 saved searches share the local price database with staged drafts. Use a separate
  database per seller. Each active watch samples the newest 200 US marketplace Buy It Now
  results while the agent runs. Check your API quota when running many watches. Allow
  roughly 30 seconds of scheduling jitter plus network time. Listings can sell between checks.
- Use a seller username, keywords or both. Select **Located in the US** for a physical US
  item location. **All words in title** requires each search word as a whole title word. Enter comma-separated title exclusions such as
  `box only, incomplete` to skip specific phrases, ignoring case and punctuation.
  Limits cover price plus stated delivery, before tax. Choose **Strictly below limit** to
  exclude equality. Leave the limit blank for any price. Unknown shipping, non-USD offers,
  auctions and variation groups are excluded.
- The first check alerts on current matches. Later checks alert on newly observed matches
  and new lows per listing. A new match can be an older listing that just qualified.
  **Latest matches** shows the latest successful sample. The database retains 30 readings
  per watch, per-item lows until removal, and the latest 500 alerts. Removing a watch
  deletes its readings, lows and alerts. Pause it to keep history.
- Enter a resale target or use a saved eBay US sold check for the same keywords and
  condition, no more than 30 days old. Rewritten searches are excluded. At least five
  usable sold prices are required. The median includes shipping where stated. Missing
  evidence holds discount and minimum profit alerts. Supply outbound postage for profit
  estimates. They assume resale at the target with seller-paid shipping and deduct
  configured fees and delivered purchase cost. Check fees, variant, tax and other costs
  before acting. No automatic bidding or purchases.
- The background loop uses Browse and consumes no model turns. Optional volume checks also use the configured browser. Set the interval
  to zero to stop this loop. The separate legacy **Check saved searches** cron runs agent
  turns only with native polling off. Clear that setting to stop scheduled turns as well.
  Legacy browser checks support basic keyword, condition and price watches. Advanced
  filters require native mode. One-off `ebay_find_deals` searches still sort by price.

### Volume pricing

For a one-time check, give Merchant a US eBay item link and ask for the delivered
price for two, three or four. For alerts use **eBay Deals → Volume pricing** on a
watch or choose a quantity when saving it. Choosing **Singles only** turns off
browser sampling for that watch. A quantity adds a second way to qualify for the
same delivered **per-unit** ceiling. Single offers remain eligible. Each quantity
has independent low-price alerts. The latest sample can differ from a past alert.

- Native Browse still screens up to 200 listings, including asks above the limit.
  Each opted-in watch rotates through up to two item detail requests per check
  and samples one eligible listing, trying a second if the first is unreadable.
  Both quotes and samples use hidden tabs in the already running eBay profile.
  They never launch Chrome or navigate a visible tab. This requires a persistent
  profile with a local DevToolsActivePort file and Chrome support for hidden targets.
  Rechecks of the same item wait at least 15 minutes.
  Sampling may miss offers. An unavailable browser pauses volume reads for 30 minutes
  while ordinary API checks continue.
- The browser reads the public listing and, when linked, the first storefront
  page at most daily per seller during monitoring. Explicit quotes refresh the store.
  Seller and advertised item IDs in the local watch database prioritize candidates.
  Seller observations older than 30 days stop receiving priority. Storewide teaser
  percentages never set a price.
- Alerts require a matching item and base price, a specific cheaper quantity tier,
  sufficient remaining shippable stock, and a USD shipping estimate for the requested
  quantity. Shipping is charged once for the order. Compare the full delivered amount
  with the per-unit target times quantity before rounding. Profit estimates round
  cost per unit up to the cent. Only same-listing offers qualify. Confirm final terms,
  availability, tax and address-specific shipping at checkout. Merchant never touches
  the cart or places orders.

## Seller account setup and cost

The [eBay Developers Program](https://developer.ebay.com/signin?tab=register) has free
standard API access subject to [usage limits](https://developer.ebay.com/develop/api/sell/api_call_limits).
[Seller fees](https://www.ebay.com/sellercenter/selling/start-selling-on-ebay/seller-fees)
apply when listing and selling. Only legacy scheduled agent checks use your configured model.

1. Register and verify a developer account. In [Application Keys](https://developer.ebay.com/my/keys),
   name your app and create a **Production** keyset for the real seller account.
2. Follow eBay's [marketplace account deletion instructions](https://developer.ebay.com/develop/guides/sell/marketplace-user-account-deletion)
   if the production keyset needs activation. This plugin stores eBay price history,
   listing IDs and task IDs. Do not claim that no eBay data is stored. Deploy the [account deletion Worker](account-deletion/README.md) and configure
   Merchant to verify deliveries locally. Review verified notices promptly. For installations
   that keep records in the default local stores, an optional [scheduled screening job](account-deletion/README.md#optional-local-screening)
   can clear verified nonmatches and flag possible matches for review.
3. For a first test, use **User Tokens** next to the Production App ID. In **Get a User
   Token Here**, select OAuth and sign in to the intended seller account. Verify that
   the permissions include `sell.inventory`. Save the resulting user token in the
   plugin as described above. Leave **Use seller refresh token** off. The portal
   access token lasts at most two hours.
4. For long-term use, configure an OAuth redirect in the developer portal and use
   [eBay's authorization code flow](https://developer.ebay.com/develop/guides/sell/authorization)
   for the seller's consent. Exchange the code for tokens using the matching Production app.
   Use the refresh token and credentials per step 2 of the draft procedure.
5. [Production Buy API access](https://developer.ebay.com/api-docs/buy/static/buy-requirements.html)
   has separate eligibility requirements. Leave **Use Browse API** off unless approved.

## Browser price research

For sold prices, sign in once in a persistent, headed browser profile. Sold searches
use the browser regardless of Browse settings.

| | |
|---|---|
| **Sign-in required** | eBay serves the sold view only to signed-in users. |
| **Headed only** | eBay answers headless browsers with an error page. |
| **Rate-limited** | Hit either site hard and you get verification pages. `min_interval_s` paces requests; raise it if that happens. |
| **Markup isn't a contract** | Selectors were verified live and will eventually break. The tools distinguish "no results" from "couldn't read the page" and report the second as a bug. |
| **Thin searches are padded** | A search with few exact matches gets a "Results matching fewer words" river of loosely related items. The tools count only the exact matches and report the rest as `related_rows_excluded`, with eBay's own `headline_count` alongside. |

This plugin makes **no attempt to defeat bot detection** — no proxy rotation, no fingerprint
spoofing, no CAPTCHA solving. It drives a normal browser at a human pace. When eBay asks for
verification, the tools say so and hand it to you.

### Browser setup

```bash
npm i -g agent-browser && agent-browser install       # the browser CLI
```

```yaml
# langgraph-config.yaml
plugins:
  enabled: [ebay]
ebay:
  profile: ~/.protoagent/ebay-profile   # REQUIRED — this is what keeps you signed in
  headed: true
  stealth: false                        # true if your eBay account signs in through Google (below)
  domain: www.ebay.com                  # www.ebay.co.uk, www.ebay.de, …
  amazon_domain: www.amazon.com
  nav_timeout_s: 35                     # per page load; a hung one is retried once in a fresh tab
  cache_ttl_min: 360                    # reuse a completed search this long (0 = off)
```

Then ask the agent to run `ebay_session_status`, and **sign in once** in the window that
opens. The profile persists it.

### Signing in through Google

Chrome sets `navigator.webdriver` when it is driven over CDP, and Google refuses to sign an
account in from such a browser ("This browser or app may not be secure"). If your eBay account
signs in through Google, set `stealth: true`: the browser launches with
`--disable-blink-features=AutomationControlled` — the same flag protoAgent's core browser plugin
uses for its stealth option — and nothing else changes. The browser still identifies as Chrome
and runs at a human pace; this is not an attempt to defeat eBay's own checks. An eBay password
or passkey login needs none of this.

> `profile`, `headed` and `stealth` are **daemon-level** launch options in `agent-browser`. The
> plugin sends them with every page open and the daemon reconciles them against the running
> browser: unchanged → reused; changed → Chrome relaunches with the new options on the same
> profile (a sign-in survives); daemon gone → one is respawned with them. So a fresh agent
> process, a subagent with its own tool set, or a config change all converge on the right
> browser with nothing to close by hand. (Through 0.2.0 the launch step was a URL-less `open`,
> which the CLI turns into a second, option-less launch — every window it opened was replaced
> within seconds by one on a throwaway profile. Fixed in 0.3.0.) If you ever do need to reset
> the browser: `agent-browser close --session ebay`, never `close --all`, which also kills
> every other plugin's browser. Two instances that need *different* profiles need different
> `session` names too — one session reconciles to whichever instance opened it last.

## Settings

Fields marked **Settings** are in Settings → Plugins → eBay Merchant. The rest go under `ebay:`
in your agent's `config/langgraph-config.yaml`. The three credentials are stored as secrets.

| Key | Default | Where | What it does |
|---|---|---|---|
| `client_id` | blank | Settings (secret) | Your eBay production App ID. Needed with the Cert ID for Browse searches, refresh tokens and account-deletion checks. |
| `client_secret` | blank | Settings (secret) | Your eBay production Cert ID. |
| `seller_token` | blank | Settings (secret) | An eBay user token for your seller account. Used to read your sales and to submit drafts. |
| `seller_refresh` | `false` | Settings | Turn on if `seller_token` is a refresh token. |
| `draft_shipping_policy` | blank | Settings | Exact shipping policy name. Set both names to fill blank draft policies. |
| `draft_return_policy` | blank | Settings | Exact return policy name, without the listing count. |
| `draft_ship_from_zip` | blank | Settings | Five-digit US origin ZIP for draft shipping. |
| `draft_ship_from_city` | blank | Settings | City and state as displayed in Seller Hub for the origin ZIP. |
| `allow_live_revisions` | `false` | Settings | Enable one-use approval cards for proposed revisions of owned active fixed-price listings. |
| `seller_sync` | `false` | Settings | Read your listings, orders and earnings every 30 minutes while the agent runs. |
| `deletion_auto_review` | `false` | Settings | Let the separate local screening job clear verified account-deletion notices that match nothing. See [account deletion](account-deletion/README.md). |
| `use_browse` | `false` | Settings | Search deals and watches through eBay's Browse API instead of the browser. |
| `delivery_zip` | blank | Settings | Your US ZIP, for better shipping estimates from the Browse API. |
| `sourcing_minutes` | `0` | Settings | How often to check saved watches, 5 to 1440 minutes. `0` turns this off. Needs `use_browse` and `www.ebay.com`. |
| `deal_notifications` | `false` | Settings | Show a macOS notification for new matches and price drops. |
| `watch_cron` | blank | Settings | A five-field schedule for agent turns that check watches. It runs only when native checks are off. Blank means you check by hand. |
| `watch_timezone` | blank | Settings | Timezone for the watch schedule and seller report dates, such as `America/Los_Angeles`. Blank means UTC. |
| `profile` | blank | Settings | Folder for the browser profile that keeps you signed in. Set this before looking up sold prices. |
| `binary` | `agent-browser` | YAML | The `agent-browser` command, or a full path to it. |
| `session` | `ebay` | YAML | Name of the browser session. Give agents with different profiles different names. |
| `headed` | `true` | YAML | Show the browser window. eBay refuses headless browsers, so leave this on. |
| `stealth` | `false` | YAML | Hide Chrome's automation flag. Only needed to sign in to eBay through Google. |
| `domain` | `www.ebay.com` | YAML | Which eBay site the browser searches. |
| `amazon_domain` | `www.amazon.com` | YAML | Which Amazon site the browser searches. |
| `history_db` | blank | YAML | File for the local price history. Blank uses this agent's own data folder. |
| `timeout_s` | `60` | YAML | Longest a single browser command may take, in seconds. |
| `nav_timeout_s` | `35` | YAML | Longest a page load may take, in seconds. It is retried once. |
| `cache_ttl_min` | `360` | YAML | Reuse a finished search for this many minutes. `0` turns the cache off. |
| `unreachable_cooldown_min` | `10` | YAML | After eBay times out twice in a row, stop trying for this many minutes. `0` turns the pause off. |
| `min_interval_s` | `1.5` | YAML | Shortest gap between page loads, in seconds. |
| `max_results` | `60` | YAML | Most listings one search call may return. |

Seller reports, drafts and the Browse API cover US eBay only.

## Tools

| tool | what it's for |
|---|---|
| `ebay_store` | Seller profile, active counts, sales, net activity and stock gaps. |
| `ebay_my_listings` | Active prices, quantities, slow movers and Inventory matches. |
| `ebay_my_sales` | Recent personal sales and actual unit prices, with flags for orders to exclude. |
| `ebay_earnings` | Signed seller activity for a date range from eBay Finances. |
| `ebay_listing_research` | US Seller Hub sales and separate Browse offers with category and condition IDs when available. |
| `ebay_saved_comps` | Local keyword search of past marketplace sold comparisons. |
| `ebay_prepare_listing` | Prepare the listing, check missing details and stage a local draft for a confirmed US category. |
| `ebay_upload_photos` | Host selected direct item photos on eBay for use in new drafts. |
| `ebay_draft_audit` | Compare prepared IDs with active listings, the draft folder and feed status. |
| `ebay_draft_photos` | Inspect or append selected direct Inventory photos and verify the reopened draft. |
| `ebay_compare_listings` | Compare US asking prices, coverage and image references across queries. |
| `ebay_preview_revision` | Preview proposed changes to an existing active listing without sending them. |
| `ebay_apply_revision` | Request one-time approval for a live revision and verify saved values. Requires opt-in. |
| `ebay_seller_draft` | Submit, check or export the unpublished draft. Fill and verify configured shipping and return policies. Use locate for a read-only title and SKU check on the first page of Seller Hub drafts in an already running profile. |
| `ebay_acquisition` | [Compare sealed boxes and splits or estimate a collection offer](#box-values-and-appraisals) using reviewed sold listings. |
| `ebay_find_deals` | Rank current offers by item price plus delivery. |
| `ebay_watch` | Save, check, pause, resume or remove watches. Review history, show alert cards and mark alerts read. |
| `ebay_price_and_profit` | Run public sold-page comparisons through fees and your costs. |
| `ebay_price_check` | Median/quartile stats for an item. Sold by default; `sold=False` for asking prices. |
| `ebay_net_proceeds` | Itemized fees, costs, net and margin for one sale. |
| `ebay_breakeven` | The lowest price that doesn't lose money. |
| `ebay_search` | Individual listings — competitor titles, what's bundled. |
| `ebay_session_status` | Signed in? Run this first when something reports a sign-in wall. |
| `ebay_page_probe` | Diagnostic: what the extractor sees on a page. For when markup changes. |
| `amazon_price_check` | Amazon asking prices. Sponsored rows are flagged and kept out of the statistics. |
| `compare_prices` | eBay sold + eBay active + Amazon active, side by side, each labelled with its basis. |
| `price_history` | Where today's price sits against what we've recorded before. |

**How the browser is driven.** On a protoAgent core whose `agent_browser` plugin offers the
`agent_browser.client` service, every command goes through core's hardened browser client. That
client has an output cap, a process-group kill on a timeout, CLI resolution (including core's
first-use download) and typed results, so a stuck browser reads as a timeout, never as a wall.
On an older core, or with `agent_browser` off, the plugin uses its own CLI wrapper
(`browser.py`). Either way it uses the same session, profile, launch options and labelled tab,
so switching never relaunches Chrome or loses the sign-in. Stealth behaviour is the same on
both paths.

**Failures say what to do next.** Every error carries an `error_kind`, plus a `next_step` the
agent follows:

- `timeout`: the browser didn't answer. That is a stuck tab or the site not responding, not
  a wall. The plugin has already retried once in a fresh tab.
- `wall`: a sign-in wall or a human check. You act in the browser window.
- `page`: the page couldn't be read. That is a bug to report, never "nothing found".
- `unavailable`, `browser` and `bad_input` cover the rest.

Selector waits carry an explicit 10 s timeout. An un-timed wait that never succeeded used to
cost about 150 s, because the CLI re-sends it five times.

**Repeat searches are cached.** `ebay_price_check` and `ebay_price_and_profit` answer a repeat
of the same search (query, sold/active, condition) within `cache_ttl_min` from the last
completed check. The answer says `cached`, with its age. `fresh=true` forces a new reading.
The cache lives in the same local store as the price history (a `checks` table). A cache hit
is not counted as a new observation.

A bundled `ebay-pricing` skill teaches the agent how to narrow a query until the comps are
actually comparable, and how to report a price *with its basis*.

**Amazon is not a comp source.** It publishes asking prices only — the Buy Box, one offer
among several. eBay's sold view is the only real sale data here, and every result is
labelled so the two can never be reported as the same kind of number.

## Fees

Fee rates are **config, not knowledge**. Schedules change and vary by category, store
subscription and country, so the shipped defaults carry their own provenance and every result
says whether they've been verified:

```yaml
ebay:
  fees:
    final_value_pct: 13.6      # most US categories, no store
    per_order_fee: 0.40        # 0.30 at/under $10
    international_pct: 1.65
    promoted_pct: 0.0          # only if the sale came via a Promoted Listing
    verified_on: "2026-08-05"  # set this once you've checked a real invoice
```

Until `verified_on` is set, every result carries an `UNVERIFIED` caveat. Two subtleties the
calculator gets right and most don't:

- **Sales tax inflates the fee base.** eBay computes its cut on a total that includes tax you
  never receive.
- **Free shipping isn't free.** It moves the cost to you while eBay still charges on what the
  buyer paid.

Payment processing defaults to **zero** — eBay's managed payments bundles it into the final
value fee, so charging it again would double-count. A `PAYPAL_GOODS_SERVICES` schedule is
provided for sales taken *outside* eBay.

## What this does NOT do

- **No Amazon SOLD data.** Amazon publishes asking prices only — nothing there says what
  buyers actually paid. eBay's sold comps are the only real sale data in this plugin, and the
  tools label which is which so the two can't be confused. (Amazon's Product Advertising API
  is deprecated and returns `403`; its replacement needs an Associates account with
  qualifying referred sales, so the browser is the only route.)
- **No retrospective price history.** `price_history` reads a log this plugin writes itself,
  so it starts empty and accumulates from the day you enable it. Gaps mean nobody searched,
  not that the price held steady. Reconstructing history before that needs a paid third party
  (Keepa and similar).
- **No sell-through rate.** Sold comps show what sold, never how many didn't.

## Development

```bash
pip install -r requirements-dev.txt
pytest -q          # no live seller, protoAgent host or browser required
# Optional browser fixture from the protoAgent checkout with Playwright installed
node ../ebay-plugin/tests/draft-editor.cjs
ruff check . && ruff format --check .
```

The money-handling fixtures are **real strings captured from a live eBay results page**, not
imagined ones. That matters: the first draft used `.s-item__shipping` from memory, which
matches nothing on eBay's current `s-card` layout — it would have silently reported every
listing as free-shipping and ranked a $10-plus-$15 item above a $20-shipped one.

## Box Values and appraisals

Open **Box Values** on the enabled eBay workspace. Filter by box, faction or model. Expand a release to compare whole-box resale with separate shipments. Enter landed cost per box and available cash for an independent scenario per row. Sorting, filtering and recalculation use local data. Reload cache rereads Merchant's saved evidence.

Ask Merchant to rank Battleforces or send multiple photos with a lot price. The agent identifies items from chat. The `ebay_acquisition` tool handles structured sale units, pricing and the local catalog. Inventory intake is separate and requires a confirmed purchase. No purchase or reservation action exists.

Seven [2026 Warhammer 40,000 Battleforces](https://www.warhammer-community.com/en-gb/articles/rufkxsxw/sunday-preview-new-battleforce-boxes-muster-for-action/) ship with contents only. Add a release from its official contents using `save_box`. A fresh install needs an authenticated US Seller Hub Product Research session for pricing. Ask Merchant to research and screen sold listings, then check weekly matches. Recheck saved matches with `refresh`. New IDs require fresh review. Local samples, chosen IDs and custom boxes reside in the workspace marketplace database. No background browser jobs are added.

The model takes the lower of the median listing average and unit-weighted item price on up to 50 visible monthly rows, capped by a recent matched weekly mean or a lower manual price cap. Sample counts are units in screened listings. Searches can include foreign sellers. Thin means fewer than five sales or three listings. Presale labels, stale results over seven days, over 80% concentration in one listing, overlapping evidence and unsupported rows earn no credit toward the limit. Indicative gross can include thin samples. Treat a partial split as recovery on supported lines alone.

Default scenarios cut price 10%, deduct configured fees with assumed 7% tax on the fee base, seller-paid shipping and packing, labor at $20/hour and 3% reserve, then leave 15% of stressed revenue as target contribution. A sealed box assumes $15 postage, $2 packaging and 12 minutes. Each part defaults to $6 postage, $1 packaging and 10 minutes unless supplied. Opening offers are 80% of the collection limit. Multiples require full coverage, five listings per line, no more than 50% in one listing and five matched weekly sales checked within 48 hours. The count is capped by the slowest component at 10% of sampled monthly volume, matched weekly volume and budget. These are planning assumptions, not availability checks or purchase instructions.

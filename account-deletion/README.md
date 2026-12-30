# eBay marketplace account deletion

This Worker accepts [eBay account-closure deliveries](https://developer.ebay.com/develop/guides/sell/marketplace-user-account-deletion) while Merchant is offline. Deploy one Worker per installation. It has no connection to the local agent, no email integration and no seller credentials. Keep the inbox access key, verification token and seller credentials separate.

## Operator setup

1. Use a Cloudflare account with Workers and SQLite Durable Objects. Choose an unused Worker name in `wrangler.toml` and run `wrangler deploy` here. The endpoint returns 503 until the secrets are installed.
2. Generate three independent random URL-safe values locally, e.g. with Python's `secrets.token_urlsafe`. Use 18 bytes for the callback path suffix and 36 bytes each for the two secrets. Store the following Worker secrets using `wrangler secret bulk` over stdin. Keep the same values on redeploy.

   | Name | Value |
   |---|---|
   | ENDPOINT | Exact HTTPS workers.dev URL followed by `/ebay-` and the random suffix, without a trailing slash |
   | VERIFICATION_TOKEN | Dedicated eBay challenge token |
   | INBOX_SECRET | Private bearer credential for Merchant only |

3. In the eBay plugin's instance store (`sdk.plugin_store(plugin_id="ebay")`), create a private `account-deletion` directory. Give only its owner access. Write `relay.json` with `endpoint` set to ENDPOINT and `secret` set to INBOX_SECRET. Save VERIFICATION_TOKEN separately in a protected file or password manager. Never commit or log these values.
4. In the eBay Production developer portal, select Marketplace Account Deletion under Alerts & Notifications. Save the endpoint URL and VERIFICATION_TOKEN, then send a test notification. Only eBay can confirm enrollment.
5. Save Production App ID and Cert ID in Merchant's eBay plugin configuration. Reload the plugin to activate polling. Browse and seller access tokens are unnecessary for this check.

## Handling notices

An unsigned or malformed request is rejected. A 202 acknowledges storage of a **pending, unverified** notification. Keep the Worker and local agent running. The Worker deduplicates identical pending deliveries and accepts authenticated reads and acknowledgments at `/pending`. Only Merchant should access this route. No inbound network port is needed on the Mac.

Every five minutes Merchant retrieves pending notices and verifies the original payload with the eBay Notification API public key before saving a review. A transient failure keeps the batch queued. Invalid signatures never create reviews. After processing, Merchant removes the batch from the Worker. If the Mac stays off or credentials fail, queued data remains in Cloudflare until processing resumes. Check runtime warnings and the alert email configured with eBay.

**Mute a single reminder.** After recording a case for follow-up, create an empty file next to its flagged JSON with the same base name and the extension `.ack` instead of `.json`. Remove the marker to restore the reminder. This only silences that flag. It does not complete a review, change the notice, or mute pending reviews or relay failures. Remove both files when disposing of a resolved case.

**Manual review is the default.** Merchant reports the number of verified notices in runtime warnings and stores the minimum identity fields supplied by eBay in owner-only JSON files in `account-deletion/review/`. Check promptly for records associated with those identifiers across all affected stores and backups. Fulfill applicable deletion obligations, including disposal of the review file, under [eBay's requirements](https://developer.ebay.com/develop/guides/sell/marketplace-user-account-deletion). The handler never deletes inventory or sales records automatically. A successful endpoint challenge alone does not fulfill individual deletion requests.

## Optional local screening

Use this only when the instance's default stores cover your eBay data. Run the maintenance script as the owner of one instance, separately from the plugin. It reads local records without sending identifiers to an AI model or a network service. It needs Python 3.11 or newer and PyYAML 6. The plugin never opens host databases.

1. Set `INSTANCE` to the absolute instance root containing `config/langgraph-config.yaml` and `ebay/account-deletion/`. Use a private virtual environment with PyYAML installed. Run `python -I screen.py "$INSTANCE"` from this directory for counts only.
2. Verify coverage before opting in. The script reads the local seller cache, marketplace prices and watches, Inventory and its local backups, workspace exports, notes, chat and memory stores, task data and logs. It checks committed SQLite values, supported text files and JSON for user IDs, EIAS tokens and standalone usernames. A word in a title can match a username. It cannot interpret arbitrary encodings, image contents or compressed data. It excludes browser profiles, credentials, other instances, remote storage and external backups. Keep manual review if any of those may contain relevant records, if paths are overridden or if a new store needs coverage.
3. Enable **Screen verified account deletions** in eBay settings. Schedule `python -I screen.py "$INSTANCE" --apply` every five minutes with absolute paths to the interpreter and script. Both the setting and the scheduled command are required. Turn the setting off to resume manual review. Reload the plugin after changing the setting to refresh warning behavior. Use a YAML boolean if configuring by hand.
4. Check runtime warnings. Possible matches move to `flagged/` and stay there even if the source data changes. Incomplete notices stay in `review/`. If a required store is missing, corrupt, unreadable, unsupported, over 128 MiB or linked outside the tree, the scan stops before clearing notices. After 15 minutes a stalled job produces one warning that stays the same as new notices arrive. A successful scan records any incomplete count separately. Incoming notices do not count as possible matches.
5. For each held notice, confirm whether the account is associated with stored data and complete any required cleanup across affected stores and backups. Remove the individual private notice only after resolving it. The script removes only full verified notices without a match. It never edits the underlying records. The local `audit.json` contains cumulative automatic clearance and flag counts and a scan timestamp. Counts measure dispositions, not unique accounts.

### If verified notices keep accumulating

On a Mac with setup actions, **Retry screening** wakes the existing user LaunchAgent named `studio.protolabs.<instance>.ebay-review` and refreshes the status. It cannot install a missing job or bypass the opt-in setting. **Open matches on Mac** and **Open review on Mac** open the corresponding private directory in Finder on the host Mac. No notice is sent to chat, acknowledged or removed by opening a folder.

The checker writes a category to `screen-error.json` on failure and clears it on recovery. An unexpected eBay directory or a local store error can stop screening. Compare the time in `account-deletion/audit.json` with the oldest pending notice. The receiver polls separately from the scheduled checker. A growing queue with an unchanged scan time can mean the checker is failing. Run the scheduler's exact interpreter and script without `--apply` to check coverage. If the scheduler uses a private copy of `screen.py`, updating the plugin alone leaves that copy unchanged.

The checker scans `ebay/quick-list/` recursively and reads UTF-8 Python and JavaScript helpers as text. Keep browser profiles and unrelated tools outside the eBay store. It checks numeric Ruff cache records as bytes without running code, verifies the cache tag and rejects unexpected cache entries. Other unexpected directories directly under `ebay/`, unsupported files and symlinks stop screening. After repair, verify that a scheduled run advances the audit with pending notices and check Merchant's warnings after its next poll.

## Testing

Use Wrangler local mode with dummy values and run the smoke check in another terminal from this directory. This exercises challenge validation, access control, duplicate handling and removal with synthetic data. The plugin tests exercise signature verification and retry behavior without credentials.

```sh
wrangler dev --local --ip 127.0.0.1 --port 18762 --var ENDPOINT:http://127.0.0.1:18762/test --var VERIFICATION_TOKEN:dummy-local-test-token-for-test-only --var INBOX_SECRET:local-test
python3 smoke.py
```

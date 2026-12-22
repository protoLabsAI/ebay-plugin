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

**Review is manual.** Merchant reports the number of verified notices in runtime warnings and stores the minimum identity fields supplied by eBay in owner-only JSON files in `account-deletion/review/`. Check promptly for records associated with those identifiers across all affected stores and backups. Fulfill applicable deletion obligations, including disposal of the review file, under [eBay's requirements](https://developer.ebay.com/develop/guides/sell/marketplace-user-account-deletion). The handler never deletes inventory or sales records automatically. A successful endpoint challenge alone does not fulfill individual deletion requests.

## Testing

Use Wrangler local mode with dummy values and run the smoke check in another terminal from this directory. This exercises challenge validation, access control, duplicate handling and removal with synthetic data. The plugin tests exercise signature verification and retry behavior without credentials.

```sh
wrangler dev --local --ip 127.0.0.1 --port 18762 --var ENDPOINT:http://127.0.0.1:18762/test --var VERIFICATION_TOKEN:dummy-local-test-token-for-test-only --var INBOX_SECRET:local-test
python3 smoke.py
```

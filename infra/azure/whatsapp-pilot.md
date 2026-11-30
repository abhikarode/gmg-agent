# GMG WhatsApp pilot

The Community Desk's Azure Functions Flex package handles Meta's callback directly at `/api/whatsapp`. It uses the existing managed identity and Azure Table account, with a separate WhatsApp ledger in the `gmginference` table. It sends prepared English and Marathi replies and links to the public Community Desk landing page. WhatsApp replies use neither hosted inference nor the member directory.

## Verify with synthetic data

From the repository root, set `GMG_TEST_TABLE_CONNECTION_STRING` to a local Azurite Table connection string and run:

```sh
python3 -m unittest discover -s infra/azure/flex-auth -p test_whatsapp.py -v
```

The tests invoke the Azure Functions WSGI adapter. The Azurite-backed case creates and removes a uniquely named table. It checks that approved English and Marathi requests produce outbound payloads and rejects duplicates, requests over quota, group events, expired messages, events for a different phone number, and unenrolled senders. The test intercepts the Graph API request. With the pilot disabled, both GET and POST return 404.

## Activation after Meta access

1. In GMG's existing Meta business portfolio, select or create the WhatsApp developer app. Start with Meta's test number, a test access token, and up to five consenting recipients.
2. Provide the Function App with `GMG_WHATSAPP_APP_SECRET`, `GMG_WHATSAPP_ACCESS_TOKEN`, and a random `GMG_WHATSAPP_VERIFY_TOKEN` via private app configuration. Set `GMG_WHATSAPP_PHONE_NUMBER_ID` and `GMG_WHATSAPP_TESTERS` (comma-separated international numbers). Set `GMG_WHATSAPP_DESK_URL` to the public landing page and `GMG_WHATSAPP_GRAPH_VERSION` to a supported Graph API version. The default `GMG_WHATSAPP_MONTHLY_LIMIT` is 100 reply attempts.
3. For the pilot environment, set `GMG_WHATSAPP_ENABLED=1`. Set the Meta callback to `https://<function-host>/api/whatsapp`, supply the matching verification token, and subscribe the test sender's business account to `messages`.
4. Send an inbound text from an enrolled tester. Check sign-in help, the mentor-search link, expertise guidance, and a Marathi reply. Confirm the message arrives in WhatsApp and the Community Desk still requires LinkedIn membership. To pause, set `GMG_WHATSAPP_ENABLED=0` and remove the test webhook subscription.

The ledger counts attempts, including timeouts and rejections. It stores hashed message IDs for the current and previous quota periods. The handler skips events more than 15 minutes old and returns 503 if it cannot reserve an attempt in storage. A retry of an already-reserved message leaves the attempt count unchanged.

## Costs

Meta bills WhatsApp separately from Azure. Start with inbound replies within Meta's service window. Azure Flex runs on demand, and this path adds Table operations and consumes the existing function's execution allowance.

- [Meta WhatsApp setup](https://developers.facebook.com/documentation/business-messaging/whatsapp/get-started)
- [Meta pricing](https://business.whatsapp.com/products/platform-pricing)
- [Azure Functions pricing](https://azure.microsoft.com/en-us/pricing/details/functions/)

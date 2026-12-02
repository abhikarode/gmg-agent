# Natural-language answers in the GMG WhatsApp pilot

Enrolled testers should get answers to public GMG questions and find people by name or need from a direct WhatsApp chat. The linked pilot is opt-in and disabled by default. Keep the existing FAQ behavior when the flag is off, the production webhook disabled, and the Meta app in its test configuration.

## Acceptance

- A supported public question uses reviewed GMG facts and a public source link without reading the directory or requiring LinkedIn.
- A question about an individual or a request for a professional introduction returns a LinkedIn linking URL until the sender's membership is verified. The same sender must enter a single-use code shown after LinkedIn authentication. Unverified emails, inactive memberships, expired tickets, reused codes and codes from a different sender cannot link an account.
- Each directory request rechecks the linked identity against the active roster. The response uses only Desk-visible name, professional summary or title, member expertise, and a normalized LinkedIn link from directory records. Send up to three results, omit personal contact fields, and never make roster data available to the model or the chat.
- Use the existing exact and need-based directory services and the capped hosted inference adapter. Keep the WhatsApp send cap and provider-message deduplication. An unavailable model or membership backend never grants member access.
- A member can unlink in WhatsApp and immediately lose access to directory answers. A link expires after 30 days. Store only keyed sender and challenge digests, a keyed roster identifier, expiry, and failed-attempt count. Avoid persistent message text.

## Implementation and verification

Reuse the existing Flex LinkedIn OAuth state, verified-email and roster checks. Bind browser linking to the preexisting direct WhatsApp sender. Store the one-time transition in the isolated Azure Table using conditional updates. Keep model work bounded and perform it only after the message ledger accepts a fresh, enrolled request. Provide a phone-friendly, plain-text result in the same chat.

Run the focused Flex and shared WhatsApp unit tests, the offline Azurite link-state scenario, then the repository's codex-verify manifest. Repeat the real sandbox flow only after linking and provider access are configured on the isolated host. Test a public question, a denied request before linking, an authorized member search, and unlinking. Verify production still returns 404.

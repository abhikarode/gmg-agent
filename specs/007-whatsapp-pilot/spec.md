# GMG WhatsApp Business pilot

Use Meta's test business number on GMG's existing Meta portfolio. Pilot with explicitly enrolled testers and inbound one-to-one text only. Reply to GMG FAQs, LinkedIn sign-in questions, and navigation requests using reviewed English and Marathi text. Send members to the Azure desk to search or edit expertise.

Reuse the existing Azure app, managed identity and inference-counter table. Reserve each reply against a separate monthly WhatsApp limit, with at most 200 send attempts and a default of 100. Deduplicate provider message IDs before sending, fail closed when the ledger is unavailable and never resend an ambiguously delivered reply. Persist only hashed message IDs and the quota month. Validate Meta's challenge, request signature, phone number identity, sender and message age. Keep the webhook disabled unless explicitly configured. The pilot has no template sends or model calls.

Verify the public-to-private webhook path, good and bad signatures, FAQ routing, rejection of unapproved and stale senders and group events, durable retry deduplication and the cost cap. Activate the public callback with GMG credentials only after a Meta test number and testers are available. Require an actual WhatsApp reply from the test number for a live pilot claim.

## Azure Functions Flex

The existing Community Desk Function serves Meta's GET verification and signed POST events at `/api/whatsapp`. The Flex package includes the existing reply and reservation code. The callback returns 404 for both methods unless the pilot is explicitly enabled, and 503 when enabled with incomplete configuration or when the reply ledger is unavailable. A valid GET returns the challenge unmodified as plain text. POST rejects unsigned or tampered bodies and enforces a per-route 64 KiB limit. Legitimate webhook envelopes can exceed the existing 1 KiB Desk request limit.

Use synthetic requests through the Azure Functions WSGI adapter, isolated Azurite Tables, and a mocked Graph API response to verify the transport, approved one-to-one replies, replay suppression and quota. The webhook remains disabled in production pending Meta access. Future replies point to the public Azure Static Web Apps landing page, where LinkedIn sign-in and the existing membership check control access to the Desk.

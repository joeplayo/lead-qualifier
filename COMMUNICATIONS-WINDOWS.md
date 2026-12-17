# LeadLift communications

This version supports manual email through the existing Gmail or Postmark connection, manual SMS through Twilio, and optional AI SMS when the worker runs and live outreach is enabled. Settings are under Communications. Select a lead and use its conversation panel to send a message.

## Setup

Set EMAIL_CREDENTIALS_KEY in the existing .env to a valid Fernet key before connecting providers. If a key is already set, keep it so existing credentials remain readable. To generate a new key only when one is not already configured, run in Windows Command Prompt:

    .venv\Scripts\python.exe -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

Put it in .env privately, then restart the app and worker. Configure Twilio Account SID, Auth Token, and an SMS-enabled Twilio number in Communications. Do not send credentials through chat. Saving settings does not verify the account. Trial restrictions and sender registration may apply.

Inbound messages and delivery callbacks require APP_BASE_URL set to the reachable public HTTPS address and the incoming webhook URL configured in Twilio. The local localhost address cannot receive Twilio webhooks. STOP blocks future texts to that number in LeadLift. Unmatched messages appear under Communications.

Choose Gmail or Postmark in Communications. See docs/V7_1_EMAIL_AUTOMATION.md for provider setup. AI texting is disabled unless enabled in the Twilio settings and live outreach is enabled. Test with recipients who have agreed to receive messages.

Prerecorded AI calls are not yet implemented. No live provider delivery has been verified in this build.

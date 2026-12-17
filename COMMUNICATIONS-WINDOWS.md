# LeadLift communications

This version supports manual email through the existing Gmail or Postmark connection, manual SMS through Twilio, and optional AI SMS when the worker runs and live outreach is enabled. Settings are under Communications. Select a lead and use its conversation panel to send a message.

## Setup

Set EMAIL_CREDENTIALS_KEY in the existing .env to a valid Fernet key before connecting providers. If a key is already set, keep it so existing credentials remain readable. To generate a new key only when one is not already configured, run in Windows Command Prompt:

    .venv\Scripts\python.exe -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

Put it in .env privately, then restart the app and worker. Configure Twilio Account SID, Auth Token, and an SMS-enabled Twilio number in Communications. Do not send credentials through chat. Saving settings does not verify the account. Trial restrictions and sender registration may apply.

Inbound messages and delivery callbacks require APP_BASE_URL set to the reachable public HTTPS address and the incoming webhook URL configured in Twilio. The local localhost address cannot receive Twilio webhooks. STOP blocks future texts to that number in LeadLift. Unmatched messages appear under Communications.

Choose Gmail or Postmark in Communications. See docs/V7_1_EMAIL_AUTOMATION.md for provider setup. AI texting is disabled unless enabled in the Twilio settings and live outreach is enabled. Test with recipients who have agreed to receive messages.

## Test prerecorded voicemail

1. Use a voice-capable Twilio number. If your trial account requires recipient verification, verify your own mobile number in Twilio.
2. Set `APP_BASE_URL` in `.env` to the public HTTPS origin that reaches LeadLift, such as `https://leadlift.example.com`. Restart the server. Twilio receives the voice callback URLs when LeadLift requests the call.
3. In **Communications**, save your own mobile as the **Voicemail test number** and paste a direct HTTPS URL for the prerecorded MP3 or WAV. The URL must serve audio Twilio can fetch. You can use an already generated AI recording or your own test recording.
4. Create or open a test lead with that same phone number. Select **Check voicemail setup** first. This checks LeadLift’s saved configuration, test-number match, and opt-out status without contacting Twilio or placing a call. A pass does not verify Twilio access, public callback reachability, or the audio URL. Then select **Place voicemail test call** and let it ring through to voicemail.
5. Select **Refresh conversation** for the status, then listen to the actual voicemail on your phone to verify the complete message. The app reports when Twilio requests or finishes playback. Twilio cannot confirm whether the carrier saved the message.

The call starts from the lead record and is limited to the workspace's configured test number. The AI Sales Rep's SMS setting does not place calls. Twilio's answering-machine detection can misclassify an answer. LeadLift plays the recording only when Twilio reports the end of a machine greeting.

Provider requests and callbacks were checked with simulated Twilio responses. Verify live voice and SMS with your own number before using your provider connection.

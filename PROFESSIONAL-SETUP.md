# Professional setup (official WhatsApp, always on)

This is how the assistant runs for a real business: official Meta WhatsApp API, a cloud server that never sleeps, no Mac, no QR code. Do it once for Flowra's number, then add each client with step 8 (one server for all clients).

**Monthly cost:** about $7 server + $5–15 Gemini. Meta charges nothing for replies to customers who message first (service conversations).

---

## 1. Meta Business account (the Facebook part)
1. Use a Facebook account that is **older, has a profile photo and a verified phone**. If yours is blocked, use a family member's or the client's and have them add you as Admin later.
2. Go to **business.facebook.com** → Create a business portfolio → name it (e.g. "Flowra Automation").
3. **Business settings → Users → People → Add** your own Facebook/email as **Admin** (if someone else created it).
4. Later Meta will ask for **business verification** (trade license or commercial registration). Have it ready.

## 2. WhatsApp app on Meta
1. **developers.facebook.com → My Apps → Create app** → use case **"Connect with customers through WhatsApp"** → pick the business portfolio from step 1.
2. **WhatsApp → API Setup → Add phone number** → enter the business number and verify it with the SMS/voice code.
   - **Important:** a number on the official API normally can't also be used in the WhatsApp app at the same time. Two choices:
     - **Coexistence (recommended for a number already in use):** connect through a WhatsApp provider that supports coexistence (e.g. 360dialog). The owner keeps using the WhatsApp Business app on the phone and the AI runs on the same number. When the owner replies by hand, the assistant pauses automatically in that chat (built in).
     - **Dedicated number:** use a new SIM just for the AI line.
3. **Permanent token:** Business settings → **System users → Add** (Admin) → **Generate token** for your app with `whatsapp_business_messaging` and `whatsapp_business_management`. Copy it once and keep it private.
4. Note the **Phone number ID** (WhatsApp → API Setup) and the **App secret** (App settings → Basic).

## 3. Gemini key (paid)
1. **aistudio.google.com → Get API key → Create**, then turn on billing for that Google Cloud project (pay-as-you-go). Free-tier data may be used for training, so real customer chats need billing on.
2. Never paste the key in chats or code. It goes only into the server settings (step 4).

## 4. Put the server online (Render)
1. Create a **GitHub** account → **New repository** (private) → **Upload files** → upload everything inside the `assistant` folder.
2. Create a **Render** account (sign in with GitHub) → **New → Blueprint** → pick the repo. `render.yaml` sets up an always-on server with a saved database.
3. Fill in the settings Render asks for:
   - `GEMINI_API_KEY`: from step 3
   - `WHATSAPP_TOKEN`: the permanent token from step 2
   - `WHATSAPP_PHONE_NUMBER_ID` and `WHATSAPP_APP_SECRET`: from step 2
   - `OWNER_WHATSAPP`: the manager's number for alerts (a different number from the AI line), digits only, e.g. `971500000000`
   - `BUSINESS_FILE`: `businesses/flowra.json` for Flowra, `businesses/movers_demo.json` for Sahra Movers
   - `AI_MODE`: `always`, or `after_hours` to answer only outside working hours
4. Deploy. Your server address looks like `https://flowra-assistant.onrender.com`. Open `/info` to check it's running.

## 5. Connect WhatsApp to the server
1. Meta app → **WhatsApp → Configuration → Webhook → Edit**:
   - Callback URL: `https://YOUR-SERVER.onrender.com/webhook`
   - Verify token: the `WHATSAPP_VERIFY_TOKEN` value Render generated (Render → Environment)
2. **Webhook fields → Manage** → subscribe to **messages** (and **smb_message_echoes** if using coexistence).
3. Send "Hi" to the business number from another phone. The assistant replies.

## 6. Before telling customers
- [ ] Fill the business file with **real** hours, areas, services and rules; test 30 chats in Gulf, Egyptian and English.
- [ ] Open `https://YOUR-SERVER.onrender.com/admin?key=ADMIN_KEY` to see bookings (ADMIN_KEY is in Render → Environment).
- [ ] First week: `AI_MODE=after_hours` and read every chat. Then switch to `always`.

---

## 7. Instagram DMs (optional, per client)
1. The client's Instagram must be a **Professional** account (Business or Creator). Settings → Messages → **Allow access to messages** must be on.
2. Meta app → **Add product → Instagram** → "API setup with Instagram login" → **Add account** → log in as the client's Instagram → copy the **access token** and the **Instagram account ID**.
3. Same page → **Configure webhooks**: Callback URL `https://YOUR-SERVER.onrender.com/webhook`, same verify token → subscribe to **messages** and **messaging_postbacks**.
4. Copy the **Instagram app secret** (Instagram → API setup → Business login settings) into Render as `INSTAGRAM_APP_SECRET`.
5. Add `"instagram": {"account_id": "...", "token": "$CLIENT_IG_TOKEN"}` to the client in `tenants.json` (step 8).
6. To go live for the public, Meta **App Review** must approve `instagram_business_manage_messages`. Until then only people with a role on the app (you, testers) get replies.
7. When staff reply by hand from the Instagram inbox, the AI goes quiet in that chat (same `PAUSE_HOURS`).

## 8. Many clients on one server
One Render service answers for every client. Each client has its own business file, numbers, owner alerts, admin key and its own database file in `/var/data`.

1. Add the client's business file to `businesses/` and push it.
2. Render → your service → **Environment → Secret Files** → `tenants.json` (copy `tenants.example.json`). One entry per client:
   - `id`: short lowercase name, e.g. `movers_demo`
   - `whatsapp.phone_number_id` + `whatsapp.token`, and/or `instagram.account_id` + `instagram.token`
   - `owner_whatsapp`, `ai_mode` (`always` / `after_hours`), `admin_key`
   - A value like `"$MOVERS_DEMO_WA_TOKEN"` is read from that Render environment variable, so tokens don't have to sit in the file.
3. Save → Render restarts. Open `/info` to see the number of clients.
4. The client opens **their own** bookings at `/admin?tenant=ID&key=THEIR_ADMIN_KEY`. Your `ADMIN_KEY` opens every client and lists them all.
5. Test the client in the browser first: `/chat?tenant=ID&key=…` (add `&channel=instagram` to test the Instagram tone).

All WhatsApp numbers can live in one Meta app (one webhook). Each client's WhatsApp Business Account must be shared with your business portfolio (or onboarded through a provider) so your system-user token can send for it.

## 9. Before every client goes live: the dialect test
```bash
python -m evals.run --biz businesses/CLIENT.json
```
It runs 18 scripted chats (Gulf, Saudi, Kuwaiti, Egyptian, Arabizi, Levantine, Iraqi, Moroccan, English, bot question, complaint, ask for a human, price pressure, off-topic, prompt injection) against the real AI. Every reply is checked for: right language, no words from the wrong dialect, no bot phrases or lists, no made-up prices, no internals leaked, honest answer to "are you a bot?", and a human handoff when needed. Open `evals/report.md` and read the chats yourself too. Run `python -m evals.run` (no `--biz`) after changing `prompt.py`: it also runs the demo-business chats (about 50 AI requests, so billing must be on).

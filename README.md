# Flowra — Gulf Arabic AI Receptionist for WhatsApp

![tests](https://img.shields.io/badge/tests-63%20passing-brightgreen) ![python](https://img.shields.io/badge/python-FastAPI-blue)

**Stack:** Python · FastAPI · Node.js (WhatsApp bridge) · SQLite · Claude / Gemini APIs · pytest · Render

**Highlights**
- Replies in Gulf Arabic and mirrors the customer's dialect (Egyptian, Levantine, English)
- Books appointments by time slot and collects quote requests, with a live bookings dashboard
- Multi-tenant: one server answers for many businesses on WhatsApp and Instagram DMs
- Hands off to a human and alerts the owner on WhatsApp
- Learns a business owner's tone from exported WhatsApp chats
- Swappable LLM providers with fallback, plus a dialect evaluation harness to compare models

> The business configs here are demos with placeholder contact details.


A WhatsApp assistant that texts like a real person, in Gulf Arabic by default and mirroring the customer's dialect (Egyptian, Levantine, English). It answers questions, **collects quote requests, books visits and appointments**, splits replies into short WhatsApp bubbles with "typing…", and hands off to a human (with a WhatsApp alert to the owner) when needed.

Two ready configs in `businesses/`:
- `movers_demo.json`: **Sahra Furniture Movers, Abu Dhabi** (default). Collects moving quote requests and books free survey visits. Never quotes prices.
- `salon_demo.json`: a made-up Dubai salon that books treatments by time slot.

Switch with `BUSINESS_FILE=` in `.env`.

**Many clients, WhatsApp + Instagram:** one server can answer for every client on WhatsApp and Instagram DMs. See `tenants.example.json` and steps 7–9 of `PROFESSIONAL-SETUP.md`. Before a client goes live, run the dialect test: `python -m evals.run --biz businesses/CLIENT.json`.

**Tests:** `pip install pytest && pytest` (no API key needed).

---

## Step 1 — Run it on your laptop (10 min, $0)

```bash
cd receptionist
pip install -r requirements.txt
cp .env.example .env          # Windows: copy .env.example .env
uvicorn app:app --reload
```

Open **http://localhost:8000/chat**. You get a WhatsApp-style chat on the left and live bookings on the right.

Without an API key it runs in **demo mode**, which shows a fixed reply. To turn on the real AI:

1. Go to https://aistudio.google.com/apikey and create a free key.
2. Paste it into `.env` as `GEMINI_API_KEY=...` and restart.
3. Chat with it in Gulf Arabic and try to break it. Your native ear is the quality control.

**Things to test (movers):** «السلام عليكم كم تاخذون نقل شقة», «عايز انقل فيلا من العين لابوظبي», «بدي انقل مكتب»، «كم السعر تقريبا بس» (must NOT give a price), «انكسر عندي دولاب بالنقلة الماضية» (should hand off), «انت بوت؟», English, booking a survey visit for باكر.

To tune how it talks, edit `prompt.py` (the human-style rules) or the `extra_rules` and `examples` in the business file. **Before showing a client, confirm their real hours, services and areas.** The movers demo uses example hours of 8am–8pm.

## Step 2 — Connect a real WhatsApp number (30 min, $0)

1. Go to https://developers.facebook.com, create an app of type **Business**, and add the **WhatsApp** product.
2. In **WhatsApp > API Setup**, Meta gives you a **free test number**. Add your own phone as a recipient. You can add up to 5 test recipients.
3. Copy the **temporary access token** and **Phone number ID** into `.env`. Copy the **App secret** from *App settings > Basic*.
4. Expose your laptop to the internet for free:
   ```bash
   cloudflared tunnel --url http://localhost:8000
   ```
   It prints an `https://….trycloudflare.com` URL.
5. In **WhatsApp > Configuration > Webhook**, set:
   - Callback URL: `https://YOUR-URL/webhook`
   - Verify token: the same word as `WHATSAPP_VERIFY_TOKEN`
   - Then subscribe to **messages**.
6. Message the test number from your phone. The AI replies. **This is your demo for salon owners.**

The temporary token expires after about 24h. For a live client, create a permanent **System User token** in Meta Business Settings.

## Step 3 — Put it online 24/7 (free tier)

Deploy to **Render** (render.com) as a free *Web Service* from a GitHub repo:

- Build command: `pip install -r requirements.txt`
- Start command: `uvicorn app:app --host 0.0.0.0 --port $PORT`
- Add the `.env` values as Environment Variables, and **set `ADMIN_KEY`**.

Free instances sleep when idle, so the first reply after a quiet spell is slow. That's fine for demos. Move to the cheapest paid plan, or a small VPS, once a client pays. The free disk also resets on redeploy, so for real clients either use a paid persistent disk or move bookings to Google Calendar/Sheets.

## Going live for a paying client (checklist)

- [ ] Copy a file in `businesses/` and fill in their real services, hours, areas, map link and capacity (chairs, or survey teams for movers)
- [ ] Use **their** WhatsApp Business number. Register it in Meta Business Manager and verify the business.
- [ ] Use a permanent token, `ADMIN_KEY` set, and `OWNER_WHATSAPP` set to the owner's number
- [ ] Switch Gemini to a **paid** key. On the free tier Google may use the data to improve its products, which is not OK for real customer chats. It costs only a few dollars a month for a salon.
- [ ] Spend 30 minutes testing in their style before switching it on
- [ ] Give the owner the `/admin?key=…` link to see bookings

## Files

| File | What it does |
|---|---|
| `app.py` | Web server: WhatsApp webhook, browser demo, admin page |
| `prompt.py` | **The Gulf Arabic personality and rules.** Tune this. |
| `llm.py` | Talks to Gemini, runs booking tools |
| `booking.py` | Availability, capacity and booking rules (no AI) |
| `whatsapp.py` | Sends and receives WhatsApp messages |
| `store.py` | SQLite: chats, bookings, handoffs |
| `businesses/*.json` | One file per client: services, hours, rules, tone examples |
| `test_booking.py` | `python -m pytest` to check booking logic |

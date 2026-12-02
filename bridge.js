// Links a WhatsApp number by QR (like WhatsApp Web) and forwards customer
// messages to the assistant at http://127.0.0.1:8000/api/wa. No Facebook needed.
const { Client, LocalAuth } = require("whatsapp-web.js");
const qrcode = require("qrcode-terminal");

const API = "http://127.0.0.1:8000/api/wa";
const KEY = process.env.BRIDGE_KEY || "";
const started = Math.floor(Date.now() / 1000);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const botSent = new Set();   // ids of messages the assistant itself sent

const client = new Client({
  authStrategy: new LocalAuth({ dataPath: ".wa-session" }),
  puppeteer: { headless: true, args: ["--no-sandbox"] },
});

client.on("qr", (qr) => {
  console.log("\nScan this with the WhatsApp you want the assistant to answer on:");
  console.log("WhatsApp > Settings > Linked devices > Link a device\n");
  qrcode.generate(qr, { small: true });
});
let ready = false;
client.on("ready", () => { ready = true; }); 
client.on("ready", () => console.log("\n✅ Connected. The assistant now answers new messages on this number.\n   Waiting for messages… (each one is shown below)\n"));
client.on("auth_failure", (m) => console.log("Login failed:", m));
client.on("disconnected", (r) => { console.log("Disconnected:", r); process.exit(1); });

const handled = new Set();
const chatPhone = {};        // chat id -> customer phone, so pauses match the same customer   // message ids already answered (message + message_create both fire)

async function onIncoming(msg) {
  try {
    if (msg.fromMe || msg.isStatus) return;
    const id = msg.id && msg.id._serialized;
    if (!id || handled.has(id)) return;
    handled.add(id);
    const chatId = msg.from || "";
    console.log(`·  incoming from ${chatId} type=${msg.type}`);
    if (msg.timestamp && msg.timestamp < started - 5) return;            // old messages from before start
    if (!(chatId.endsWith("@c.us") || chatId.endsWith("@lid"))) return;  // skip groups, channels, broadcasts
    let text = msg.body || "";
    if (msg.type === "location" && msg.location) {
      const { latitude, longitude, description } = msg.location;
      text = `[customer shared their location pin: https://maps.google.com/?q=${latitude},${longitude}` +
             (description ? ` (${description})` : "") + "]";
    } else if (msg.type !== "chat") {
      text = `[customer sent a non-text message: ${msg.type}]`;
    }
    if (!text.trim()) return;
    // Work out a stable customer id: the phone number when WhatsApp gives it, otherwise the chat id
    let phone = chatId.replace(/@.*$/, "");
    try {
      const contact = await msg.getContact();
      if (contact && contact.number) phone = contact.number;
    } catch (_) {}
    chatPhone[chatId] = phone;
    console.log(`← +${phone}: ${text}`);

    const chat = await msg.getChat();
    try { await chat.sendSeen(); await chat.sendStateTyping(); } catch (_) {}
    const res = await fetch(API, {
      method: "POST",
      headers: { "Content-Type": "application/json", "x-bridge-key": KEY },
      body: JSON.stringify({ id, from: phone, text }),
    });
    if (!res.ok) { console.log("assistant error", res.status, await res.text()); return; }
    const { parts = [], alerts = [] } = await res.json();
    if (!parts.length) console.log("   (assistant stayed quiet: paused or outside its hours)");
    for (let i = 0; i < parts.length; i++) {
      try { await chat.sendStateTyping(); } catch (_) {}
      await sleep(Math.min(1200 + parts[i].length * 35, 4500));   // human typing pace
      const sent = await client.sendMessage(chatId, parts[i]);
      if (sent && sent.id) botSent.add(sent.id._serialized);
      console.log(`→ +${phone}: ${parts[i]}`);
    }
    try { await chat.clearState(); } catch (_) {}
    for (const a of alerts) {
      if (!a.to) continue;
      let to = String(a.to).replace(/\D/g, "");
      if (to.startsWith("200")) to = "20" + to.slice(3);       // Egypt: 20 + 01xxxxxxxxx -> 20 1xxxxxxxxx
      if (to.startsWith("9710")) to = "971" + to.slice(4);     // UAE:   971 + 05xxxxxxxx -> 971 5xxxxxxxx
      await client.sendMessage(`${to}@c.us`, a.text);
    }
  } catch (e) {
    console.log("error handling message:", e.message);
  }
}

client.on("message", onIncoming);
client.on("message_create", (m) => { if (!m.fromMe) onIncoming(m); });

// Backup: some WhatsApp Web versions don't fire live message events.
// Every 4 seconds, look for unread one-to-one chats and answer them.
let polling = false;
async function pollUnread() {
  if (polling || !ready) return;
  polling = true;
  try {
    const chats = await client.getChats();
    for (const chat of chats) {
      if (chat.isGroup || !chat.unreadCount) continue;
      const msgs = await chat.fetchMessages({ limit: Math.min(chat.unreadCount, 10) });
      for (const m of msgs) if (!m.fromMe) await onIncoming(m);
      try { await chat.sendSeen(); } catch (_) {}
    }
  } catch (e) {
    console.log("check error:", e.message);
  } finally {
    polling = false;
  }
}
setInterval(pollUnread, 4000);

// The owner replied by hand from the phone: keep the AI quiet in that chat for a while.
client.on("message_create", async (m) => {
  try {
    if (!m.fromMe || !(m.to.endsWith("@c.us") || m.to.endsWith("@lid")) || botSent.has(m.id._serialized)) return;
    await sleep(1500);                                  // let botSent catch up
    if (botSent.has(m.id._serialized)) return;
    await fetch(API.replace("/api/wa", "/api/wa/pause"), {
      method: "POST",
      headers: { "Content-Type": "application/json", "x-bridge-key": KEY },
      body: JSON.stringify({ to: chatPhone[m.to] || m.to.replace(/@.*$/, "") }),
    });
    console.log(`⏸  You replied in ${m.to}: assistant paused in that chat`);
  } catch (e) { console.log("pause error:", e.message); }
});

client.initialize();

// Flowra WhatsApp connector (Baileys). Links a WhatsApp number by QR code and
// forwards customer messages to the assistant at http://127.0.0.1:8000/api/wa.
// No Facebook account needed. Unofficial: use a number you can afford to lose.
import makeWASocket, {
  useMultiFileAuthState, DisconnectReason, fetchLatestBaileysVersion,
  isJidGroup, isJidBroadcast, isJidNewsletter, isLidUser, isPnUser, jidNormalizedUser,
} from "baileys";
import qrcode from "qrcode-terminal";
import pino from "pino";

const API = "http://127.0.0.1:8000/api/wa";
const KEY = process.env.BRIDGE_KEY || "";
const started = Math.floor(Date.now() / 1000);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const handled = new Set();     // message ids already processed
const botSent = new Set();     // ids of messages the assistant sent
const phoneOf = {};            // chat jid -> customer phone (so pauses match)

function digits(jid) { return String(jid || "").replace(/[:@].*$/, "").replace(/\D/g, ""); }

function textOf(m) {
  const msg = m.message || {};
  const inner = msg.ephemeralMessage?.message || msg.viewOnceMessage?.message || msg;
  if (inner.conversation) return inner.conversation;
  if (inner.extendedTextMessage?.text) return inner.extendedTextMessage.text;
  if (inner.locationMessage || inner.liveLocationMessage) {
    const l = inner.locationMessage || inner.liveLocationMessage;
    const label = [l.name, l.address].filter(Boolean).join(" - ");
    return `[customer shared their location pin: https://maps.google.com/?q=${l.degreesLatitude},${l.degreesLongitude}` +
           (label ? ` (${label})` : "") + "]";
  }
  if (inner.buttonsResponseMessage?.selectedDisplayText) return inner.buttonsResponseMessage.selectedDisplayText;
  if (inner.listResponseMessage?.title) return inner.listResponseMessage.title;
  const kind = Object.keys(inner).find((k) => k.endsWith("Message")) || "unknown";
  if (kind === "protocolMessage" || kind === "senderKeyDistributionMessage" || kind === "reactionMessage") return "";
  return `[customer sent a non-text message: ${kind.replace("Message", "")}]`;
}

function normalizeTo(to) {
  let d = String(to || "").replace(/\D/g, "");
  if (d.startsWith("200")) d = "20" + d.slice(3);      // Egypt: 20 + 01xxxxxxxxx
  if (d.startsWith("9710")) d = "971" + d.slice(4);    // UAE:   971 + 05xxxxxxxx
  return d;
}

async function start() {
  const { state, saveCreds } = await useMultiFileAuthState(".wa-auth");
  const { version } = await fetchLatestBaileysVersion().catch(() => ({ version: undefined }));
  const sock = makeWASocket({
    version, auth: state, logger: pino({ level: "silent" }),
    browser: ["Flowra", "Chrome", "1.0"], markOnlineOnConnect: false, syncFullHistory: false,
  });
  sock.ev.on("creds.update", saveCreds);

  sock.ev.on("connection.update", ({ connection, lastDisconnect, qr }) => {
    if (qr) {
      console.log("\nScan this with the WhatsApp you want the assistant to answer on:");
      console.log("WhatsApp > Settings > Linked devices > Link a device\n");
      qrcode.generate(qr, { small: true });
    }
    if (connection === "open") {
      console.log("\n✅ Connected. The assistant now answers new messages on this number.");
      console.log("   Waiting for messages… (each one is shown below)\n");
    }
    if (connection === "close") {
      const code = lastDisconnect?.error?.output?.statusCode;
      if (code === DisconnectReason.loggedOut) {
        console.log("Logged out from the phone. Delete the .wa-auth folder and run again to scan a new QR.");
        process.exit(1);
      }
      console.log("Connection dropped, reconnecting…");
      setTimeout(start, 2000);
    }
  });

  sock.ev.on("messages.upsert", async ({ messages, type }) => {
    if (type !== "notify") return;
    for (const m of messages) {
      try {
        const id = m.key?.id;
        const jid = m.key?.remoteJid || "";
        if (!id || handled.has(id)) continue;
        handled.add(id);
        if (!jid || isJidGroup(jid) || isJidBroadcast(jid) || isJidNewsletter(jid) || jid === "status@broadcast") continue;
        const ts = Number(m.messageTimestamp || 0);
        if (ts && ts < started - 5) continue;               // ignore old messages

        // The owner typed in this chat from the phone: pause the assistant there.
        if (m.key.fromMe) {
          if (botSent.has(id)) continue;
          if (!textOf(m)) continue;
          const to = phoneOf[jid] || digits(m.key.remoteJidAlt || jid);
          await fetch(API + "/pause", {
            method: "POST", headers: { "Content-Type": "application/json", "x-bridge-key": KEY },
            body: JSON.stringify({ to }),
          }).catch(() => {});
          console.log(`⏸  You replied in that chat (+${to}): assistant paused there`);
          continue;
        }

        const text = textOf(m);
        if (!text.trim()) continue;
        // Customer phone: real number when available, otherwise the chat id digits
        const alt = m.key.remoteJidAlt;
        const phone = isPnUser(jid) ? digits(jid) : (alt && isPnUser(alt) ? digits(alt) : digits(jid));
        phoneOf[jid] = phone;
        console.log(`← +${phone}: ${text}`);

        try { await sock.readMessages([m.key]); await sock.sendPresenceUpdate("composing", jid); } catch (_) {}
        const res = await fetch(API, {
          method: "POST", headers: { "Content-Type": "application/json", "x-bridge-key": KEY },
          body: JSON.stringify({ id, from: phone, text }),
        });
        if (!res.ok) { console.log("assistant error", res.status, await res.text()); continue; }
        const { parts = [], alerts = [] } = await res.json();
        if (!parts.length) console.log("   (assistant stayed quiet: paused or outside its hours)");
        for (const part of parts) {
          try { await sock.sendPresenceUpdate("composing", jid); } catch (_) {}
          await sleep(Math.min(1200 + part.length * 35, 4500));   // human typing pace
          const sent = await sock.sendMessage(jid, { text: part });
          if (sent?.key?.id) botSent.add(sent.key.id);
          console.log(`→ +${phone}: ${part}`);
        }
        try { await sock.sendPresenceUpdate("paused", jid); } catch (_) {}
        for (const a of alerts) {
          const to = normalizeTo(a.to);
          if (!to) continue;
          const sent = await sock.sendMessage(`${to}@s.whatsapp.net`, { text: a.text });
          if (sent?.key?.id) botSent.add(sent.key.id);
          console.log(`🔔 alert sent to +${to}`);
        }
      } catch (e) {
        console.log("error handling message:", e?.message || e);
      }
    }
  });
}

start().catch((e) => { console.error("Could not start:", e?.message || e); process.exit(1); });

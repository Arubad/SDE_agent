const token = process.env.TELEGRAM_BOT_TOKEN;
if (!token) {
  console.error("Set TELEGRAM_BOT_TOKEN in the environment first (message the bot once, then re-run).");
  process.exit(2);
}
const res = await fetch(`https://api.telegram.org/bot${token}/getUpdates`);
const data = await res.json();
if (!data.ok) {
  console.error(`Telegram error: ${data.description ?? res.status}`);
  process.exit(1);
}
const seen = new Map();
for (const u of data.result) {
  const m = u.message ?? u.edited_message ?? u.channel_post;
  if (m?.chat && !seen.has(m.chat.id)) seen.set(m.chat.id, m.from?.first_name ?? m.chat.title ?? "");
}
if (seen.size === 0) {
  console.error("No messages found. Send your bot a message, then run this again.");
  process.exit(1);
}
for (const [id, name] of seen) console.log(`${id}\t${name}`);

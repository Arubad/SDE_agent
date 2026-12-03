import type { Env } from "./env";
import { noopNotifier, type Notifier } from "./notifier";

// Telegram Bot API client. Plain text only (no parse_mode), so visitor-controlled text needs no escaping.
// Every call has a hard timeout and never throws. Logs carry only the method and an error kind: the API URL
// contains the bot token, so neither it nor error messages (which may quote it) are ever logged.

export const TIMEOUT_MS = 3000;
const MAX_TEXT = 4096; // Telegram's message limit

export type TelegramOptions = { timeoutMs?: number };

export function telegramNotifier(token: string, chatId: string, opts: TelegramOptions = {}): Notifier {
  const timeoutMs = opts.timeoutMs ?? TIMEOUT_MS;

  async function call(method: string, payload: Record<string, unknown>): Promise<unknown> {
    try {
      const res = await fetch(`https://api.telegram.org/bot${token}/${method}`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(payload),
        signal: AbortSignal.timeout(timeoutMs),
      });
      let data: any;
      try { data = await res.json(); } catch { data = undefined; }
      if (!res.ok || !data || data.ok !== true) {
        console.error(`telegram ${method} failed: HTTP ${res.status}`);
        return undefined;
      }
      return data.result;
    } catch (e) {
      const kind = e instanceof Error ? e.name : typeof e;
      console.error(`telegram ${method} failed: ${kind}`);
      return undefined;
    }
  }

  return {
    async send(text, { silent }) {
      const result = (await call("sendMessage", { chat_id: chatId, text: text.slice(0, MAX_TEXT), disable_notification: silent })) as any;
      const id = result?.message_id;
      if (typeof id !== "number") {
        if (result !== undefined) console.error("telegram sendMessage failed: no message_id");
        return null;
      }
      return id;
    },
    async edit(messageId, text) {
      await call("editMessageText", { chat_id: chatId, message_id: messageId, text: text.slice(0, MAX_TEXT) });
    },
  };
}

/** The real Telegram client when the bot token and chat id are both set; a no-op otherwise. */
export function makeNotifier(env: Env, opts: TelegramOptions = {}): Notifier {
  if (!env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID) return noopNotifier;
  return telegramNotifier(env.TELEGRAM_BOT_TOKEN, env.TELEGRAM_CHAT_ID, opts);
}

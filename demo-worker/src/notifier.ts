export interface Notifier {
  send(text: string, opts: { silent: boolean }): Promise<number | null>;
  edit(messageId: number, text: string): Promise<void>;
}

// Used when the Telegram secrets aren't set (see telegram.makeNotifier).
export const noopNotifier: Notifier = {
  async send() { return null; },
  async edit() {},
};

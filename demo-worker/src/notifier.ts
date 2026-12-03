export interface Notifier {
  send(text: string, opts: { silent: boolean }): Promise<number | null>;
  edit(messageId: number, text: string): Promise<void>;
}

// Placeholder until the real Telegram client (Task 3) replaces it.
export const noopNotifier: Notifier = {
  async send() { return null; },
  async edit() {},
};

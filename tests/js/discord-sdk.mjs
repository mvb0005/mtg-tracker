// Discord's SDK as far as activity.js needs it to sign in (tests/js/lobby.test.mjs).
export const Events = {};
export class DiscordSDK {
  instanceId = 'i-1';
  commands = { authorize: async () => ({ code: 'c' }), authenticate: async () => {} };
  async ready() {}
  async subscribe() {}
}

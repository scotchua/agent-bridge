export type CardCount = number

declare module 'claude-code' {
  interface PluginState {
    'agent-bridge-approvals': { cards: CardCount }
  }
}

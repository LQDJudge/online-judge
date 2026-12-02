export const DEFAULT_COMMAND_TIMEOUT = 60;
export const MAX_COMMAND_TIMEOUT = 120;

export function commandTimeout(value) {
  if (value === undefined) return DEFAULT_COMMAND_TIMEOUT;
  if (typeof value !== 'number' || !Number.isFinite(value) || value <= 0) throw new Error('Command timeout must be a positive finite number');
  return Math.min(value, MAX_COMMAND_TIMEOUT);
}

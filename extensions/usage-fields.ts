// Usage fields shared by setup's settings check and the usage-file writer. Keep them in step with usage_files.py.

export const DEFAULT_LOGIN_EXPIRY_WARN_DAYS = 7;

/** A setting that counts seconds or days: a whole number from 0, or null. */
export function wholeSetting(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : null;
}

const ISO_UTC_RE = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d{1,9})?Z$/;

export function validSignInExpiresAt(value: unknown): value is string {
  if (typeof value !== "string") return false;
  const match = ISO_UTC_RE.exec(value);
  if (!match) return false;
  const [, y, m, d, h, min, s] = match.map(Number);
  if (y < 1) return false;
  const dt = new Date(0);
  dt.setUTCFullYear(y, m - 1, d);
  dt.setUTCHours(h, min, s, 0);
  return (
    dt.getUTCFullYear() === y &&
    dt.getUTCMonth() === m - 1 &&
    dt.getUTCDate() === d &&
    dt.getUTCHours() === h &&
    dt.getUTCMinutes() === min &&
    dt.getUTCSeconds() === s
  );
}

export function hasFigure(value: unknown): value is number {
  return typeof value === "number" && value >= 0 && value <= 100;
}

export function reserveTable(value: unknown): { seconds: number; percent: number }[] | null {
  if (!Array.isArray(value) || !value.length) return null;
  const table = [];
  const seen = new Set<number>();
  for (const row of value) {
    if (!row || typeof row !== "object" || Object.keys(row).length !== 2) return null;
    const { seconds, percent } = row;
    if (!Number.isSafeInteger(seconds) || seconds <= 0 || seen.has(seconds) || !hasFigure(percent)) return null;
    seen.add(seconds);
    table.push({ seconds, percent });
  }
  return table;
}

function plain(value: unknown, limit: number): value is string {
  return (
    typeof value === "string" && !!value.trim() && [...value].length <= limit && !/[\p{Cc}\p{Cf}\p{Cs}]/u.test(value)
  );
}

/** Pi's thinking levels, in Pi's order. */
const EFFORTS = ["off", "minimal", "low", "medium", "high", "xhigh", "max"];

const positive = (value: unknown): value is number => Number.isSafeInteger(value) && (value as number) > 0;

export type ModelSpec = { id: string; efforts: string[]; contextWindow: number; maxTokens: number };

/** The valid entries of a `modelSpecs` list: each model's id, the thinking levels Pi accepts for it (at least one, each
 * once), and its context window and output limit as positive whole numbers. Null when no entry is valid. */
export function modelSpecs(value: unknown): ModelSpec[] | null {
  if (!Array.isArray(value)) return null;
  const specs: ModelSpec[] = [];
  for (const entry of value) {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) continue;
    const { id, efforts, contextWindow, maxTokens } = entry as Record<string, unknown>;
    if (
      plain(id, 128) &&
      Array.isArray(efforts) &&
      efforts.length > 0 &&
      efforts.every((effort) => typeof effort === "string" && EFFORTS.includes(effort)) &&
      new Set(efforts).size === efforts.length &&
      positive(contextWindow) &&
      positive(maxTokens)
    )
      specs.push({ id, efforts: [...efforts], contextWindow, maxTokens });
  }
  return specs.length ? specs : null;
}

const ACCOUNT_RE = /^[a-z0-9-]{1,32}:[0-9a-f]{32}$/;

export function validAccount(value: unknown): value is string {
  return typeof value === "string" && ACCOUNT_RE.test(value);
}

export function usageFields(pool: Record<string, unknown>): Record<string, unknown> {
  const { account, scope, plan, computer, signInExpiresAt } = pool;
  const reserve = reserveTable(pool.reserve);
  return {
    ...(validAccount(account) ? { account } : {}),
    ...(typeof scope === "string" && /^[A-Za-z0-9._-]{1,64}$/.test(scope) ? { scope } : {}),
    ...(plain(plan, 64) ? { plan } : {}),
    ...(plain(computer, 128) ? { computer } : {}),
    ...(reserve ? { reserve } : {}),
    ...(validSignInExpiresAt(signInExpiresAt) ? { signInExpiresAt } : {}),
  };
}

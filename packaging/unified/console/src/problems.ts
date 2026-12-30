/** What a failed request means to the sensor's owner: what happened and what to do next.
 *  Status codes, exception names and JSON never reach the page. */
type Issue = {type?: string; loc?: unknown[]; ctx?: Record<string, unknown>};

const NO_ANSWER = 'The sensor did not answer. Check its power and your network connection, then try again.';
const TOO_SLOW = 'The sensor took too long to answer. Wait a moment, then try again.';
const BUSY = 'The sensor could not finish this. Wait a moment and try again. If it keeps failing, restart the sensor.';

/** 'max_seconds' becomes 'Max seconds', 'ssid' becomes 'SSID'. */
function fieldName(issue: Issue) {
  const name = [...(issue.loc || [])].reverse().find(part => typeof part === 'string' && part !== 'body');
  if (typeof name !== 'string') return 'One of the values';
  const words = name.replace(/_/g, ' ').replace(/\b(ssid|ip|dns|id|ca|pem|url|utc|nai|mcc|mnc|nts|csr|p12)\b/gi, word => word.toUpperCase()).trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

function issueText(issue: Issue) {
  const name = fieldName(issue), ctx = issue.ctx || {};
  switch (issue.type) {
    case 'missing': return `${name} is needed.`;
    case 'string_too_short': return `${name} needs at least ${ctx.min_length} character${ctx.min_length === 1 ? '' : 's'}.`;
    case 'string_too_long': return `${name} can have at most ${ctx.max_length} characters.`;
    case 'greater_than_equal': return `${name} must be ${ctx.ge} or more.`;
    case 'less_than_equal': return `${name} must be ${ctx.le} or less.`;
    case 'too_short': return `${name}: add at least ${ctx.min_length}.`;
    case 'too_long': return `${name}: use at most ${ctx.max_length}.`;
    case 'int_type': case 'int_parsing': case 'float_type': case 'float_parsing': case 'int_from_float': return `${name} must be a number.`;
    // A rule the sensor wrote itself: its text is already a sentence for people.
    case 'value_error': return ctx.error && typeof ctx.error === 'string' ? sentence(ctx.error) : `${name} is not valid. Check it and try again.`;
    default: return `${name} is not valid. Check it and try again.`;
  }
}

/** Capital at the front; the rest of the sensor's own wording stays. */
export function sentence(text: string) {
  const clean = text.trim();
  return clean ? clean.charAt(0).toUpperCase() + clean.slice(1) : clean;
}

/** The text for a reply that is not a success. `detail` is the reply's own explanation, when it has one. */
export function problemText(status: number, detail: unknown): string {
  if (typeof detail === 'string' && detail.trim() && detail !== 'Not Found' && detail !== 'Method Not Allowed' && detail !== 'Internal Server Error') return sentence(detail);
  if (Array.isArray(detail) && detail.length) return [...new Set(detail.slice(0, 3).map(item => issueText(item && typeof item === 'object' ? item : {})))].join(' ');
  if (status === 401) return 'Sign in again to continue.';
  if (status === 403) return 'The sensor refused this. Reload the page and sign in again.';
  if (status === 404 || status === 405) return 'This sensor’s software does not have this function.';
  if (status === 413) return 'This is too large for the sensor to accept.';
  if (status === 504) return TOO_SLOW;
  if (status === 502 || status === 503) return 'The sensor is busy or still starting. Wait a moment, then try again.';
  return BUSY;
}

/** The text for a request that got no reply. Browsers word these differently ('Failed to fetch', 'Load failed'). */
export function networkText(error: unknown): string {
  const name = (error as {name?: string})?.name;
  return name === 'TimeoutError' || name === 'AbortError' ? TOO_SLOW : NO_ANSWER;
}

/** Whether asking again can help: no reply, or a sensor that is busy. Not a request it refused. */
export function worthRetrying(error: unknown): boolean {
  const status = (error as {status?: number})?.status;
  return status === undefined || status === 0 || status >= 500;
}

/** For data that is read again every few seconds: a busy sensor misses one now and then, and that is not worth an alarm.
 *  True when the failure should be shown: the second in a row, or one that will not pass by itself. */
export function missed(count: {current: number}, error: unknown): boolean {
  count.current++;
  return count.current > 1 || !worthRetrying(error);
}

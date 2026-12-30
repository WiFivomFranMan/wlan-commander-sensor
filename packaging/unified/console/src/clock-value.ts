// Date.parse normalizes some invalid calendar dates; compare the UTC round trip.
export function parseManualUTC(value: string): number {
  if (!/^(20[2-9]\d)-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$/.test(value)) throw new Error('Use UTC as YYYY-MM-DDTHH:MM:SS.');
  const canonical = value.length === 16 ? value + ':00' : value;
  const utc = Date.parse(canonical + 'Z');
  if (!Number.isFinite(utc) || utc < Date.UTC(2026, 0, 1) || utc >= Date.UTC(2100, 0, 1) || new Date(utc).toISOString().slice(0, 19) !== canonical)
    throw new Error('Enter a valid UTC date and time from 2026 through 2099.');
  return utc;
}

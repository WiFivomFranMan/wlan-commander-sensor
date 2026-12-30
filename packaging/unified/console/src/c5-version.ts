/** What an ESP32-C5 board has on it, against what this sensor would write. The updater (wc_c5_updater.py) checks it again. */
type Data = Record<string, any>;
/** The phase of a job that the updater refused because the board has a newer version. */
export const REFUSED = 'Nothing was written';

function numbers(version: unknown): number[] | null {
  const found = typeof version === 'string' && /^(20\d{2})\.(\d{1,2})\.(\d{1,3})(\+[0-9A-Za-z.]{1,40})?$/.exec(version);
  return found ? found.slice(1, 4).map(Number) : null;
}

export type BoardVersion = {text: string; newer?: string};

/** One sentence for the chosen board. `newer` is its version when the one here is older: then the owner is asked.
 *  `last` is its last job. A board that says no version is judged by its flash, so a refusal there names the version. */
export function boardVersion(board: Data | undefined, ours: unknown, last?: Data): BoardVersion | null {
  if (!board || board.busy || !numbers(ours)) return null;
  const found = last?.phase === REFUSED && !numbers(board.info?.version) ? last.board_version : null;
  const has = found || board.info?.version, [now, here] = [numbers(has), numbers(ours)!];
  if (!board.info && !found) return {text: `This board did not say what is on it. It gets the all-in-one firmware ${ours}, which is experimental and replaces any other firmware.`};
  if (!now) return {text: `This board does not say its version. It gets ${ours}.`};
  const at = now.findIndex((n, i) => n !== here[i]);
  if (at < 0) return {text: `This board already has ${ours}. Updating writes the same version again.`};
  if (now[at] < here[at]) return {text: `This board has ${has}. It gets ${ours}.`};
  return {newer: has, text: `This board has the newer version ${has}. This sensor only has ${ours}, which is older.`};
}

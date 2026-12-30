/** Read the physically displayed enrollment code without keeping it in the URL. */
export function takeSetupCode(location: Pick<Location, 'hash' | 'pathname' | 'search'>,
                              history: Pick<History, 'replaceState'>): string | null {
  if (!location.hash.startsWith('#setup=')) return null;
  const code = new URLSearchParams(location.hash.slice(1)).get('setup');
  // Remove even a malformed enrollment fragment before API calls or navigation.
  history.replaceState(null, '', location.pathname + location.search);
  return code && /^[A-Z2-7]{26}$/.test(code) ? code : null;
}

/** The code as typed or pasted: the screens show it in groups, so spaces, dashes and case do not matter. */
export function readSetupCode(typed: string): {code: string; problem: string} {
  const code = typed.replace(/^\s*code:/i, '').replace(/[\s\u2010-\u2015-]/g, '').toUpperCase();
  if (/[0189]/.test(code)) return {code, problem: 'The setup code never contains 0, 1, 8 or 9. Look again for the letters O, I, L or B.'};
  if (/[^A-Z2-7]/.test(code)) return {code, problem: 'The setup code has only letters and the digits 2 to 7.'};
  if (code.length !== 26) return {code, problem: `The setup code has 26 characters; this has ${code.length}.`};
  return {code, problem: ''};
}

/** Why the sensor would refuse this password, or '' when it is fine. The same rule as wc_identity.set_password. */
export function passwordProblem(password: string, confirm: string): string {
  if ([...password].length < 8) return 'Choose a password of at least 8 characters.';
  if ([...password].length > 128) return 'Choose a password of at most 128 characters.';
  if (/[:\r\n\0]/.test(password)) return 'Choose a password without a colon (:).';
  return password === confirm ? '' : 'The two passwords are not the same.';
}

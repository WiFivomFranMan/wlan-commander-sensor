/** The Wi-Fi page's sentences, and what it may do by itself. No browser needed, so tests/wifi.test.mjs reads all of it. */
type Data = Record<string, any>;
export type Told = {title: string; text: string; tone: 'busy' | 'good' | 'bad' | 'ask'; steps?: string[]};

const quoted = (name: unknown) => `“${name}”`;
/** How long an owner may wait at most: joining, an address, five minutes to open the page again, and the way back. */
export const LONGEST = 'about 7 minutes';
export const CABLES = ['usb', 'ethernet', 'bluetooth', 'screen'];

const WHY: Record<string, (name: string) => string> = {
  password: name => `${name} did not accept the password. Check capital letters, a space at its end, and whether it is the password of this network.`,
  'likely-password': name => `${name} did not let the sensor in. Most likely the password is wrong: check capital letters, a space at its end, and whether it is the password of this network. Otherwise the signal may be too weak, or the network accepts only devices it knows.`,
  'not-found': name => `${name} was not found. It may be out of range, on a channel this radio cannot use, or spelled differently: capital letters and spaces count.`,
  refused: name => `${name} did not let the sensor in. The signal may be too weak, or the network accepts only devices it knows.`,
  'no-address': name => `${name} let the sensor in but gave it no address. Look at the router: its address service (DHCP) may be off or full.`,
  'not-confirmed': name => `The sensor was on ${name}, but nobody opened this page there within 5 minutes, so it could not know that you can reach it.`,
  lost: name => `${name} went away again after the sensor had joined it.`,
  cancelled: () => 'You stopped the change.',
  stopped: () => 'The change was interrupted.',
  enterprise: name => `${name} asks for a user name or a certificate. This sensor cannot join such a network. Use one with a single password.`,
  old: name => `${name} uses WEP, an old protection that is no longer safe. This sensor cannot join it. Change the router to WPA2 or WPA3.`,
  'needs-password': name => `${name} has a password, and none was given.`,
  'no-password': name => `${name} is an open network, and a password was given. Join it without one.`,
};
export const why = (reason: unknown, name: unknown) => (WHY[String(reason)] || WHY.stopped)(quoted(name));

/** What the network said about the Internet. */
export function internetText(state: unknown): string {
  if (state === 'sign-in') return 'It asks visitors to sign in on a web page first. The sensor cannot do that, so it has no Internet there. You can use the sensor only if this network lets devices reach each other, and many guest networks do not.';
  if (state === 'no') return 'It has no Internet access. The sensor works without; only updates and online services do not.';
  return '';
}

/** The change of network, for the notice on every page. `reachable`: the last question to the sensor was answered. */
export function changeText(change: Data | null | undefined, reachable: boolean, address: string): Told | null {
  if (!change) return null;
  const name = quoted(change.name), before = change.previous ? quoted(change.previous) : '';
  const otherwise = before ? `If it does not work, the sensor goes back to ${before} by itself.` : 'If it does not work, the sensor has no Wi-Fi, as before. The USB cable still works.';
  if (change.under_way && !reachable) return {title: `The sensor is moving to ${name}`, tone: 'busy',
    text: 'This page cannot reach it at the moment. That is expected.', steps: [
      ...(change.from === 'tailscale' ? ['This page comes back by itself when the new network has Internet access. The sensor then keeps that network.']
        : [`Connect this device to ${name} too.`, `Open ${address} and sign in. The sensor then keeps the new network.`]),
      before ? `Nothing after ${LONGEST}? Then the sensor went back to ${before}. Look for it there.` : `Nothing after ${LONGEST}? Then the sensor has no Wi-Fi, as before. The USB cable still works.`]};
  switch (change.state) {
    case 'starting': case 'joining': return {title: `Joining ${name}…`, tone: 'busy', text: `This takes up to a minute. ${otherwise}`};
    case 'address': return {title: `Joined ${name}, waiting for an address…`, tone: 'busy', text: 'The router gives the sensor its address now.'};
    case 'joined': return change.confirm === 'ask'
      ? {title: `The sensor is on ${name}. Keep it?`, tone: 'ask', text: [change.address ? `Its address there is ${change.address}.` : '', internetText(change.internet),
        `Try it: connect a phone or computer to ${name} and open ${address}. Without an answer the sensor ${before ? `goes back to ${before}` : 'leaves it'} in ${minutes(change.seconds_left)}.`].filter(Boolean).join(' ')}
      : {title: `The sensor is on ${name}`, tone: 'busy', text: 'This page reached it there, so the sensor keeps this network…'};
    case 'kept': return {title: `The sensor is now on ${name}`, tone: 'good', text: [`You find it at ${address}${change.address ? ` or https://${literal(change.address)}/` : ''}.`, internetText(change.internet)].filter(Boolean).join(' ')};
    case 'returning': return {title: before ? `Going back to ${before}…` : 'Leaving the network…', tone: 'busy', text: why(change.reason, change.name)};
    case 'returned': return {title: before ? `The sensor is back on ${before}` : 'The sensor is not on a Wi-Fi network', tone: 'bad', text: why(change.reason, change.name)};
    default: return null;
  }
}
const literal = (address: string) => address.includes(':') ? `[${address}]` : address;
export function minutes(seconds: unknown): string {
  if (typeof seconds !== 'number') return 'a few minutes';
  const whole = Math.ceil(seconds / 60);
  return whole <= 1 ? 'less than a minute' : `about ${whole} minutes`;
}

/** What Join will do, said before it is pressed. */
export function beforeJoin(status: Data, name: string): string[] {
  const before = status.saved ? quoted(status.saved.name) : '', cable = CABLES.includes(status.arrived);
  const back = before ? `it goes back to ${before} by itself. The same happens when it is switched off and on.` : 'it is without Wi-Fi again, as it is now.';
  return [
    before ? `The sensor leaves ${before} and joins ${quoted(name)}. ${before} is kept until the new network works.` : `The sensor joins ${quoted(name)}.`,
    cable ? 'This page stays connected, because you do not reach the sensor over Wi-Fi.'
      : status.arrived === 'tailscale' ? 'You reach the sensor through Tailscale. This page loses it for a minute or two and comes back by itself, if the new network has Internet access.'
      : `This page then loses the sensor. Connect this device to ${quoted(name)} too, open ${status.address} and sign in: that tells the sensor to keep the new network.`,
    `If the password is wrong or the network gives no address${cable ? '' : ', or if this page does not reach the sensor there within 5 minutes'}, ${back}`];
}

const WAYS: Record<string, string> = {wifi: 'Wi-Fi', usb: 'the USB cable', ethernet: 'Ethernet', bluetooth: 'Bluetooth', tailscale: 'Tailscale', screen: 'the sensor’s own screen'};
export const way = (kind: unknown) => WAYS[String(kind)] || 'another connection';
/** A connection that stays while the Wi-Fi changes, for an owner who came over the one that does not. */
export function betterWay(status: Data): {before: string; url: string; after: string} | null {
  if (CABLES.includes(status.arrived)) return null;
  const other = (status.connections || []).find((c: Data) => c.kind === 'ethernet') || (status.connections || []).find((c: Data) => c.kind === 'usb');
  if (!other) return null;
  return {before: other.kind === 'usb' ? 'The USB cable is connected too. On the computer or phone at its other end, open' : 'The sensor is on Ethernet too. Open',
    url: `https://${literal(other.address)}/`, after: 'and change the network there: that page stays connected.'};
}

export function signalText(dbm: unknown): string {
  if (typeof dbm !== 'number') return '';
  return dbm >= -60 ? 'Strong signal' : dbm >= -70 ? 'Good signal' : dbm >= -78 ? 'Weak signal' : 'Very weak signal';
}
/** One line below a network's name in the list. */
export function networkLine(network: Data): string {
  const what = network.kind === 'open' ? (network.protection === 'Encrypted' ? 'No password, but encrypted' : 'Open: no password')
    : network.kind === 'enterprise' ? 'Asks for a user name or certificate: not supported here'
    : network.kind === 'old' ? 'WEP, no longer safe: not supported here' : `Password · ${network.protection}`;
  const bands: string[] = network.bands || [];
  return [what, signalText(network.signal_dbm), bands.length ? `${bands.join(' and ')} GHz` : '', network.access_points > 1 ? `${network.access_points} access points` : ''].filter(Boolean).join(' · ');
}
/** A new sensor that hangs on its USB cable. One on Ethernet needs no Wi-Fi and is not told to choose one. */
export const needsNetwork = (status: Data) => !!status.supported && !!status.radio && !status.saved && !(status.connections || []).some((c: Data) => c.kind === 'ethernet');
/** Why a network that other devices see can be missing from the list. */
export function channelRules(country: unknown): string {
  const name = typeof country === 'string' && /^[A-Z]{2}$/.test(country) ? new Intl.DisplayNames(['en'], {type: 'region'}).of(country) : '';
  return name ? `It follows the channel rules for ${name}; a network on a channel that is not allowed there does not appear.` : 'It has no country set, so some 5 GHz networks may be missing.';
}
export const joinable = (network: Data) => network.kind === 'open' || network.kind === 'password';

/** Why the sensor would refuse this, or ''. The same rules as wc_management.check. */
export function joinProblem(name: string | null, password: string): string {
  const size = (text: string) => new TextEncoder().encode(text).length;
  if (name !== null && !name.trim()) return 'Type the name of the network.';
  if (name !== null && size(name) > 32) return 'This name is too long. A Wi-Fi name has at most 32 characters; letters with accents and signs count as two or more.';
  if (!password) return '';
  if (password.includes('"')) return 'This password has a double quote (") in it. The sensor cannot use that; change the password of the network, or use another network.';
  if (size(password) < 8 || size(password) > 63) return 'A Wi-Fi password has 8 to 63 characters.';
  return '';
}

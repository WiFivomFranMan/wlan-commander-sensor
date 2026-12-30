/* Upstream tools retain their interface and attribution. */
document.body.classList.add('wc-expert');
const header = document.createElement('nav');
header.className = 'wc-expert-return';
header.setAttribute('aria-label', 'Return to Commander');
const back = document.createElement('a');
back.href = '/#/dashboard';
back.textContent = '← WLAN Commander';
const note = document.createElement('span');
note.textContent = 'Expert view · radio and service controls remain in Commander';
header.append(back, note);
document.body.prepend(header);

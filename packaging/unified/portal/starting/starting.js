// Open the console when the sensor answers. A timed page refresh is not enough: a browser does not
// reload an address with a fragment that way, and the setup QR code is such an address.
setInterval(async () => {
  try {
    const reply = await fetch('/api/v2/commander/setup/state', {cache: 'no-store'});
    if (reply.ok) location.reload();
  } catch { /* still starting */ }
}, 3000);

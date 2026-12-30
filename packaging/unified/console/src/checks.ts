/** One line above a ping, traceroute or DNS answer: did it work? */
export function checkText(result: {kind?: string; target?: string; exit_code?: number; output?: string; dns_status?: string | null}): {ok: boolean; text: string} {
  const {kind, target = 'the target', exit_code = 0, output = '', dns_status} = result;
  if (/name or service not known|temporary failure in name resolution|not known|unknown host/i.test(output)) return {ok: false, text: `The name ${target} was not found. Check the spelling and the sensor’s DNS server.`};
  // ping has no better word for it when no DNS server can be reached.
  if (/: system error/i.test(output)) return {ok: false, text: `The sensor could not look up the name ${target}. Its network may have no Internet connection.`};
  if (kind === 'dns') {
    if (exit_code !== 0 || (dns_status && !['NOERROR', 'NXDOMAIN'].includes(dns_status))) return {ok: false, text: 'The DNS server did not give an answer. Check the sensor’s network and Internet connection.'};
    return output.trim() ? {ok: true, text: `${target} was found.`} : {ok: false, text: `There is no DNS record for ${target}.`};
  }
  if (/network is unreachable/i.test(output)) return {ok: false, text: 'The sensor has no network connection to that address.'};
  if (kind === 'ping') return exit_code === 0 ? {ok: true, text: `${target} answered.`} : {ok: false, text: `${target} did not answer. It may be off, unreachable or set to ignore ping.`};
  return exit_code === 0 ? {ok: true, text: `Route to ${target}. A line with * is a router that did not answer.`} : {ok: false, text: `The route to ${target} could not be traced.`};
}

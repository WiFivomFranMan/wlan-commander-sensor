# Taking part
**Questions and faults:** open an issue. Say which board, which Wi-Fi card, which version (web page, or `cat /etc/wlan-commander-release`),
what you did, what you expected, what happened. Take out names, addresses and passwords first. Never attach a capture of a real network.

**A security problem:** please don't open a public issue. Use "Report a vulnerability" under Security on GitHub, or the contact on
[wlancommander.com/support](https://wlancommander.com/support/).

## A change
1. Small and one topic. For something big, ask in an issue first.
2. Say what you tried it on: tests only, or a real sensor, and which one. "Not tried on a sensor" is a fine answer.
3. Run `.venv/bin/python tools/test.py` (set up once: [AGENTS.md](AGENTS.md#testing)). Add a test when you repair a fault, and see it fail without your repair.
4. Used an AI? Good. Say so, and send only what you have read and understood yourself.
5. No secrets, no real network names, MAC addresses, serial numbers or places, also not in tests. Use `00:00:5e:00:53:xx`, `192.0.2.x` and invented names.
6. **Commits show your e-mail address for ever.** Use GitHub's no-reply address.
7. Fill in the form of the pull request. Pictures without location data, and without labels that show addresses or serial numbers.
8. With a change you agree that it is under the licence of the file it changes; new files are MIT.

## A new board
Open an issue first. A board needs more than what is here: a kernel that knows it, a start loader and a place in the image builder. So we can only take a board that somebody owns and
goes on testing. What helps us: the exact name and revision, the maker's documents, `lspci -nn`, `lsusb`, and `cat /proc/device-tree/compatible | tr '\0' '\n'`, with serial numbers and addresses taken out.

## How text reads here
The reader is a stranger, years from now. `python3 tools/check-text.py` looks for the usual mistakes and runs with the tests.
- **A comment says why, not what and not when.** Good: "FAT has no journal, so write in place." Not: "Fixed on the 4th after the test on my board."
- **Numbers yes, diary no.** "A scan takes 3.8 s" helps. The date, the device on your desk and the failed tries belong in the commit message.
- **No TODO.** Do it, or open an issue.
- **No praise.** Say what it does and what it doesn't.
- **Each thing is explained once.** Everywhere else, point to it.
- **What was not tested is said**, in the change and in the document.
- A test's name is the sentence that would be wrong if it failed.
- When you prove a comment wrong, correct it in the same change.

## What happens to a change
The maintainer takes it into the build source, tests it on the boards, and it comes with a later image. This repository is filled from there
with each release, so your change may show up in another form. Your name stays with it.

**Not taken:** anything that disturbs other people's networks, guesses passwords, breaks encryption, or gets around a maker's protection.

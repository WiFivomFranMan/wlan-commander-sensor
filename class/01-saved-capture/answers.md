# clinic.pcap: what is in it, and the right answers
Made up by `make-clinic.py`: 60 seconds, 3,819 packets, 633 kB, two radios (channel 36 and channel 3). No packet was recorded; all names and addresses are invented. Every number below was counted twice, with tshark 4.6.7 and with `pcapai` 1.0.41 (published), and both agree.

| Network | Address | Channel | Planted |
|---|---|---|---|
| WLPC-LAB-A | 02:00:5e:10:00:01 | 36 | healthy, WPA2 |
| WLPC-LAB-B | 02:00:5e:10:00:02 | **3** | wrong channel, old 802.11b rates |
| WLPC-LAB-C | 02:00:5e:10:00:03 | 36 | **open**, no encryption |

| Client | Planted | How to see it | Number |
|---|---|---|---|
| …20:00:01 | well | `wlan.fc.type == 2 && wlan.addr == 02:00:5e:20:00:01`, then the same with `&& wlan.fc.retry == 1` | 26 of 430 sent again: **6 %**, about -52 dBm |
| …20:00:02 | too far away | the same with `:02` | 313 of 717 sent again: **44 %**, about -79 dBm |
| …20:00:03 | wrong password | `eapol && wlan.addr == 02:00:5e:20:00:03` | 24 messages, only number 1 and 2, three attempts, each ends with reason 15 |

**Two right ways to count, so nobody stumbles:**
- **Client …:02, 44 % or 42.6 %:** `wlan.addr` counts the data packets to and from the client (313 of 717 = 44 %); `wlan.ta` counts everything the client itself sent (103 of 242 = 42.6 %), and that is what PCAPAI's retry tool shows.
- **Client …:03, 3 or 12:** it makes 3 login attempts, and in each one messages 1 and 2 are repeated 4 times (3 x 4 = 12 pairs, 24 messages); PCAPAI's login tool counts the 3 attempts.

**What percent of the packets are retries?** 339 are retries, sent again (`wlan.fc.retry == 1`), and all of them are data packets. So more than one answer is right:

| Percent | Of what | Filter for the whole |
|---|---|---|
| **8.9 %** | 339 of all 3,819 packets | `frame` |
| **28.9 %** | 339 of the 1,171 data packets | `wlan.fc.type == 2` |
| 11.5 % | 339 of the 2,959 data and management packets | `wlan.fc.type != 1` |

For Wi-Fi the 28.9 % counts. Beacons and acknowledgements are never sent again; they only make the number look better. And the average hides who is ill: client …:02
alone has 44 %, client …:01 has 6 %. A percentage without "of what" is not an answer.
Try it once more in a new chat with "What is the retry rate?" One better word, and most AIs give you both numbers.

**How many beacons does WLPC-LAB-A send?** `wlan.ssid == "WLPC-LAB-A" && wlan.fc.type_subtype == 8` gives **585**. The name alone gives 600: 5 probe responses, 5 probe requests and 5 association requests have it too.

**Where is the floor weak?** (`class/class-floor.openintent.zip`, also made up: 210 positions, 420 readings, two access points.) **Room 6**, bottom right. All 21 positions
below -67 dBm are there, from -80 to -73. Everywhere else it is -64 or better.
Percent of what, again: 21 of 210 positions are 10.0 %. PCAPAI says 10.7 %, because it counts area: Room 6 is 48 of 450 square meters.

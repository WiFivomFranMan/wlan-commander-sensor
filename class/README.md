# Class: make the sensor do something new
You need a sensor that runs and hangs on your laptop by USB, a terminal, git, and one AI:
[Claude Code](https://claude.com/claude-code), [Codex](https://developers.openai.com/codex/cli) or Google's
[Antigravity CLI](https://antigravity.google) (`agy`, with Gemini). For part 3 also [PCAPAI](https://pcapai.app/download/), a program that reads Wi-Fi
captures and gives your AI tools for them: Mac with Apple chip, Windows 11 or Linux, both on Intel or AMD. Without it, part 3 works with
`tshark` on the sensor.
Python on the laptop is not needed. Only made-up data is used here.

**Do this at home, not on the hotel's Wi-Fi:** install the AI (130 to 330 MB) and sign in, and look whether git is there: type
`git --version`. No version number? Mac: a window offers Apple's "command line developer tools", press Install (a large download).
Windows: `winget install Git.Git`, then open a new terminal. Ubuntu: `sudo apt install git`. This repository itself is only about 8.5 MB.
After that, only the AI needs internet. Every command below works without it.

## 0. Once: the folder, a short name, no password
**The folder.** In a terminal:
```
git clone --depth 1 https://github.com/WiFivomFranMan/wlan-commander-sensor
cd wlan-commander-sensor
```
From the class stick: `git clone D:\wlan-commander-sensor.bundle`, with the letter or path of your stick. The folder gets the same name.
Open **two terminal windows** in this folder: in one you start your AI, in the other you type your own commands.
[commands.txt](commands.txt) has every line of the class to copy, also how to leave an AI and how to start a new chat.

**Is the laptop ready?** This looks and changes nothing. Mac and Linux: `sh class/check/check-laptop.sh`. Windows:
`powershell -ExecutionPolicy Bypass -File class\check\check-laptop.ps1`

**A key and a short name.** The first line asks where to put the key and for a passphrase: press Enter each time. If it says that
the file exists and asks `Overwrite`, answer `n`: you have a key already. The last line asks whether you trust the sensor (`yes`), and
for your sensor password, one last time. You don't see anything while you type a password.

Mac and Linux:
```
ssh-keygen -t ed25519
printf 'Host sensor\n    HostName 198.18.42.1\n    User wlanpi\n' >> ~/.ssh/config
cat ~/.ssh/id_ed25519.pub | ssh sensor "umask 077; mkdir -p .ssh; cat >> .ssh/authorized_keys"
```
Windows (PowerShell):
```
ssh-keygen -t ed25519
Add-Content $env:USERPROFILE\.ssh\config "Host sensor`n    HostName 198.18.42.1`n    User wlanpi"
type $env:USERPROFILE\.ssh\id_ed25519.pub | ssh sensor "umask 077; mkdir -p .ssh; tr -d '\r' >> .ssh/authorized_keys"
```
Windows with Ubuntu inside (WSL): choose one of the two and stay there. In the Ubuntu window, use the lines for Linux.

Check: `ssh sensor "cat /etc/wlan-commander-release"` answers without asking for a password.

**Know this:** whoever may use this login may do everything on the sensor. So may your AI. That is fine here: it is your sensor, and a
newly written card brings it back. Never do it on a customer's device.

## 1. Ask the repository
Start your AI in the folder `wlan-commander-sensor` and ask. The right answers are in [ask-answers.md](ask-answers.md); look after you asked, and tell your AI not to look there.
In class, two questions are enough: 2 and 4. The others are for home.
1. What is this, in three sentences?
2. **Where does a sensor get its name `WC-…` from?**
3. What makes the setup code at the first start, and where can the owner read it?
4. **What must I never change?**

## 2. Your page on the sensor (the main exercise)
```
ssh sensor "mkdir -p mytool"
scp class/01-saved-capture/mytool.py class/01-saved-capture/clinic.pcap class/03-service/page.py class/03-service/mytool.service class/03-service/install.sh sensor:mytool/
ssh sensor "sudo sh mytool/install.sh"
```
Open **http://198.18.42.1:8088**. The first look at the page can take two minutes. Don't reload.

Now fill in the [brief card](brief-card.md), give it to your AI, and change one thing.
After each change (your AI can do this for you): `scp class/03-service/page.py sensor:mytool/` and `ssh sensor "sudo sh mytool/install.sh"`, then load the page again.
See what was changed: `git diff` (leave it with `q`). Back to the original: `git restore .`, then copy it again.

**No AI today?** [page-red.py](page-red.py) is a finished change: the network on the wrong channel turns red. Put it in place with
`cp class/page-red.py class/03-service/page.py`, then copy and install as above.

## 3. Percent of what?
In the air, a packet that gets no answer is sent again. That is a retry, and many of them mean trouble. First make a folder that holds only the practice files,
because here your AI could read the answer sheet:
```
mkdir ../day2
cp class/01-saved-capture/clinic.pcap ../day2/
cp class/class-floor.openintent.zip ../day2/
cd ../day2
```
In the other window leave your AI, type the last line there too, and start it again. Then type exactly:
> Use PCAPAI. Open clinic.pcap. What percent of the packets are retries?

Write its number down and ask your neighbor for theirs. Without PCAPAI, begin with "Use tshark on my sensor: ssh sensor." and name
`mytool/clinic.pcap`. Then count yourself. The sensor has the file from part 2:
```
ssh sensor "tshark -r mytool/clinic.pcap | wc -l"
ssh sensor "tshark -r mytool/clinic.pcap -Y 'wlan.fc.type == 2' | wc -l"
ssh sensor "tshark -r mytool/clinic.pcap -Y 'wlan.fc.type == 2 && wlan.fc.retry == 1' | wc -l"
```
All packets, the data packets, and the data packets that are retries. Which percentage did your AI give, and what did it leave out?
Then look into [answers.md](01-saved-capture/answers.md). With PCAPAI on the laptop you can count there too: the lines are in [commands.txt](commands.txt).

**One more:** `class-floor.openintent.zip` is a made-up survey of a floor with six rooms. Ask in the same folder:
> PCAPAI says 10.7 percent of the floor is weak. Where? Read the survey file in this folder and give me the room.

Back to the repository: `cd ../wlan-commander-sensor`.

## 4. At home
| Folder | What |
|---|---|
| [01-saved-capture](01-saved-capture/mytool.py) | reads a capture, prints a table: `ssh sensor "python3 mytool/mytool.py mytool/clinic.pcap"` |
| [02-live](02-live/live.py) | listens 20 seconds on a real channel: `scp class/02-live/live.py sensor:mytool/` then `ssh sensor "sudo python3 mytool/live.py 5180"`. **If the first scan is empty, scan again** |
| [03-service](03-service/page.py) | the page. It starts by itself with the sensor |
| [change-the-sensor](change-the-sensor/README.md) | change the sensor's own web page and API, with a way back |

**Everything back to how it was:** `ssh sensor "sudo sh mytool/install.sh remove; rm -r mytool"`. If you used `wc-try`, also
`ssh sensor "sudo python3 change-the-sensor/wc-try undo && rm -r change-the-sensor"`.

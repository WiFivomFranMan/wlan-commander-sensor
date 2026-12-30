# wc-try: change the sensor's own web page, with a way back
Example: a new address `/mine` on the sensor. In `packaging/unified/runtime/wc_portal.py`, find the line `@app.get('/')` near the end and put this above it:
```python
@app.get('/mine')
def mine():
    return PlainTextResponse('This sensor is mine.\n')


```
Then, from the folder of the repository:
```
scp -r class/change-the-sensor sensor:
scp packaging/unified/runtime/wc_portal.py sensor:change-the-sensor/
ssh sensor "sudo python3 change-the-sensor/wc-try use change-the-sensor/wc_portal.py"
```
After about ten seconds it says `It works: wc_portal.py`. Open `https://198.18.42.1/mine`.

| Command on the sensor | What |
|---|---|
| `sudo python3 change-the-sensor/wc-try status` | what is changed |
| `sudo python3 change-the-sensor/wc-try undo` | every original back |
| `python3 change-the-sensor/wc-try list` | the 13 files it takes |

**If your file is broken,** you see the error, and what was there before returns by itself. SSH is not touched by any of this.
**It refuses** when the sensor runs another version than these sources, or when a file on the sensor is not the original. Then get the
matching sources.
**An update of the sensor** brings the originals back. Keep your change here, in git.
**New addresses are open to everyone on the network** unless you add the login check, as the others have it: `_=Depends(_authorized)`.
The page people see after signing in is a React program (`packaging/unified/console`). Changing that needs Node.js and is not covered by `wc-try`.

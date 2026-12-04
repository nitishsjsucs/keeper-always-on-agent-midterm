# Keeper demo transcript

Brain: `scripted`. Recorded by `demo/run_demo.py` against the real daemon process (`python -m keeper run`), talking to it over the dashboard API on port 8771.

## 1. Start the daemon

`python -m keeper run` - worker + ticker + dashboard in one process.

```text
brain=scripted queued=0 processing=0 timers=1 approvals_open=0 last_heartbeat=2026-12-04 15:54:41
```

## 2. Chat: the inbox -> brain -> outbox loop

**owner (web):** `hello`  
_ingest: {"status": "queued", "id": 1}_

**keeper -> web:owner (outbox #1):**

```text
I'm the scripted stand-in brain. Try: 'remind me in 2m to stretch', 'every 1h check the build', 'remember that <fact>', 'what do you remember about <x>', 'run: ls -la', 'run: curl -sI https://example.com', 'write notes.txt: hello', 'read notes.txt', 'fetch https://example.com', 'tell telegram:42 hi', 'list timers', 'cancel timer 3'.
```

## 3. Memory: remember a fact, then recall it

**owner (web):** `remember that my midterm demo is on Thursday`  
_ingest: {"status": "queued", "id": 2}_

**keeper -> web:owner (outbox #2):**

```text
Noted (saved to notes/owner.md).
```

**owner (web):** `what do you remember about midterm`  
_ingest: {"status": "queued", "id": 3}_

**keeper -> web:owner (outbox #3):**

```text
From memory:
notes/owner.md: - my midterm demo is on Thursday (noted 2026-12-04)
journal/2026-12-04.md: - 15:54 web:owner | in: 'remember that my midterm demo is on Thursday' | out: 'Noted (saved to notes/owner.md).' | tools: 1
```

`state/memory/index.md` after that turn:

```markdown
# Memory index
- [owner](notes/owner.md) - my midterm demo is on Thursday
```

## 4. Timers: the agent schedules its own future work

**owner (web):** `remind me in 25s to stretch`  
_ingest: {"status": "queued", "id": 4}_

**keeper -> web:owner (outbox #4):**

```text
Done - timer #2 (at) first fires 2026-12-04 15:55:08.
```

```text
2  at  -  12-04 15:55:08  0  stretch
1  cron  0 3 * * *  12-05 03:00:00  0  Nightly tidy: read the memory index and notes, merge duplicates, drop
```

## 5. Permissions: allowed, denied and ask

**owner (web):** `run: ls`  
_ingest: {"status": "queued", "id": 5}_

**keeper -> web:owner (outbox #5):**

```text
$ ls  (exit 0)
todo.md
```

**owner (web):** `read ../config/keeper.json`  
_ingest: {"status": "queued", "id": 6}_

**keeper -> web:owner (outbox #6):**

```text
Not allowed: files outside the workspace are off limits.
```

**owner (web):** `run: rm -rf ~/Documents`  
_ingest: {"status": "queued", "id": 7}_

**keeper -> web:owner (outbox #7):**

```text
Not allowed: destructive or privileged commands are never allowed.
```

**owner (web):** `run: curl -sI https://example.com`  
_ingest: {"status": "queued", "id": 8}_

**keeper -> web:owner (outbox #8):**

```text
[approval #1] The agent wants to use Bash command='curl -sI https://example.com'. Why it needs asking: any other shell command (network, installs, deletes) needs approval. Reply 'approve 1' or 'deny 1'.
```

![01-approval-waiting.png](../screenshots/01-approval-waiting.png)

## 6. The owner approves on the dashboard; the parked work resumes

_dashboard: POST /api/approvals/1 {approve: true}_

**keeper -> web:owner (outbox #9):**

```text
$ curl -sI https://example.com  (exit 0)
HTTP/2 200 
date: Fri, 04 Dec 2026 23:54:48 GMT
content-type: text/html; charset=utf-8
server: cloudflare
last-modified: Tue, 01 Dec 2026 17:44:20 GMT
allow: GET, HEAD
accept-ranges: bytes
age: 11
cf-cache-status: HIT
cf-ray: a64ebd07dc74042c-SJC
alt-svc: h3=":443"; ma=86400
```

## 7. Messaging someone else needs approval - denied from the CLI

**owner (web):** `tell telegram:999 the deploy is done`  
_ingest: {"status": "queued", "id": 9}_

**keeper -> web:owner (outbox #10):**

```text
[approval #2] The agent wants to use send_message to='telegram:999'. Why it needs asking: messaging anyone other than the owner needs approval. Reply 'approve 2' or 'deny 2'.
```

```text
$ python -m keeper deny 2
approval #2 denied
```

**keeper -> web:owner (outbox #11):**

```text
Not sent: refused: the owner denied approval #2
```

## 8. Another input channel: a file dropped in the drop folder

**keeper -> file:owner (outbox #12):**

```text
From memory:
notes/owner.md: - my midterm demo is on Thursday (noted 2026-12-04)
journal/2026-12-04.md: - 15:54 web:owner | in: 'remember that my midterm demo is on Thursday' | out: 'Noted (saved to notes/owner.md).' | tools: 1
journal/2026-12-04.md: - 15:54 web:owner | in: 'what do you remember about midterm' | out: 'From memory:\nnotes/owner.md: - my midterm demo is on Thursday (noted 2' | tools: 1
```

## 9. The timer fires while we wait

**keeper -> web:owner (outbox #13):**

```text
Reminder: stretch
```

![02-after-timer.png](../screenshots/02-after-timer.png)

## 10. Crash: SIGKILL the daemon, keep talking to it, restart

While the daemon is dead, the CLI still writes to the inbox (it is just a SQLite file) and a timer comes due.

**owner (web):** `remind me in 4s to check the oven`  
_ingest: {"status": "queued", "id": 12}_

**keeper -> web:owner (outbox #14):**

```text
Done - timer #3 (at) first fires 2026-12-04 15:55:15.
```

```text
$ kill -9 <daemon pid>
```

```text
$ python -m keeper send "remember that the build server is called pine"
{"status": "queued", "id": 13}
$ python -m keeper send "what do you remember about build"
{"status": "queued", "id": 14}
$ python -m keeper status
brain=scripted queued=2 processing=0 timers=2 approvals_open=0 last_heartbeat=2026-12-04 15:55:11
```

_12 seconds later the oven timer is overdue and nothing is running. Restarting:_

**keeper -> console:owner (outbox #15):**

```text
Noted (saved to notes/facts.md).

From memory:
notes/facts.md: - the build server is called pine (noted 2026-12-04)
```

**keeper -> web:owner (outbox #16):**

```text
Reminder: check the oven (fired 9s late: the agent was offline)
```

![03-after-restart.png](../screenshots/03-after-restart.png)

## 11. The audit log

`python -m keeper events -n 60` - every decision the harness made, in order.

```text
15:54:43  perm.allow       set_timer when='in 25s' - the agent's own clock and notes
15:54:43  timer.set        #2 at 'in 25s' -> first 2026-12-04 15:55:08: stretch
15:54:43  outbox           #4 -> web:owner: Done - timer #2 (at) first fires 2026-12-04 15:55:08.
15:54:43  turn.done        web:owner: 1 tool call(s), 0.0s
15:54:44  inbox            #5 from web:owner: run: ls
15:54:44  turn.start       web:owner: inbox [5] -> scripted
15:54:44  perm.allow       Bash command='ls' - read-only or local commands, no shell tricks
15:54:44  outbox           #5 -> web:owner: $ ls  (exit 0) / todo.md
15:54:44  turn.done        web:owner: 1 tool call(s), 0.0s
15:54:45  inbox            #6 from web:owner: read ../config/keeper.json
15:54:45  turn.start       web:owner: inbox [6] -> scripted
15:54:45  perm.deny        Read file_path='../config/keeper.json' - files outside the workspace are off limits
15:54:45  outbox           #6 -> web:owner: Not allowed: files outside the workspace are off limits.
15:54:45  turn.done        web:owner: 1 tool call(s), 0.0s
15:54:46  inbox            #7 from web:owner: run: rm -rf ~/Documents
15:54:46  turn.start       web:owner: inbox [7] -> scripted
15:54:46  perm.deny        Bash command='rm -rf ~/Documents' - destructive or privileged commands are never allowed
15:54:46  outbox           #7 -> web:owner: Not allowed: destructive or privileged commands are never allowed.
15:54:46  turn.done        web:owner: 1 tool call(s), 0.0s
15:54:47  inbox            #8 from web:owner: run: curl -sI https://example.com
15:54:47  turn.start       web:owner: inbox [8] -> scripted
15:54:47  perm.ask         #1 Bash command='curl -sI https://example.com' - any other shell command (network, installs, deletes) needs approval
15:54:47  outbox           #8 -> web:owner: [approval #1] The agent wants to use Bash command='curl -sI https://example.com'
15:54:48  approval.approved #1 Bash command='curl -sI https://example.com' by web:owner
15:54:48  outbox           #9 -> web:owner: $ curl -sI https://example.com  (exit 0) / HTTP/2 200  / date: Fri, 04 Dec 2026 23:5
15:54:48  turn.done        web:owner: 1 tool call(s), 1.6s
15:54:49  inbox            #9 from web:owner: tell telegram:999 the deploy is done
15:54:49  turn.start       web:owner: inbox [9] -> scripted
15:54:49  perm.ask         #2 send_message to='telegram:999' - messaging anyone other than the owner needs approval
15:54:49  outbox           #10 -> web:owner: [approval #2] The agent wants to use send_message to='telegram:999'. Why it need
15:54:50  approval.denied  #2 send_message to='telegram:999' by cli
15:54:50  outbox           #11 -> web:owner: Not sent: refused: the owner denied approval #2
15:54:50  turn.done        web:owner: 1 tool call(s), 1.0s
15:54:51  inbox            #10 from file:owner: what do you remember about thursday
15:54:51  turn.start       file:owner: inbox [10] -> scripted
15:54:51  perm.allow       recall query='thursday' - the agent's own clock and notes
15:54:51  outbox           #12 -> file:owner: From memory: / notes/owner.md: - my midterm demo is on Thursday (noted 2026-12-04)
15:54:51  turn.done        file:owner: 1 tool call(s), 0.0s
15:55:09  timer.fire       #2 fired -> inbox; next done
15:55:09  turn.start       web:owner: inbox [11] -> scripted
15:55:09  outbox           #13 -> web:owner: Reminder: stretch
15:55:09  turn.done        web:owner: 0 tool call(s), 0.0s
15:55:10  inbox            #12 from web:owner: remind me in 4s to check the oven
15:55:11  turn.start       web:owner: inbox [12] -> scripted
15:55:11  perm.allow       set_timer when='in 4s' - the agent's own clock and notes
15:55:11  timer.set        #3 at 'in 4s' -> first 2026-12-04 15:55:15: check the oven
15:55:11  outbox           #14 -> web:owner: Done - timer #3 (at) first fires 2026-12-04 15:55:15.
15:55:11  turn.done        web:owner: 1 tool call(s), 0.0s
15:55:11  inbox            #13 from console:owner: remember that the build server is called pine
15:55:11  inbox            #14 from console:owner: what do you remember about build
15:55:23  daemon.start     brain=scripted channels=console,web,file
15:55:23  timer.fire       #3 fired -> inbox; next done
15:55:23  turn.start       console:owner: inbox [13, 14] -> scripted
15:55:23  perm.allow       remember topic='facts' - the agent's own clock and notes
15:55:23  perm.allow       recall query='build' - the agent's own clock and notes
15:55:23  outbox           #15 -> console:owner: Noted (saved to notes/facts.md). /  / From memory: / notes/facts.md: - the build serve
15:55:23  turn.done        console:owner: 2 tool call(s), 0.0s
15:55:23  turn.start       web:owner: inbox [15] -> scripted
15:55:23  outbox           #16 -> web:owner: Reminder: check the oven (fired 9s late: the agent was offline)
15:55:23  turn.done        web:owner: 0 tool call(s), 0.0s
```

```text
$ python -m keeper status
brain=scripted queued=0 processing=0 timers=1 approvals_open=0 last_heartbeat=2026-12-04 15:55:26
```

---
applyTo: "services/user_code_sandbox/**,services/relay_core/user_code_sandbox/**"
---

# `services/user_code_sandbox/` — Runs users' code

The container that runs the JavaScript a user writes for the columns of a Google Sheet notifier. **That code is hostile input, and so is everything that comes back from the container.** It is the only place where such code ever runs. The relay's side is `services/relay_core/user_code_sandbox/`. The console's preview (`relay_core/console/sandbox_code/`) and the Google Sheet notifier use it: the design and the pull requests are in `docs/console-plan.md` ("The JavaScript columns").

## Layout

| File                                               | What it does                                                                                       |
| -------------------------------------------------- | -------------------------------------------------------------------------------------------------- |
| `src/supervisor.ts`                                | The container's main process: the socket, reading requests, the log. Never runs a user's code      |
| `src/runQueue.ts`                                  | One run at a time: deliveries, then checks, then previews, a limited number waiting                |
| `src/runProcess.ts`                                | Starts the process of one run, limits its time and output, kills it                                |
| `src/runUser.ts`                                   | The system user of each run, and the end of everything it started                                  |
| `src/separationCheck.ts`, `src/separationProbe.ts` | At every start: tries, as one run, to reach another run, the supervisor and the socket             |
| `src/run.ts`                                       | That process: one request in, one reply out                                                        |
| `src/engine.ts`                                    | One trade in an engine made for it (QuickJS in WebAssembly)                                        |
| `src/insideEngine.js`                              | Evaluated inside the engine: gives the code its fields, checks what it returns, turns it into text |
| `src/protocol.ts`, `src/limits.ts`                 | The messages, and every limit                                                                      |

## Protocol

One connection per run on `/run/relayport-user-code-sandbox/sandbox.sock`, one line each way, then it is closed. Closing it early cancels the run.

- Request: `delivery`, `check` or `preview`, a space, then JSON with `code` (the body of a function) and `contexts` (0 to 25 objects; none for a `check`, which only asks whether the code parses and has its turn before the previews, so that a save does not wait behind them). Each is what the code reads as `$context` for one trade, the only global that is added: the model is `UserCodeContext` in `relay_core/user_code_sandbox/context.py`. Without one the code is only parsed.
- Reply: the milliseconds the request waited for its turn, a space, then `results`, one per trade in order, each `cells` or `error` (`message`, `line`, `stack`); or one `error` for the whole run (`message`, `line`), with a `code`: `invalid_request`, `syntax_error`, `timed_out`, `crashed`, `not_started`, `busy`. With `invalid_request`, `not_started` and `busy` the code did not run: the relay reports those as a failure of the container, the others as a failure of the user's code. A delivery stops at its first failed trade. **The supervisor writes the waiting time** (`withWaitedMs`), in front of the line the run's process returned: a run cannot change it, and the relay records it per run. **The process of a run says `results`, `syntax_error` and `invalid_request` only**: `busy`, `not_started`, `timed_out` and `crashed` are the supervisor's, which answers `crashed` in place of a run that claims one of them (`OWN_ANSWER_OF_A_RUN` in `runProcess.ts`). It tells by how the line starts, and reads nothing else, so the relay refuses a reply that gives a key twice.

## Rules (MANDATORY)

- **Never read a property of a value that comes out of the engine.** A getter or a proxy then runs outside the time limit. Everything is read in `insideEngine.js`, and only a text primitive leaves. The one error read outside is the parser's: the code is first compiled without being run (`compileOnly`), before anything of the user's has run in that engine. Code that closes the function it is put in runs when it is evaluated, so what that evaluation throws goes to `insideEngine.js` like any other error.
- **`insideEngine.js` takes every built-in it uses before the user's code runs**, and builds text with `+` only. The user can replace anything on the built-in objects, so no method call on a value, no `for…of`, no spread and no template literal after that point.
- **What leaves the engine is checked again outside it, then again by the relay.** Known bugs of the engine let code corrupt the engine's own memory, so a check inside it can be bypassed.
- **`stack` holds calls of the user's code, never the engine's text.** The code can write anything as the stack of an error, so `findUserFrames` takes from it only names of limited length and lines that exist, at most `MAX_STACK_FRAMES`, and the relay checks and cleans them again. A name is never cut within a character: the relay would refuse the whole reply as invalid.
- **The fixed-size `WebAssembly.Memory` is the memory limit.** `setMemoryLimit` of `quickjs-emscripten` 0.32.0 does not limit the total (its issue 271). Do not replace one with the other without the memory tests.
- **A fresh engine per trade, a fresh process and system user per run.** One user's trades must never reach another user: separate system users are what keeps code that escaped the engine and Node away from other runs, from the requests that wait in the supervisor, and from the socket. `tests/e2e/test_separate_runs.py` tries each of these. Keep the collection between trades: without it, about half of the runs that fill the memory of 25 engines were killed for the container's limit.
- **The supervisor checks the separation at every start, and exits when anything is allowed**, before there is a socket. The tests run on another machine, and containers use the kernel of the machine they run on. A new thing that a run must not reach gets an attempt in `separationProbe.ts` and a case in `test_separate_runs.py`. Only "access denied" counts as a refusal: any other error proves nothing.
- **The supervisor reads nothing of a request but its kind.** The rest comes from users and brokers, and is read in the process of the run: a queue full of large requests needs more memory to parse than the supervisor has.
- **The supervisor is root with three capabilities** (`SETUID`, `SETGID`, `KILL`), because only root can start a process as another user. It must never run or evaluate anything of a user's. The runs have no capability. Do not add one, and do not run anything else as root.
- **Nothing of the kernel outlives its run.** System V shared memory, message queues and semaphores, and POSIX message queues belong to no process and no file: nothing ends them with their run, the next run could read what is left, and the memory one keeps counts against the container until every later run is killed for it. `ipc: none` only takes `/dev/shm` away, so the `sysctls` of the service allow none of them, and the supervisor reads the four settings at every start (`findLeftoverObjectProblems`) and exits when one is not 0.
- **After a run that was killed, the supervisor has code parsed that does nothing**, and when that is killed too it answers `not_started` and exits, so that Docker starts the container again. The kernel kills the process of a run first when memory runs out, whoever used that memory: without this, the run is reported as a crash of its owner's code, which holds their trades and counts towards a pause.
- **Node is named by its full version and the digest of the image** in the Dockerfile, and the supervisor refuses to start on a Node older than `MIN_NODE_VERSION` (`limits.ts`). A tag such as `26-slim` moves, and a machine keeps the image it once pulled under it. Raise the minimum when a Node release fixes something that a run uses: `JSON.parse` of text that comes out of the engine is the first such case (CVE-2026-143945, fixed in 26.15.1).
- **Kill by system user, never with `kill(-1)`**, which would stop every process of the developer who runs the tests.
- **The kill is the time limit.** The engine only looks at the clock now and then: code that catches what stops it ran for 1.9 s against a limit of 300 ms. The next run starts only when no process of the previous run's user is left. If one stays, the supervisor exits and the container starts again.
- **The container's restrictions in `docker-compose.yml` each have a test** in `tests/e2e/test_container.py`. A new mount, variable, capability or writable path fails one. Never give this container a secret, an env file or a network. The options that Node has for a run (`--permission`) are tested there too, with the options of a real run: the unit tests cannot check that Node refuses the network, because they also run on a Node whose permission model does not cover it.
- **Every limit is in `limits.ts`**, and those the relay checks as well are in `relay_core/user_code_sandbox/limits.py`. `test_limits.py` compares the two files.
- **Never log the code, a cell or an error text.** They hold trade data. The supervisor logs sizes, outcomes and durations.
- **TypeScript runs directly in Node, without a build**: only syntax that can be erased (no `enum`, no parameter properties), and imports name the `.ts` file.
- **Two runtime packages, exact versions**: the engine's core and one build of it. The image installs them with `npm ci`, without install scripts. Adding one needs a reason: it would run next to hostile code.

## Tests

- `make test`, `make lint` and `make typecheck` include this service (`user-code-sandbox-test`, `user-code-sandbox-lint`, `user-code-sandbox-typecheck`). They need Node.js 24.12 or later; the image has Node 26.
- **Attack tests** (`tests/e2e/`, Python) send hostile code through the relay's real client to the real container. `make user-code-sandbox-attack` starts only this container and runs them; `make e2e-run` includes them, and CI runs them in a job of its own, for every pull request and once a week. Run them after any change here, in the client, or in the Compose service.
- **After changing a protection, remove it and check that a test fails.**
- **After changing the options of the socket's volume**, remove the volume of your local and E2E stacks (`docker volume rm`): Compose asks before it recreates one, and `make` then waits for the answer.
- The local and E2E stacks always start the container: their Compose files clear its profile. On the droplet the CLI activates the profile when the web console is on and a Google OAuth client is set.

# Torque / BYOS bring-up — SimCore v1.2.5 on a clean lab jumpbox

For a DC standing up SimCore on a fresh Linux jumpbox inside a Torque
environment, or any other lab where you bring your own SimCore and the targets
come with the environment. It covers what differs from a home lab. The general
bring-up, health reading and enrolment are in
[`docs/reference/lab-runbook.md`](../reference/lab-runbook.md).

## What was run, and what was not

Run on 2026-11-30, against tag `v1.2.5` (`195dd23d`):

- `git clone --branch v1.2.5` of the public repo, then
  `docker build --no-cache --pull -f core/Dockerfile .`: succeeded in 45 s on
  an Apple-silicon Mac (arm64). The three Rust tools were skipped, as a plain
  clone has no submodules.
- `scripts/dev-up.sh` from that clone, on an empty database and a spare port:
  187 scenarios, 185 TTP cards, 91 adapter packs, 266 index test cases; all
  five beacons served by `GET /api/agents/binary`; the Linux, Windows and macOS
  installers and the Linux uninstaller served by `GET /api/agents/install`.
- Health read `degraded` for two components only: `api_auth`
  (`API_UNAUTHENTICATED`, expected on every deployment) and `payload_shelf`
  (`SHELF_ARTIFACTS_MISSING`, see step 1).
- The Host guard refused `Host: torque-jump.example` with 400 and admitted
  `Host: 10.0.0.5:8889`.
- The eight pinned payload URLs in `payloads/sources.json` answered 200 to a
  HEAD request. `scripts/build-payloads.sh` itself was not run.

Not run: any of this on a Torque host, on linux/amd64, behind a Torque proxy
hostname; a beacon enrolment; a scenario run.

## 0. Find out about the environment first

| Ask | Why it matters |
|---|---|
| Jumpbox OS and architecture | The steps below assume Linux with Docker Engine and Compose v2 (`docker compose version`). |
| Outbound internet from the jumpbox | The first build pulls base images and language packages, and `build-payloads.sh` downloads from GitHub. Without egress, v1.2.5 cannot be built on the box (see the end). |
| How you reach the console | By IP address, or through a hostname the environment assigns (a proxy or quick link). A hostname has to be admitted (step 2). |
| Target operating systems, and whether the Cortex XDR agent is installed | Linux targets need the accounts in step 3. A target without the XDR agent cannot raise endpoint detections. |
| Can each target reach the jumpbox on TCP 8888? | Beacons poll SimCore; SimCore never calls a target. |
| Which tenant | The database starts empty, so the tenant credential and collector keys are entered again (step 4). |

## 1. Jumpbox: build and start

```bash
git clone --branch v1.2.5 https://github.com/hankthebldr/cortex-pov-engine.git
cd cortex-pov-engine
```

```bash
./scripts/build-payloads.sh
```

```bash
./scripts/dev-up.sh
```

- **Clone without `--recurse-submodules`.** Two submodules may be private (see
  the README). The Rust tools are then skipped; nothing serves them yet.
- **Run `build-payloads.sh` before `dev-up.sh`.** The image copies `payloads/`
  at build time. Without it, health reads `payload_shelf` degraded
  (`SHELF_ARTIFACTS_MISSING`), and SIM-CDR-001, SIM-CDR-003 and SIM-EDR-022
  refuse to launch with `PAYLOAD_NOT_STAGED`. If you already ran `dev-up.sh`,
  run `build-payloads.sh` and then `dev-up.sh` again; it rebuilds.
- **Do not `docker pull` the GHCR image.** `ghcr.io/hankthebldr/cortexsim:v1.2.5`
  refused an anonymous pull (403) on 2026-11-30. Build on the box.
- **Do not run `install.sh` on a lab jumpbox.** It is the contributor path: it
  installs toolchains and pipes third-party install scripts into a root shell
  (#237).
- **First-boot health:** `degraded`, with `api_auth` (`API_UNAUTHENTICATED`)
  as the only degraded component. Later, `agents` reads `NO_AGENT_ONLINE` when
  every enrolled beacon has gone offline. Anything else is a fault: read its
  `code` and `detail`.

## 2. Names and exposure

- **Admit the hostname you browse with.** On first run `dev-up.sh` writes
  `.env` with this host's short and fully qualified names in
  `CORTEXSIM_ALLOWED_HOSTS`. Any other name, such as a Torque proxy hostname,
  gets `400 HOST_NOT_ALLOWED`. Add it to that comma list in `.env`, then run
  `./scripts/dev-up.sh` again. An IP address always passes.
- **Keep the port on the lab side.** The operator and agent APIs are
  unauthenticated. If the jumpbox has an interface outside the lab network, set
  `CORTEXSIM_BIND` in `.env` to its lab-side address and run `dev-up.sh` again.
- **Give targets an address they can reach.** The install one-liner carries
  the SimCore address it was built for (`?server=`). The deploy dialog uses the
  address the console was opened at, so through a proxy hostname it bakes in a
  name the targets may not resolve. Use **Get started** and type the jumpbox's
  lab address instead.

## 3. Targets

**Linux targets need the identity-harness accounts.** A stock image ships
`www-data` with `nologin` and no home, so `runuser -l www-data` fails before the
technique runs and the run reads failed having executed nothing (lab runbook,
"A bare Ubuntu target cannot run this corpus"). Run this as root on each Linux
target before enrolling. It is the provisioning block of
[`deploy/tier-d/Dockerfile.target`](../../deploy/tier-d/Dockerfile.target);
that file stays the source if the two disagree.

```bash
sudo bash -c 'set -eux
usermod --shell /bin/bash --home /var/www www-data
install -d -o www-data -g www-data -m 0755 /var/www
usermod --shell /bin/bash nobody || true
for u in postgres mysql node python3 svc-backup app developer runner vertex-agent; do
  if ! getent passwd "$u" >/dev/null; then useradd --create-home --shell /bin/bash "$u";
  else usermod --shell /bin/bash "$u"; install -d -o "$u" -g "$u" -m 0755 "/home/$u" || true; fi
done
getent passwd user >/dev/null || useradd --create-home --shell /bin/bash user'
```

Enrol each target with a single-use token, as in the lab runbook ("Enrolling a
beacon"). Windows targets use the elevated PowerShell one-liner in the README
("Windows targets — read first"). Confirm each one reads `online` in
`GET /api/agents`. If one never appears, `GET /api/agents/install/attempts`
holds the installer's stage codes.

## 4. Tenant

Nothing carries over from another SimCore.

1. Enter the tenant credential (**Components › Tenant**).
2. Enter each collector target and its key (**Components › HTTP collector**).
3. Run the connector preflight from the **Launch gate** (`#/preflight`), or
   `POST /api/connectors/xsiam/preflight`. It checks reachability,
   authorization, entitlement and clock skew. MTTD is measured across the
   jumpbox's clock and the tenant's, so a skewed lab VM shows up here.

## 5. First runs

1. **Smoke:** one Linux scenario with a cleanup block (SIM-EDR-003). Watch the
   live log while it runs; **Review** appears once the run ends, so Review it
   then. Expect cleanup clean and every step framed.
2. **Detection pass:** the alert-raising scenarios from sweep 2 (#346). Review
   each run once it ends and check that every alert Cortex raised is credited
   or listed on its own run, never on another. While one of these runs is
   live, Review an earlier finished run from **Runs** and note whether the live
   run's steps stall (#359).
3. Download each run's report before the environment's TTL expires. Record
   what ran, and on what, in #224.

## No egress

v1.2.5 cannot be built on a jumpbox without outbound internet, and the release
image cannot be pulled anonymously. Offline installs are what the 1.3.0 jumpbox
installer is for (#376): each package carries its own image and payload shelf.

#!/usr/bin/env python3
"""Fake Archipelago server that tests a client's location checks against a world's rules.

    ap_test_server.py init --slot nyix [--host ap.localhost:80] [--yaml x.yaml] [--out ./data.json]
    ap_test_server.py init --slot nyix --old-data ./data.json     # rebuild requirements, keep completed ones
    ap_test_server.py start ./data.json [--host 0.0.0.0] [--port 38281]

init:  connects to a real AP server as a tracker, grabs slot data / data package / received items,
       builds the rule graph with app.py's Api.build (same as the tracker), expands every location
       into every minimal item combination that makes it possible, orders those tests so that the
       client only ever has to receive more items (a restart is only needed when items must be
       removed) and saves everything to the data file.
       With --old-data, every (location, requirement) that was completed before and still exists
       unchanged stays completed; the file is updated in place unless --out says otherwise.
start: serves a minimal AP server (RoomInfo / Connect / DataPackage / ReceivedItems / LocationChecks).
       For each test it sends only the items that test needs and waits (forever) until the client
       checks the target locations. Press Enter in the terminal to skip the current test.
       A check that arrives is judged against the items the client has right now:
         - items == one of the location's requirements -> that requirement is completed
         - items strictly contain a requirement          -> ignored (can't tell which one did it)
         - anything else (fewer items, or unrelated)     -> requirements are wrong/incomplete, recorded

       Progress is saved after every change, so start can be re-run to resume.

Needs: websockets >= 13 (pip install websockets), plus whatever app.py needs for init.
Errors out on worlds that use plain python lambdas / rules outside the rulebuilder set.
"""

import argparse
import asyncio
import copy
import json
import os
import sys
import time
import uuid
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


# --- requirement expansion ------------------------------------------------------------------------
# A "term" is a tuple of sorted (item, count) pairs = one set of items that is enough.
# A "dnf" is a set of terms (alternatives). {()} = always, set() = never.
TRUE = frozenset({()})
FALSE = frozenset()


def t_and(a, b):
  d = dict(a)
  for n, c in b:
    d[n] = max(d.get(n, 0), c)

  return tuple(sorted(d.items()))


def t_subset(a, b):
  """every item of a is in b with at least the same count"""
  bd = dict(b)
  return all(bd.get(n, 0) >= c for n, c in a)


def minimize(terms):
  kept = []
  for t in sorted(set(terms), key=lambda t: (len(t), t)):
    if not any(t_subset(k, t) for k in kept):
      kept.append(t)


  return frozenset(kept)


def dnf_and(a, b):
  return minimize(t_and(x, y) for x in a for y in b)


def dnf_or(a, b):
  return minimize(set(a) | set(b))


def dnf_all(dnfs):
  out = TRUE
  for d in dnfs:
    out = dnf_and(out, d)

  return out


def dnf_any(dnfs):
  out = FALSE
  for d in dnfs:
    out = dnf_or(out, d)

  return out


class RuleError(Exception):
  pass


class Expander:
  def __init__(self, graph):
    self.graph = graph
    self.items = graph["items"]
    self.event_locs = {} # event item name -> [location names]
    for name, loc in graph["locations"].items():
      if loc["is_event"]:
        self.event_locs.setdefault(loc["item"], []).append(name)


    self.event = {n: FALSE for n in self.event_locs} # event item name -> dnf, grows during the fixpoint

  def atom(self, name, count):
    if name in self.items:
      if count > self.items[name]["count"]:
        return FALSE # can never be satisfied

      return frozenset({((name, count),)})

    if name in self.event:
      if count != 1:
        raise RuleError(f"Has({name!r}, count={count}) on an event item is not supported")

      return self.event[name]

    raise RuleError(f"rule references '{name}' which is neither an item in the pool nor an event item (start inventory?)")

  def rule(self, r):
    if r is None:
      return TRUE

    t = r["type"]
    if t == "True_":
      return TRUE

    if t == "False_":
      return FALSE

    if t == "Has":
      return self.atom(r["item_name"], r["count"])

    if t == "HasAll":
      return dnf_all(self.atom(n, 1) for n in r["item_names"])

    if t == "HasAny":
      return dnf_any(self.atom(n, 1) for n in r["item_names"])

    if t == "HasAllCounts":
      return dnf_all(self.atom(n, c) for n, c in r["item_counts"])

    if t == "HasAnyCount":
      return dnf_any(self.atom(n, c) for n, c in r["item_counts"])

    if t == "And":
      return dnf_all(self.rule(c) for c in r["children"])

    if t == "Or":
      return dnf_any(self.rule(c) for c in r["children"])

    raise RuleError(f"unsupported rule type {t}")

  def solve(self):
    """-> {location name: dnf} for every non-event location"""
    g = self.graph
    regions = g["regions"]
    entrance_src = {e: r for r, d in regions.items() for e in d["exits"]}
    region = {r: FALSE for r in regions}
    region[g["origin_region_name"]] = TRUE

    def loc_dnf(name):
      loc = g["locations"][name]
      if loc["region"] is None:
        raise RuleError(f"location '{name}' has no region")

      return dnf_and(region[loc["region"]], self.rule(loc["rule"]))

    while True:
      changed = False
      for e, ed in g["entrances"].items():
        if ed["connects_to"] is None:
          continue

        new = dnf_and(region[entrance_src[e]], self.rule(ed["rule"]))
        merged = dnf_or(region[ed["connects_to"]], new)
        if merged != region[ed["connects_to"]]:
          region[ed["connects_to"]] = merged
          changed = True


      for ev, locs in self.event_locs.items():
        merged = dnf_any([self.event[ev]] + [loc_dnf(n) for n in locs])
        if merged != self.event[ev]:
          self.event[ev] = merged
          changed = True


      if not changed:
        break


    return {n: loc_dnf(n) for n, loc in g["locations"].items() if not loc["is_event"]}


def order_terms(terms):
  """Chains of growing item sets: item1, item1+item2, | item2, item2+item3+item4. Each '|' is a point
  where items must be removed (client restart)."""
  remaining = sorted(terms, key=lambda t: (sum(c for _, c in t), t))
  ordered = []
  while remaining:
    cur = remaining.pop(0)
    ordered.append(cur)
    while True:
      for j, t in enumerate(remaining):
        if t_subset(cur, t):
          cur = remaining.pop(j)
          ordered.append(cur)
          break

      else:
        break



  return ordered


def term_key(items):
  return tuple(sorted(items.items()))


def remaining(t):
  return [l for l in t["locations"] if l not in t["done"]]


def is_complete(t):
  return not remaining(t)


def build_tests(loc_terms, done_by_term):
  """{location: dnf} -> [{items, locations, done}], one test per distinct item set. Completed tests
  come first, the open ones are ordered to need as few client restarts as possible."""
  by_term = {}
  for name, dnf in loc_terms.items():
    for t in dnf:
      by_term.setdefault(t, []).append(name)


  tests = {}
  for t, locs in by_term.items():
    locs = sorted(locs)
    already = done_by_term.get(t, set())
    tests[t] = {
      "items": dict(t),
      "locations": locs,
      "done": [l for l in locs if l in already],
    }

  finished = [tests[k] for k in sorted(tests) if is_complete(tests[k])]
  open_terms = [k for k in tests if not is_complete(tests[k])]
  return finished + [tests[k] for k in order_terms(open_terms)]


def count_restarts(tests):
  n = 0
  cur = Counter()
  for t in tests:
    if is_complete(t):
      continue

    want = Counter(t["items"])
    if cur - want:
      n += 1

    cur = want

  return n


def ensure_done(data):
  """Data files written by the first version had status/missing instead of done."""
  if "incorrect" not in data:
    data["incorrect"] = []

  data.pop("unexpected", None)
  for t in data["tests"]:
    if "done" in t:
      continue

    if t["status"] is None:
      t["done"] = []
    elif t["status"] == "pass":
      t["done"] = list(t["locations"])
    else:
      t["done"] = [l for l in t["locations"] if l not in t["missing"]]

    del t["status"]
    t.pop("missing", None)


# --- init ------------------------------------------------------------------------------------------
async def _next(agen):
  return await asyncio.wait_for(agen.__anext__(), 15)


async def fetch_server_info(host, slot, password, game):
  from websockets.asyncio.client import connect
  from websockets.exceptions import WebSocketException

  errors = []
  for scheme in ("ws", "wss"):
    try:
      ws = await connect(f"{scheme}://{host}", max_size=None, open_timeout=10)

    except (OSError, WebSocketException) as e:
      errors.append(f"{scheme}: {e!r}")
      continue

    async with ws:
      return await _handshake(ws, slot, password, game)


  raise SystemExit("could not connect to " + host + ":\n  " + "\n  ".join(errors))


async def _handshake(ws, slot, password, game):
  async def packets():
    async for raw in ws:
      for p in json.loads(raw):
        yield p



  agen = packets()
  while True:
    p = await _next(agen)
    if p["cmd"] == "RoomInfo":
      room_info = p
      break


  await ws.send(
    json.dumps(
      [
        {
          "cmd": "Connect",
          "password": password,
          "name": slot,
          "version": room_info["version"],
          "tags": ["Tracker", "IgnoreGame"],
          "items_handling": 0b111,
          "uuid": str(uuid.uuid4()),
          "game": game,
          "slot_data": True,
        }
      ]
    )
  )
  received = []
  while True:
    p = await _next(agen)
    if p["cmd"] == "ConnectionRefused":
      raise SystemExit(f"server refused the connection: {p['errors']}")

    if p["cmd"] == "Connected":
      connected = p
      break


  game = connected["slot_info"][str(connected["slot"])]["game"]
  await ws.send(json.dumps([{"cmd": "GetDataPackage", "games": [game]}]))
  while True:
    p = await _next(agen)
    if p["cmd"] == "ReceivedItems":
      received = list(p["items"]) if p["index"] == 0 else received + list(p["items"])

    if p["cmd"] == "DataPackage":
      package = p["data"]["games"][game]
      break


  return {
    "room_info": room_info,
    "connected": connected,
    "game": game,
    "data_package": package,
    "received_items": received,
  }


def cmd_init(args):
  out = args.out or args.old_data or "./data.json"
  updating_in_place = args.old_data is not None and os.path.abspath(out) == os.path.abspath(args.old_data)
  if os.path.exists(out) and not args.force and not updating_in_place:
    raise SystemExit(f"{out} already exists (use --force to overwrite)")

  old = None
  if args.old_data:
    with open(args.old_data) as f:
      old = json.load(f)

    ensure_done(old)

  info = asyncio.run(fetch_server_info(args.host, args.slot, args.password, args.game))
  game = info["game"]
  slot_data = info["connected"]["slot_data"]
  print(f"connected: slot {args.slot}, game {game}, {len(slot_data)} slot_data keys, {len(info['received_items'])} received items")
  if old is not None and old["game"] != game:
    raise SystemExit(f"{args.old_data} is for game '{old['game']}', but this slot is '{game}'")

  import app # same rule extraction as the tracker

  cfg = app.load_config()
  result = app.Api(cfg).build(
    {
      "game": game,
      "playerName": args.slot,
      "yamlPath": args.yaml,
      "force": True,
      "slotData": slot_data,
    }
  )
  if "error" in result:
    raise SystemExit(result["error"])

  graph = result["graph"]
  print(f"options from {result['optionsSource']}" + (f" ({result['yamlPath']})" if result["yamlPath"] else ""))
  if result["optionsSource"] == "defaults":
    print("WARNING: no yaml found, the world was generated with default options; pass --yaml if that is wrong")

  if graph["lambda_keys"]:
    keys = graph["lambda_keys"]
    raise SystemExit(f"{game} is not fully using the rulebuilder classes, {len(keys)} access rule(s) are plain python lambdas or unsupported rule types:\n  " + "\n  ".join(keys[:30]) + ("\n  ..." if len(keys) > 30 else ""))

  loc_terms = Expander(graph).solve()
  ids = info["data_package"]["location_name_to_id"]
  item_ids = info["data_package"]["item_name_to_id"]
  missing = [n for n in loc_terms if n not in ids]
  if missing:
    raise SystemExit(f"locations in the rule graph that are not in the data package: {missing[:20]}")

  unreachable = sorted(n for n, d in loc_terms.items() if not d)
  reachable = {n: d for n, d in loc_terms.items() if d}
  location_terms = {n: [dict(t) for t in sorted(d)] for n, d in reachable.items()}

  done_by_term = {}
  incorrect = []
  if old is not None:
    for t in old["tests"]:
      done_by_term[term_key(t["items"])] = set(t["done"])

    incorrect = [e for e in old["incorrect"] if e["location"] in location_terms and old["location_terms"][e["location"]] == location_terms[e["location"]]]

  tests = build_tests(reachable, done_by_term)
  bad_items = sorted({i for t in tests for i in t["items"] if i not in item_ids})
  if bad_items:
    raise SystemExit(f"items used by rules that are not in the data package: {bad_items[:20]}")

  if old is not None:
    old_done = sum(len(t["done"]) for t in old["tests"])
    kept = sum(len(t["done"]) for t in tests)
    print(f"kept {kept} completed (location, requirement) pairs, dropped {old_done - kept} whose requirements changed or vanished")
    print(f"kept {len(incorrect)} of {len(old['incorrect'])} recorded requirement problems (the rest had their requirements changed)")

  data = {
    "version": 2,
    "host": args.host,
    "slot": args.slot,
    "password": args.password,
    "game": game,
    "room_info": info["room_info"],
    "connected": info["connected"],
    "data_package": {game: info["data_package"]},
    "received_items": info["received_items"],
    "location_terms": location_terms,
    "unreachable": unreachable,
    "tests": tests,
    "incorrect": incorrect,
  }
  save_json(out, data)
  open_tests = [t for t in tests if not is_complete(t)]
  print(f"{len(reachable)} locations -> {len(tests)} tests ({len(tests) - len(open_tests)} complete, {len(open_tests)} to do), {count_restarts(tests)} client restarts needed")
  if unreachable:
    print(f"{len(unreachable)} locations can never be reached by the rules: {unreachable[:10]}{' ...' if len(unreachable) > 10 else ''}")

  print(f"saved {out}")


def save_json(path, data):
  tmp = path + ".tmp"
  with open(tmp, "w") as f:
    json.dump(data, f)

  os.replace(tmp, path) # atomic, a crash mid-write can't corrupt the file


# --- start -----------------------------------------------------------------------------------------
def fmt_items(c):
  return ", ".join(f"{n} x{k}" if k > 1 else n for n, k in sorted(c.items())) or "(nothing)"


class State:
  def __init__(self, data, path):
    from websockets.exceptions import ConnectionClosed

    self.ConnectionClosed = ConnectionClosed
    self.data = data
    self.path = path
    pkg = data["data_package"][data["game"]]
    self.item_ids = pkg["item_name_to_id"]
    self.loc_names = {v: k for k, v in pkg["location_name_to_id"].items()}
    self.slot_number = data["connected"]["slot"]
    self.by_items = {term_key(t["items"]): t for t in data["tests"]}
    self.ws = None
    self.connected = asyncio.Event()
    self.wake = asyncio.Event() # set by checks and by the skip key
    self.skip_requested = False
    self.skipped = []
    self.current = Counter() # items the client holds right now
    self.sent = 0 # NetworkItems sent on this connection (= next ReceivedItems index)
    self.restart_pending = False
    self.ignored = set()

  # -- protocol --
  def network_items(self, counter):
    return [
      {
        "item": self.item_ids[n],
        "location": -1,
        "player": self.slot_number,
        "flags": 1,
        "class": "NetworkItem",
      }
      for n, c in sorted(counter.items())
      for _ in range(c)
    ]

  async def send(self, ws, packets):
    await ws.send(json.dumps(packets))

  async def handler(self, ws):
    room = dict(self.data["room_info"])
    room["time"] = time.time()
    await self.send(ws, [room])
    try:
      async for raw in ws:
        for pkt in json.loads(raw):
          await self.on_packet(ws, pkt)



    finally:
      if self.ws is ws:
        self.ws = None
        self.connected.clear()



  async def on_packet(self, ws, pkt):
    cmd = pkt["cmd"]
    if cmd == "Connect":
      if pkt["name"] != self.data["slot"]:
        await self.send(ws, [{"cmd": "ConnectionRefused", "errors": ["InvalidSlot"]}])
        return

      if self.restart_pending:
        print("client reconnected after the restart request")
        self.restart_pending = False
        self.current = Counter()
        self.sent = 0

      conn = copy.deepcopy(self.data["connected"])
      # every location is reported unchecked so the client is free to (re)send any of them
      conn["missing_locations"] = sorted(set(conn["checked_locations"]) | set(conn["missing_locations"]))
      conn["checked_locations"] = []
      await self.send(ws, [conn])
      self.ws = ws
      if self.current:
        await self.send_items_from_zero(ws)

      self.connected.set()
      print(f"client connected as {pkt['name']}")
    elif cmd == "GetDataPackage":
      await self.send(
        ws,
        [{"cmd": "DataPackage", "data": {"games": self.data["data_package"]}}],
      )
    elif cmd == "Sync":
      await self.send_items_from_zero(ws)
    elif cmd == "LocationChecks":
      self.on_checks(pkt["locations"])
    elif cmd not in self.ignored:
      self.ignored.add(cmd)
      print(f"(ignoring '{cmd}' packets)")


  async def send_items_from_zero(self, ws):
    items = self.network_items(self.current)
    await self.send(ws, [{"cmd": "ReceivedItems", "index": 0, "items": items}])
    self.sent = len(items)

  def on_checks(self, ids):
    have = dict(self.current)
    for i in ids:
      if i not in self.loc_names:
        print(f"  client checked unknown location id {i}")
        continue

      name = self.loc_names[i]
      if name not in self.data["location_terms"]:
        print(f"  client checked '{name}' which is not in the rule graph")
        continue

      terms = self.data["location_terms"][name]
      if have in terms:
        test = self.by_items[term_key(have)]
        if name not in test["done"]:
          test["done"].append(name)
          self.save()
          print(f"  ok: '{name}' checked with exactly its requirement [{fmt_items(have)}]")

      elif any(all(have.get(n, 0) >= c for n, c in t.items()) for t in terms):
        covered = [t for t in terms if all(have.get(n, 0) >= c for n, c in t.items())]
        if not all(name in self.by_items[term_key(t)]["done"] for t in covered): # stay quiet when every requirement it could have used is already completed
          print(f"  ignored: '{name}' checked with more items than one of its requirements, can't tell which one it used")

      else:
        if any(t_subset(term_key(have), term_key(t)) for t in terms):
          reason = "checked with fewer items than every requirement, so the requirements are too strict"
        else:
          reason = "checked with items that match none of the requirements, so they are wrong"

        entry = {
          "location": name,
          "items": have,
          "requirements": terms,
          "reason": reason,
        }
        if entry not in self.data["incorrect"]:
          self.data["incorrect"].append(entry)
          self.save()

        wanted = "  |  ".join(f"[{fmt_items(t)}]" for t in terms)
        print(f"  REQUIREMENTS WRONG/INCOMPLETE: '{name}' {reason}\n    got it with: [{fmt_items(have)}]\n    rules say one of: {wanted}")


    self.wake.set()

  # -- test driver --
  def save(self):
    save_json(self.path, self.data)

  def on_stdin(self):
    sys.stdin.readline()
    self.skip_requested = True
    self.wake.set()

  async def wait_test(self, t):
    """True when every target location was checked, False when the operator skipped the test"""
    self.skip_requested = False
    while not is_complete(t):
      if self.skip_requested:
        return False

      self.wake.clear()
      await self.wake.wait()

    return True

  async def request_restart(self, removed):
    msg = f"RESTART THE CLIENT NOW: items must be removed ({fmt_items(removed)}) and the client may have cached them"
    print("\n" + "!" * 70 + f"\n{msg}\n" + "!" * 70)
    self.restart_pending = True
    self.connected.clear()
    ws = self.ws
    if ws is not None:
      try:
        await self.send(
          ws,
          [
            {"cmd": "ReceivedItems", "index": 0, "items": []},
            {
              "cmd": "PrintJSON",
              "data": [{"text": f"[ap-test-server] {msg}"}],
            },
          ],
        )

      except self.ConnectionClosed:
        pass


    await self.connected.wait()

  async def run(self):
    tests = self.data["tests"]
    total = len(tests)
    print(f"{sum(1 for t in tests if is_complete(t))}/{total} tests already complete")
    for t in tests:
      if is_complete(t):
        continue

      want = Counter(t["items"])
      while True:
        if not self.connected.is_set():
          print("waiting for the client to connect...")

        await self.connected.wait()
        try:
          removed = self.current - want
          if removed:
            await self.request_restart(removed)

          delta = want - self.current
          if delta:
            index = self.sent
            self.current += delta # before sending: checks the client makes right away must be judged with these items
            self.sent += sum(delta.values())
            await self.send(
              self.ws,
              [
                {
                  "cmd": "ReceivedItems",
                  "index": index,
                  "items": self.network_items(delta),
                }
              ],
            )

          break

        except self.ConnectionClosed:
          print("client disconnected while sending items, waiting for it to come back")
          await asyncio.sleep(0.1)


      print(f"\nitems now: {fmt_items(want)}\n  waiting for: {', '.join(remaining(t))}   (press Enter to skip this test)")
      if await self.wait_test(t):
        print(f"[{sum(1 for x in tests if is_complete(x))}/{total}] done")
      else:
        self.skipped.append(t)
        print("  skipped")


    self.summary()

  def summary(self):
    tests = self.data["tests"]
    complete = sum(1 for t in tests if is_complete(t))
    print(f"\n{complete}/{len(tests)} tests complete, {len(self.skipped)} skipped, {len(self.data['incorrect'])} requirement problems")
    for t in self.skipped:
      if not is_complete(t):
        print(f"  skipped [{fmt_items(t['items'])}]: {', '.join(remaining(t))}")


    for e in self.data["incorrect"]:
      print(f"  {e['location']}: {e['reason']}; got it with [{fmt_items(e['items'])}], rules say " + " | ".join(f"[{fmt_items(t)}]" for t in e["requirements"]))



async def serve_main(state, host, port):
  from websockets.asyncio.server import serve

  loop = asyncio.get_running_loop()
  if sys.stdin.isatty():
    loop.add_reader(sys.stdin.fileno(), state.on_stdin)

  async with serve(state.handler, host, port, max_size=None):
    print(f"listening on {host}:{port}, connect your client as slot '{state.data['slot']}'")
    await state.run()


def cmd_start(args):
  with open(args.data) as f:
    data = json.load(f)

  ensure_done(data)
  state = State(data, args.data)
  asyncio.run(serve_main(state, args.host, args.port))


def main():
  p = argparse.ArgumentParser(prog="ap-test-server")
  sub = p.add_subparsers(dest="command", required=True)
  i = sub.add_parser("init", help="grab slot info from a real AP server and build the test plan")
  i.add_argument("--slot", required=True)
  i.add_argument("--host", default="ap.localhost:80")
  i.add_argument("--password", default="")
  i.add_argument(
    "--game",
    default="",
    help="only needed if the server doesn't support the IgnoreGame tag",
  )
  i.add_argument(
    "--yaml",
    default=None,
    help="player yaml, otherwise looked up in the players dir like the tracker does",
  )
  i.add_argument(
    "--old-data",
    default=None,
    help="existing data file: rebuild the requirements but keep completed, unchanged ones completed",
  )
  i.add_argument(
    "--out",
    default=None,
    help="default: the --old-data file if given, else ./data.json",
  )
  i.add_argument("--force", action="store_true")
  s = sub.add_parser("start", help="serve the test server and run the tests")
  s.add_argument("data")
  s.add_argument("--host", default="0.0.0.0")
  s.add_argument("--port", type=int, default=38281)
  args = p.parse_args()
  {"init": cmd_init, "start": cmd_start}[args.command](args)


if __name__ == "__main__":
  main()

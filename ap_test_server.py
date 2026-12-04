#!/usr/bin/env python3
"""Fake Archipelago server that tests a client's location checks against a world's rules.

    ap_test_server.py init --slot nyix [--host ap.localhost:80] [--yaml x.yaml] [--out ./data.json]
    ap_test_server.py start ./data.json [--host 0.0.0.0] [--port 38281] [--timeout 30]

init:  connects to a real AP server as a tracker, grabs slot data / data package / received items,
       builds the rule graph with app.py's Api.build (same as the tracker), expands every location
       into every minimal item combination that makes it possible, orders those tests so that the
       client only ever has to receive more items (a restart is only needed when items must be
       removed) and saves everything to the data file.
start: serves a minimal AP server (RoomInfo / Connect / DataPackage / ReceivedItems / LocationChecks).
       For each test it sends only the items that test needs, waits for the target locations to be
       checked, records the result in the data file and moves on. Progress is saved after each test,
       so start can be re-run to resume.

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
    self.event_locs = {}  # event item name -> [location names]
    for name, loc in graph["locations"].items():
      if loc["is_event"]:
        self.event_locs.setdefault(loc["item"], []).append(name)

    self.event = {n: FALSE for n in self.event_locs}  # event item name -> dnf, grows during the fixpoint

  def atom(self, name, count):
    if name in self.items:
      if count > self.items[name]["count"]:
        return FALSE  # can never be satisfied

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
      return dnf_all(self.atom(n, c) for n, c in r["item_counts"].items())

    if t == "HasAnyCount":
      return dnf_any(self.atom(n, c) for n, c in r["item_counts"].items())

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


def build_tests(loc_terms):
  """{location: dnf} -> ordered [{items, locations, status}] (one test per distinct item set)"""
  by_term = {}
  for name, dnf in loc_terms.items():
    for t in dnf:
      by_term.setdefault(t, []).append(name)

  return [{"items": dict(t), "locations": sorted(by_term[t]), "status": None} for t in order_terms(by_term)]


def count_restarts(tests):
  n = 0
  cur = Counter()
  for t in tests:
    want = Counter(t["items"])
    if cur - want:
      n += 1
      cur = Counter()

    cur = want

  return n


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

  return {"room_info": room_info, "connected": connected, "game": game, "data_package": package, "received_items": received}


def cmd_init(args):
  if os.path.exists(args.out) and not args.force:
    raise SystemExit(f"{args.out} already exists (use --force to overwrite)")

  info = asyncio.run(fetch_server_info(args.host, args.slot, args.password, args.game))
  game = info["game"]
  slot_data = info["connected"]["slot_data"]
  print(f"connected: slot {args.slot}, game {game}, {len(slot_data)} slot_data keys, {len(info['received_items'])} received items")

  import app  # same rule extraction as the tracker

  cfg = app.load_config()
  result = app.Api(cfg).build({"game": game, "playerName": args.slot, "yamlPath": args.yaml, "force": True, "slotData": slot_data})
  if "error" in result:
    raise SystemExit(result["error"])

  graph = result["graph"]
  print(f"options from {result['optionsSource']}" + (f" ({result['yamlPath']})" if result["yamlPath"] else ""))
  if result["optionsSource"] == "defaults":
    print("WARNING: no yaml found, the world was generated with default options; pass --yaml if that is wrong")

  if graph["lambda_keys"]:
    keys = graph["lambda_keys"]
    raise SystemExit(
      f"{game} is not fully using the rulebuilder classes, {len(keys)} access rule(s) are plain python lambdas or unsupported rule types:\n  "
      + "\n  ".join(keys[:30])
      + ("\n  ..." if len(keys) > 30 else "")
    )

  loc_terms = Expander(graph).solve()
  ids = info["data_package"]["location_name_to_id"]
  item_ids = info["data_package"]["item_name_to_id"]
  missing = [n for n in loc_terms if n not in ids]
  if missing:
    raise SystemExit(f"locations in the rule graph that are not in the data package: {missing[:20]}")

  unreachable = sorted(n for n, d in loc_terms.items() if not d)
  reachable = {n: d for n, d in loc_terms.items() if d}
  tests = build_tests(reachable)
  bad_items = sorted({i for t in tests for i in t["items"] if i not in item_ids})
  if bad_items:
    raise SystemExit(f"items used by rules that are not in the data package: {bad_items[:20]}")

  data = {
    "version": 1,
    "host": args.host,
    "slot": args.slot,
    "password": args.password,
    "game": game,
    "room_info": info["room_info"],
    "connected": info["connected"],
    "data_package": {game: info["data_package"]},
    "received_items": info["received_items"],
    "location_terms": {n: [dict(t) for t in sorted(d)] for n, d in reachable.items()},
    "unreachable": unreachable,
    "tests": tests,
    "unexpected": [],
  }
  save_json(args.out, data)
  print(f"{len(reachable)} locations -> {len(tests)} tests, {count_restarts(tests)} client restarts needed")
  if unreachable:
    print(f"{len(unreachable)} locations can never be reached by the rules: {unreachable[:10]}{' ...' if len(unreachable) > 10 else ''}")

  print(f"saved {args.out}")


def save_json(path, data):
  tmp = path + ".tmp"
  with open(tmp, "w") as f:
    json.dump(data, f)

  os.replace(tmp, path)  # atomic, a crash mid-write can't corrupt the file


# --- start -----------------------------------------------------------------------------------------
def fmt_items(c):
  return ", ".join(f"{n} x{k}" if k > 1 else n for n, k in sorted(c.items())) or "(nothing)"


class State:
  def __init__(self, data, path, timeout):
    from websockets.exceptions import ConnectionClosed

    self.ConnectionClosed = ConnectionClosed
    self.data = data
    self.path = path
    self.timeout = timeout
    pkg = data["data_package"][data["game"]]
    self.item_ids = pkg["item_name_to_id"]
    self.loc_names = {v: k for k, v in pkg["location_name_to_id"].items()}
    self.loc_ids = pkg["location_name_to_id"]
    self.slot_number = data["connected"]["slot"]
    self.ws = None
    self.connected = asyncio.Event()
    self.check_event = asyncio.Event()
    self.current = Counter()  # items the client holds right now
    self.sent = 0  # NetworkItems sent on this connection (= next ReceivedItems index)
    self.received = set()  # location names checked during the running test
    self.restart_pending = False
    self.ignored = set()

  # -- protocol --
  def network_items(self, counter):
    return [
      {"item": self.item_ids[n], "location": -1, "player": self.slot_number, "flags": 1, "class": "NetworkItem"}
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
        self.received = set()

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
      await self.send(ws, [{"cmd": "DataPackage", "data": {"games": self.data["data_package"]}}])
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

  def possible(self, name):
    return any(all(self.current[n] >= c for n, c in t.items()) for t in self.data["location_terms"][name])

  def on_checks(self, ids):
    for i in ids:
      if i not in self.loc_names:
        print(f"  client checked unknown location id {i}")
        continue

      name = self.loc_names[i]
      self.received.add(name)
      if name not in self.data["location_terms"]:
        print(f"  client checked '{name}' which is not in the rule graph")
      elif not self.possible(name):
        entry = {"location": name, "items": dict(self.current)}
        if entry not in self.data["unexpected"]:
          self.data["unexpected"].append(entry)

        print(f"  UNEXPECTED: client checked '{name}' with only [{fmt_items(self.current)}], rules say it needs more")

    self.check_event.set()

  # -- test driver --
  def save(self):
    save_json(self.path, self.data)

  async def wait_targets(self, names):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + self.timeout
    while not names <= self.received:
      self.check_event.clear()
      remaining = deadline - loop.time()
      if remaining <= 0:
        return False

      try:
        await asyncio.wait_for(self.check_event.wait(), remaining)
      except asyncio.TimeoutError:
        return False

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
            {"cmd": "PrintJSON", "data": [{"text": f"[ap-test-server] {msg}"}]},
          ],
        )
      except self.ConnectionClosed:
        pass

    await self.connected.wait()

  async def run(self):
    tests = self.data["tests"]
    todo = [i for i, t in enumerate(tests) if t["status"] is None]
    print(f"{len(todo)} of {len(tests)} tests to run")
    for n, i in enumerate(todo, 1):
      t = tests[i]
      want = Counter(t["items"])
      targets = set(t["locations"])
      while True:
        if not self.connected.is_set():
          print("waiting for the client to connect...")

        await self.connected.wait()
        try:
          removed = self.current - want
          if removed:
            await self.request_restart(removed)

          delta = want - self.current
          self.received = set()
          if delta:
            await self.send(self.ws, [{"cmd": "ReceivedItems", "index": self.sent, "items": self.network_items(delta)}])
            self.current += delta
            self.sent += sum(delta.values())

          break
        except self.ConnectionClosed:
          print("client disconnected while sending items, waiting for it to come back")
          await asyncio.sleep(0.1)

      ok = await self.wait_targets(targets)
      t["status"] = "pass" if ok else "fail"
      t["missing"] = sorted(targets - self.received)
      self.save()
      line = f"[{n}/{len(todo)}] {t['status'].upper()}  items: {fmt_items(want)}  locations: {len(targets) - len(t['missing'])}/{len(targets)}"
      print(line)
      for m in t["missing"]:
        print(f"    not received: {m}")

    tests_all = self.data["tests"]
    failed = [t for t in tests_all if t["status"] == "fail"]
    print(f"\ndone: {len(tests_all) - len(failed)} passed, {len(failed)} failed, {len(self.data['unexpected'])} unexpected checks")


async def serve_main(state, host, port):
  from websockets.asyncio.server import serve

  async with serve(state.handler, host, port, max_size=None):
    print(f"listening on {host}:{port}, connect your client as slot '{state.data['slot']}'")
    await state.run()


def cmd_start(args):
  with open(args.data) as f:
    data = json.load(f)

  if args.redo_failed:
    for t in data["tests"]:
      if t["status"] == "fail":
        t["status"] = None

  state = State(data, args.data, args.timeout)
  asyncio.run(serve_main(state, args.host, args.port))


def main():
  p = argparse.ArgumentParser(prog="ap-test-server")
  sub = p.add_subparsers(dest="command", required=True)
  i = sub.add_parser("init", help="grab slot info from a real AP server and build the test plan")
  i.add_argument("--slot", required=True)
  i.add_argument("--host", default="ap.localhost:80")
  i.add_argument("--password", default="")
  i.add_argument("--game", default="", help="only needed if the server doesn't support the IgnoreGame tag")
  i.add_argument("--yaml", default=None, help="player yaml, otherwise looked up in the players dir like the tracker does")
  i.add_argument("--out", default="./data.json")
  i.add_argument("--force", action="store_true")
  s = sub.add_parser("start", help="serve the test server and run the tests")
  s.add_argument("data")
  s.add_argument("--host", default="0.0.0.0")
  s.add_argument("--port", type=int, default=38281)
  s.add_argument("--timeout", type=float, default=30, help="seconds to wait for each test's checks")
  s.add_argument("--redo-failed", action="store_true")
  args = p.parse_args()
  {"init": cmd_init, "start": cmd_start}[args.command](args)


if __name__ == "__main__":
  main()

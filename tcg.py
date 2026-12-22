import io
import json
import os
import random
import re
from dataclasses import dataclass, field as dc_field

import discord
from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(__file__)
CARDS_JSON = os.path.join(ROOT, "tcg", "cards.json")

with open(CARDS_JSON) as f:
    CARD_DEFS = {c["id"]: c for c in json.load(f)}


def cost_str(cost):
    if not cost:
        return "free"
    names = {"fuel": "Fuel", "algae": "Algae", "coral": "Coral", "any": "Any"}
    parts = []
    for k in ("fuel", "algae", "coral", "any"):
        n = int((cost or {}).get(k, 0))
        if n:
            parts.append(f"{n} {names[k]}" if n > 1 else names[k])
    return " + ".join(parts) if parts else "free"


def resource_type(cid):
    d = CARD_DEFS[cid]
    if d["kind"] == "resource":
        return d["name"].lower()
    return None


def pay_cost(hand_ids, cost, *, any_fuel=False, blocked=None, extra_any=0):
    need = {k: int((cost or {}).get(k, 0)) for k in ("fuel", "algae", "coral")}
    need["any"] = int((cost or {}).get("any", 0)) + extra_any
    if sum(need.values()) == 0:
        return hand_ids[:], []
    left = need.copy()
    new_hand = []
    paid = []
    for cid in hand_ids:
        k = resource_type(cid)
        if blocked and k == blocked:
            new_hand.append(cid)
            continue
        picked = None
        if k and left[k] > 0:
            picked = k
        elif k and left["any"] > 0:
            picked = "any"
        elif any_fuel and left["fuel"] > 0:
            picked = "fuel"
        if picked:
            left[picked] -= 1
            paid.append(cid)
        else:
            new_hand.append(cid)
    if all(v == 0 for v in left.values()):
        return new_hand, paid
    return None, None


def can_pay(hand_ids, cost, **kwargs):
    return pay_cost(hand_ids, cost, **kwargs)[0] is not None


def card_def(cid):
    return CARD_DEFS[cid]


def card_name(cid):
    return CARD_DEFS[cid]["name"]


def card_kind(cid):
    return CARD_DEFS[cid]["kind"]


def card_image(cid):
    d = CARD_DEFS[cid]
    return Image.open(os.path.join(ROOT, d["image"])).convert("RGBA")


def card_image_bytes(cid):
    d = CARD_DEFS[cid]
    path = os.path.join(ROOT, d["image"])
    with open(path, "rb") as f:
        return f.read()


def card_file(cid, name="card.png"):
    return discord.File(io.BytesIO(card_image_bytes(cid)), filename=name)


DECK_IDS = []
for c in CARD_DEFS.values():
    if c["kind"] == "resource":
        DECK_IDS.extend([c["id"]] * 10)
    elif c["kind"] in ("team", "human"):
        DECK_IDS.append(c["id"])


MAX_TURNS = 20


@dataclass
class PlayerState:
    user_id: int
    hand: list = dc_field(default_factory=list)
    field: list = dc_field(default_factory=list)
    points: int = 0
    turn_multiplier: int = 1
    deck: list = dc_field(default_factory=list)
    hand_msg: object = None


@dataclass
class Game:
    channel_id: int
    players: dict
    turn_order: list
    turn_index: int = 0
    message_id: int | None = None
    log: list = dc_field(default_factory=list)
    turns_taken: int = 0
    card_counters: dict = dc_field(default_factory=dict)
    names: dict = dc_field(default_factory=dict)
    any_fuel_until: int = -1
    blocked_resource: str | None = None
    blocked_until: int = -1
    zone_defense_owner: int | None = None
    zone_defense_until: int = -1
    uno_reverse_owner: int | None = None
    uno_reverse_until: int = -1
    extra_draw_until: dict = dc_field(default_factory=dict)
    defended_until: dict = dc_field(default_factory=dict)
    turn_points: dict = dc_field(default_factory=dict)
    stacked: dict = dc_field(default_factory=dict)
    used_cards: set = dc_field(default_factory=set)

    def pay_kwargs(self, uid, action=False):
        kw = {
            "any_fuel": self.any_fuel_until > self.turns_taken,
            "blocked": self.blocked_resource
            if self.blocked_until > self.turns_taken
            else None,
            "extra_any": 0,
        }
        if (
            action
            and self.zone_defense_until > self.turns_taken
            and uid != self.zone_defense_owner
        ):
            kw["extra_any"] = 1
        return kw

    @property
    def current(self):
        return self.turn_order[self.turn_index % len(self.turn_order)]

    @property
    def round_num(self):
        return (self.turns_taken // max(1, len(self.turn_order))) + 1

    @property
    def over(self):
        return self.turns_taken >= MAX_TURNS

    def player(self, uid):
        return self.players.get(uid)

    def draw(self, uid, n=1):
        p = self.player(uid)
        drawn = []
        for _ in range(n):
            if not p.deck:
                break
            cid = p.deck.pop()
            p.hand.append(cid)
            drawn.append(cid)
        return drawn

    def can_play(self, uid, cid):
        p = self.player(uid)
        if not p or cid not in p.hand:
            return False, "that card isn't in your hand"
        kind = card_kind(cid)
        if kind == "resource":
            return (
                False,
                "resource cards are used to pay costs (keep them in your hand)",
            )
        if kind == "robot":
            return (
                False,
                "robot cards can't be played directly — play a team card to deploy one",
            )
        if kind == "team":
            for opt in card_def(cid).get("robots", []):
                ok, _ = self.can_play_team_robot(uid, cid, opt)
                if ok:
                    return True, ""
            return (
                False,
                "can't deploy any robot from this team (need the robot's cost / a free robot slot)",
            )
        if kind == "human":
            humans = [x for x in p.field if card_kind(x) == "human"]
            if len(humans) >= 1:
                return False, "max 1 human player in play"
        cost = card_def(cid).get("cost")
        rest = p.hand[:]
        rest.remove(cid)
        if not can_pay(rest, cost, **self.pay_kwargs(uid)):
            return False, f"can't pay cost: need {cost_str(cost)}"
        return True, ""

    def can_play_team_robot(self, uid, team_cid, robot_opt):
        p = self.player(uid)
        if not p or team_cid not in p.hand:
            return False, "team card not in hand"
        rid = robot_opt.get("robot_id")
        if rid is None:
            return False, "that robot card isn't available"
        robots = [x for x in p.field if card_kind(x) == "robot"]
        if len(robots) >= 3:
            return False, "max 3 robots in play"
        cost = robot_opt.get("cost") or {}
        rest = p.hand[:]
        rest.remove(team_cid)
        if not can_pay(rest, cost, **self.pay_kwargs(uid)):
            return False, f"can't pay cost: need {cost_str(cost)}"
        return True, ""

    def play_team_robot(self, uid, team_cid, robot_opt):
        ok, msg = self.can_play_team_robot(uid, team_cid, robot_opt)
        if not ok:
            return ok, msg
        p = self.player(uid)
        rid = robot_opt["robot_id"]
        cost = robot_opt.get("cost") or {}
        p.hand.remove(team_cid)
        new_hand, paid = pay_cost(p.hand, cost, **self.pay_kwargs(uid))
        if new_hand is None:
            p.hand.append(team_cid)
            return False, f"can't pay cost: {cost_str(cost)}"
        p.hand = new_hand
        p.field.append(rid)
        return True, ""

    def play(self, uid, cid):
        kind = card_kind(cid)
        if kind == "team":
            for opt in card_def(cid).get("robots", []):
                ok, _ = self.can_play_team_robot(uid, cid, opt)
                if ok:
                    return self.play_team_robot(uid, cid, opt)
            return (
                False,
                "can't deploy any robot from this team (need the robot's cost / a free robot slot)",
            )
        ok, msg = self.can_play(uid, cid)
        if not ok:
            return ok, msg
        p = self.player(uid)
        cost = card_def(cid).get("cost")
        p.hand.remove(cid)
        new_hand, paid = pay_cost(p.hand, cost, **self.pay_kwargs(uid))
        if new_hand is None:
            p.hand.append(cid)
            return False, f"can't pay cost: {cost_str(cost)}"
        p.hand = new_hand
        p.field.append(cid)
        note = f"{card_name(cid)} played"
        if paid:
            note += f" (paid: {', '.join(card_name(x) for x in paid)})"
        self.log.append(note)
        return True, ""


GAMES = {}


def new_game(channel_id, user_ids, names=None):
    names = names or {}
    players = {}
    for uid in user_ids:
        deck = DECK_IDS[:]
        random.shuffle(deck)
        players[uid] = PlayerState(user_id=uid, deck=deck)
    g = Game(
        channel_id=channel_id, players=players, turn_order=list(user_ids), names=names
    )
    for uid in user_ids:
        g.draw(uid, 7)
    GAMES[channel_id] = g
    return g


def _counter(game, uid, cid):
    return game.card_counters.get((uid, cid), 0)


def _add_counter(game, uid, cid, n=1):
    k = (uid, cid)
    game.card_counters[k] = game.card_counters.get(k, 0) + n
    return game.card_counters[k]


def _set_counter(game, uid, cid, v):
    game.card_counters[(uid, cid)] = v


def _has_passive(game, uid, name):
    p = game.player(uid)
    return any(
        a.get("name") == name for c in p.field for a in card_def(c).get("actions", [])
    )


CHOICE_ACTIONS = {
    "Defense Bot",
    "Event Winner",
    "Alliance",
    "BIO WHAT",
    "Offseason Comp",
    "De-Algify",
    "Defend",
    "Tag Team",
    "Mafia Homework",
    "LARP",
    "Kabackread",
    "Confusion",
    "Happy Birthday",
}
TRENCH_DUMPERS = {
    "Overload",
    "Lemon Puff",
}


def _protected(game, owner_uid, cid):
    return any(
        a.get("name") == "Good Driving (passive)"
        for a in card_def(cid).get("actions", [])
    )


def _team_options(game, uid, predicate=None):
    p = game.player(uid)
    out = []
    for cid in p.hand:
        if card_kind(cid) != "team":
            continue
        for j, opt in enumerate(card_def(cid).get("robots", [])):
            if opt.get("robot_id") not in CARD_DEFS:
                continue
            if predicate and not predicate(opt):
                continue
            out.append((cid, j, opt))
    return out


def _free_robot_slots(game, uid):
    p = game.player(uid)
    return 3 - sum(1 for c in p.field if card_kind(c) == "robot")


def _deploy_from_team(game, uid, team_cid, opt, free=False):
    p = game.player(uid)
    cost = {} if free else (opt.get("cost") or {})
    rest = p.hand[:]
    rest.remove(team_cid)
    if not free:
        new_hand, paid = pay_cost(rest, cost, **game.pay_kwargs(uid))
        if new_hand is None:
            return False, f"can't pay cost: {cost_str(cost)}"
    else:
        new_hand, paid = rest, []
    p.hand = new_hand
    p.field.append(opt["robot_id"])
    note = (
        f"deployed **{card_name(opt['robot_id'])}** from {card_def(team_cid)['name']}"
    )
    note += (
        " (free)"
        if free
        else (f" (paid: {', '.join(card_name(x) for x in paid)})" if paid else "")
    )
    return True, note


def _field_choices(game, uid, owner_uid, predicate=None):
    p = game.player(owner_uid)
    out = []
    for idx, cid in enumerate(p.field):
        if predicate and not predicate(cid):
            continue
        out.append(
            (
                f"{game.names.get(owner_uid, owner_uid)}'s {card_name(cid)}",
                f"field:{owner_uid}:{idx}",
            )
        )
    return out


def _resolve_field_token(game, token):
    _, uid_s, idx_s = token.split(":")
    uid, idx = int(uid_s), int(idx_s)
    p = game.player(uid)
    return uid, idx, p.field[idx]


def _robot_actions(game, owner_uid, predicate=None):
    p = game.player(owner_uid)
    out = []
    for cid in p.field:
        if card_kind(cid) != "robot":
            continue
        if game.defended_until.get((owner_uid, cid), -1) > game.turns_taken:
            continue
        if (
            game.card_counters.get((owner_uid, cid, "disabled"))
            or (game.current, cid) in game.used_cards
        ):
            continue
        for ai, a in enumerate(card_def(cid).get("actions", [])):
            if (
                "(passive)" in a.get("name", "").lower()
                or a.get("name") in CHOICE_ACTIONS
            ):
                continue
            if predicate and not predicate(cid, a):
                continue
            out.append(
                (
                    f"{card_name(cid)} — {a['name']} ({cost_str(a.get('cost'))})",
                    f"ability:{owner_uid}:{cid}:{ai}",
                )
            )
    return out


def resolve_action(
    game: Game,
    uid: int,
    cid: int,
    action_index: int,
    paid_cards=None,
    choice=None,
    free=False,
):
    """Apply an action. Returns (points_gained, notes, prompt) where prompt is
    None when resolved, or (question, [(label, value), ...], multi) when a target must be picked."""
    d = CARD_DEFS[cid]
    a = d["actions"][action_index]
    name = a.get("name", "")
    text = (a.get("text") or "").strip()
    tl = text.lower()
    p = game.player(uid)
    opp_id = next((u for u in game.turn_order if u != uid), None)
    opp = game.player(opp_id) if opp_id else None
    notes = []
    pts = 0
    paid_cards = paid_cards or []
    tokens = choice.split("|") if choice else None

    def gain(n):
        nonlocal pts
        n = int(n)
        if n == 0:
            return
        actual = n * max(1, p.turn_multiplier)
        redirect = (
            game.uno_reverse_owner is not None
            and game.uno_reverse_owner != uid
            and game.uno_reverse_until > game.turns_taken
        )
        target = game.player(game.uno_reverse_owner) if redirect else p
        target.points += actual
        game.turn_points[uid] = game.turn_points.get(uid, 0) + actual
        pts += 0 if redirect else actual
        if redirect:
            notes.append(
                f"+{actual} pts redirected to <@{target.user_id}> (Uno Reverse)"
            )
        elif p.turn_multiplier > 1 and n > 0:
            notes.append(f"+{actual} pts ({n} x{p.turn_multiplier} multiplier)")
        else:
            notes.append(f"{'+' if actual >= 0 else ''}{actual} pts")

    def ask(question, options, multi=False):
        return 0, notes, (question, options, multi)

    def done():
        if not free and int((a.get("cost") or {}).get("algae", 0)) > 0:
            for u in game.turn_order:
                if _has_passive(game, u, "Oops! All Coral (passive)"):
                    holder = game.player(u)
                    holder.points += 1
                    notes.append(f"+1 pt for {game.names.get(u, u)} (Oops! All Coral)")
        return pts, notes, None

    if name == "Defense Bot" and not tokens:
        opts = (
            _field_choices(
                game,
                uid,
                opp_id,
                lambda c: card_kind(c) == "robot" and not _protected(game, opp_id, c),
            )
            if opp
            else []
        )
        return (
            ask("Discard which opponent robot?", opts)
            if opts
            else (0, ["no opponent robot to discard"], None)
        )

    if name == "Event Winner" and not tokens:
        opts = []
        for idx, old in enumerate(p.field):
            if card_kind(old) != "robot" or old == cid:
                continue
            old_cost = sum((card_def(old).get("cost") or {}).values())
            for tc, j, opt in _team_options(
                game, uid, lambda o: sum((o.get("cost") or {}).values()) > old_cost
            ):
                rest = p.hand[:]
                rest.remove(tc)
                if can_pay(rest, opt.get("cost"), **game.pay_kwargs(uid)):
                    opts.append(
                        (
                            f"{card_name(old)} → {card_name(opt['robot_id'])} ({cost_str(opt.get('cost'))})",
                            f"swap:{idx}:{tc}:{j}",
                        )
                    )
        return (
            ask("Swap which robot for a higher-cost one?", opts)
            if opts
            else (0, ["no higher-cost swap available"], None)
        )

    if name == "Alliance" and cid == 17 and not tokens:
        opts = [
            (card_name(c), f"field:{uid}:{idx}")
            for idx, c in enumerate(p.field)
            if card_kind(c) == "robot"
        ]
        return (
            ask("Discard which robot cards? (3 pts each)", opts, multi=True)
            if opts
            else (0, ["no robot cards to discard"], None)
        )

    if name == "BIO WHAT" and not tokens:
        opts = [
            (f"{card_name(c)}", f"hand:{idx}:{c}") for idx, c in enumerate(p.hand[:25])
        ]
        return (
            ask("Stack which cards on Kaos?", opts, multi=True)
            if opts
            else (0, ["no cards in hand"], None)
        )

    if name == "Offseason Comp" and not tokens:
        opts = (
            [
                (
                    f"{card_name(o['robot_id'])} ({cost_str(o.get('cost'))})",
                    f"team:{tc}:{j}",
                )
                for tc, j, o in _team_options(
                    game, uid, lambda o: sum((o.get("cost") or {}).values()) == 2
                )
            ]
            if _free_robot_slots(game, uid) > 0
            else []
        )
        return (
            ask("Play which 2-game-piece robot for free?", opts)
            if opts
            else (
                0,
                ["no 2-game-piece robot on a team card in hand / no free robot slot"],
                None,
            )
        )

    if name == "De-Algify" and not tokens:
        opts = _robot_actions(
            game,
            uid,
            lambda c, act: c != cid
            and int((act.get("cost") or {}).get("coral", 0)) > 0,
        )
        return (
            ask("Use which coral-cost ability for free?", opts)
            if opts
            else (0, ["no coral-cost ability on another robot"], None)
        )

    if name == "Defend" and not tokens:
        opts = (
            _field_choices(
                game,
                uid,
                opp_id,
                lambda c: card_kind(c) == "robot" and not _protected(game, opp_id, c),
            )
            if opp
            else []
        )
        return (
            ask("Prevent which opponent robot from using actions next turn?", opts)
            if opts
            else (0, ["no opponent robot to block"], None)
        )

    if name == "Tag Team" and not tokens:
        opts = [
            (card_name(c), f"field:{uid}:{idx}")
            for idx, c in enumerate(p.field)
            if card_kind(c) == "robot" and c != cid
        ]
        return (
            ask("Tag out which of your robots?", opts)
            if opts
            else (0, ["no other robot to tag out"], None)
        )

    if name == "Mafia Homework" and not tokens:
        kinds = sorted({resource_type(c) for c in p.hand if resource_type(c)})
        opts = [(k.title(), f"res:{k}") for k in kinds]
        return (
            ask("Break which game piece?", opts)
            if opts
            else (0, ["no game piece in hand to discard"], None)
        )

    if name == "LARP" and not tokens:
        opts = _robot_actions(game, opp_id) if opp else []
        return (
            ask("Use which opposing robot ability (pay its normal cost)?", opts)
            if opts
            else (0, ["no opponent robot ability available"], None)
        )

    if name == "Kabackread" and not tokens:
        opts = []
        for other in game.turn_order:
            for idx, c in enumerate(game.player(other).field):
                if card_kind(c) == "robot":
                    opts.append(
                        (
                            f"{game.names.get(other, other)}'s {card_name(c)} ({cost_str(card_def(c).get('cost'))})",
                            f"field:{other}:{idx}",
                        )
                    )
        return (
            ask("Remove which robot (pay its deploy cost)?", opts)
            if opts
            else (0, ["no robot in play"], None)
        )

    if name == "Alliance" and cid == 43 and not tokens:
        opts = []
        avail = [
            o for o in _team_options(game, uid) if _free_robot_slots(game, uid) >= 2
        ]
        for i in range(len(avail)):
            for j in range(i + 1, len(avail)):
                tc1, _, o1 = avail[i]
                tc2, _, o2 = avail[j]
                if tc1 == tc2:
                    continue
                cost = max(
                    [o1.get("cost") or {}, o2.get("cost") or {}],
                    key=lambda c: sum(c.values()),
                )
                rest = p.hand[:]
                rest.remove(tc1)
                rest.remove(tc2)
                if can_pay(rest, cost, **game.pay_kwargs(uid)):
                    opts.append(
                        (
                            f"{card_name(o1['robot_id'])} + {card_name(o2['robot_id'])} ({cost_str(cost)})",
                            f"pair:{tc1}:{avail[i][1]};{tc2}:{avail[j][1]}",
                        )
                    )
        return (
            ask("Play which two robots for the cost of one?", opts[:25])
            if opts
            else (0, ["no affordable robot pair in hand"], None)
        )

    if name == "Confusion" and not tokens:
        opts = []
        for other in game.turn_order:
            for idx, c in enumerate(game.player(other).field):
                if card_kind(c) == "robot":
                    opts.append(
                        (
                            f"{game.names.get(other, other)}'s {card_name(c)}",
                            f"field:{other}:{idx}",
                        )
                    )
        return (
            ask("Swap which two robots on the field?", opts, multi=True)
            if len(opts) >= 2
            else (0, ["need two robots on the field"], None)
        )

    if name == "Alliance Captain" and not tokens:
        opts = (
            [
                (
                    f"{card_name(o['robot_id'])} ({cost_str(o.get('cost'))})",
                    f"team:{tc}:{j}",
                )
                for tc, j, o in _team_options(game, uid)
            ]
            if _free_robot_slots(game, uid) > 0
            else []
        )
        return (
            ask("Play which robot for free?", opts)
            if opts
            else (0, ["no robot on a team card in hand / no free robot slot"], None)
        )

    if name == "Happy Birthday" and not tokens:
        opts = [(k.title(), f"res:{k}") for k in ("fuel", "algae", "coral")]
        return ask("Which game piece do you want as a gift?", opts)

    if (
        name == "Corral"
        or name == "Refrigerator"
        or ("draw 2 cards" in tl and "score" not in tl)
    ):
        drawn = game.draw(uid, 2)
        notes.append(f"drew {len(drawn)} cards")
    elif name in ("Quarrel", "Steal") and (
        tl.startswith("steal a random card") or cid == 21
    ):
        if opp and opp.hand:
            stolen = random.choice(opp.hand)
            opp.hand.remove(stolen)
            p.hand.append(stolen)
            notes.append(f"stole {card_name(stolen)} from opponent")
        else:
            notes.append("nothing to steal")
    elif name == "Literally just an intake":
        game.any_fuel_until = game.turns_taken + 1
        notes.append("any card can be used as fuel for other abilities this turn")
    elif name == "Defense Bot":
        owner, idx, target = _resolve_field_token(game, tokens[0])
        game.player(owner).field.pop(idx)
        notes.append(f"discarded {card_name(target)}")
    elif name == "Ascend":
        coral = _counter(game, uid, cid)
        gain(coral * 2)
        notes.append(f"({coral} coral on card)")
    elif name == "Descend":
        n = _add_counter(game, uid, cid, 1)
        notes.append(f"coral on card: {n}")
    elif name == "Event Winner":
        _, old_idx, tc_s, j_s = tokens[0].split(":")
        old = p.field[int(old_idx)]
        tc, j = int(tc_s), int(j_s)
        opt = card_def(tc)["robots"][j]
        ok, msg = _deploy_from_team(game, uid, tc, opt)
        if not ok:
            notes.append(msg)
        else:
            p.field.remove(old)
            notes.append(
                f"swapped {card_name(old)} for {card_name(opt['robot_id'])}; {msg}"
            )
    elif name == "Autonomous":
        flips = [random.choice(["heads", "tails"]) for _ in range(4)]
        heads = sum(1 for f in flips if f == "heads")
        notes.append(f"flips: {', '.join(flips)}")
        gain(heads * 3)
    elif name == "Fill the Barge":
        count = sum(
            1
            for who in game.players.values()
            for c in who.field
            if card_kind(c) == "robot" and (card_def(c).get("cost") or {}).get("algae")
        )
        gain(count * 5)
        notes.append(f"({count} robots whose cost includes algae on the field)")
    elif name == "Unload":
        fuel_used = sum(1 for x in paid_cards if resource_type(x) == "fuel")
        if fuel_used == 0:
            fuel_used = int((a.get("cost") or {}).get("fuel", 0))
        gain(fuel_used * 4)
        notes.append(f"({fuel_used} fuel used)")
    elif name == "Trendsetter":
        count = sum(
            1
            for who in game.players.values()
            for c in who.field
            if card_name(c) in TRENCH_DUMPERS
        )
        gain(count * 5)
        notes.append(f"({count} trench dumpers on the field)")
    elif name == "Coral Shot":
        coral = _counter(game, uid, cid)
        gain(2 + coral)
        notes.append(f"(2 + {coral} coral on card)")
    elif name == "Fine Tune":
        n = _add_counter(game, uid, cid, 1)
        notes.append(f"placed coral on card (total {n})")
    elif name == "Dye Rotor":
        n = len(p.hand)
        p.hand = []
        gain(n)
        notes.append(f"discarded {n} cards from hand")
    elif name == "BIO WHAT":
        stack = game.stacked.setdefault((uid, cid), [])
        stacked = 0
        for _, idx_s, cid_s in sorted(
            (t.split(":") for t in tokens), key=lambda t: -int(t[1])
        ):
            idx, card = int(idx_s), int(cid_s)
            if idx < len(p.hand) and p.hand[idx] == card:
                p.hand.pop(idx)
                stack.append(card)
                _add_counter(game, uid, cid, 1)
                stacked += 1
        notes.append(
            f"stacked {stacked} cards on {card_name(cid)} (total {_counter(game, uid, cid)})"
        )
    elif name == "BIO MECHS":
        n = _counter(game, uid, cid)
        gain(n)
        _set_counter(game, uid, cid, 0)
        game.stacked.pop((uid, cid), None)
        notes.append(f"scored {n} stacked cards and cleared")
    elif name == "Offseason Comp":
        tc, j = map(int, tokens[0].split(":")[1:])
        ok, msg = _deploy_from_team(game, uid, tc, card_def(tc)["robots"][j], free=True)
        notes.append(msg)
    elif name == "Alliance" and cid == 17:
        targets = sorted(
            (_resolve_field_token(game, tok)[:2] for tok in tokens), key=lambda x: -x[1]
        )
        removed = 0
        for owner, idx in targets:
            game.player(owner).field.pop(idx)
            removed += 1
        gain(removed * 3)
        notes.append(f"discarded {removed} robot cards")
    elif name == "Perfect Offseason":
        delta = game.turn_points.get(uid, 0)
        if delta:
            p.points += delta
            game.turn_points[uid] += delta
        p.turn_multiplier = 2
        notes.append("points this turn are doubled")
    elif name == "Deep Climb":
        gain(12)
        game.card_counters[(uid, cid, "disabled")] = 1
        notes.append("this robot is disabled for the rest of the match")
    elif name == "Climb":
        gain(15)
        game.card_counters[(uid, cid, "disabled")] = 1
        notes.append("this robot is disabled for the rest of the match")
    elif name == "L1 Demon":
        gain(2)
        drawn = game.draw(uid, 1)
        notes.append(f"drew {len(drawn)} cards")
    elif name == "Shoot on the move":
        fuel_cards = [x for x in p.hand if resource_type(x) == "fuel"]
        for x in fuel_cards:
            p.hand.remove(x)
        gain(len(fuel_cards) * 2)
        notes.append(f"played {len(fuel_cards)} fuel for points")
        drawn = []
        while p.deck:
            c = p.deck.pop()
            p.hand.append(c)
            drawn.append(c)
            if resource_type(c) == "fuel":
                break
        notes.append(f"drew {len(drawn)} cards until fuel")
    elif name == "Steal" and cid == 28:
        gain(2)
        if opp:
            opp.points -= 2
            notes.append("opponent lost 2 pts")
    elif name == "Defend":
        owner, idx, target = _resolve_field_token(game, tokens[0])
        game.defended_until[(owner, target)] = game.turns_taken + 2
        notes.append(f"{card_name(target)} cannot use actions next turn")
    elif name == "Tag Team":
        owner, idx, target = _resolve_field_token(game, tokens[0])
        game.player(owner).field.pop(idx)
        notes.append(f"tagged out {card_name(target)} for {card_name(cid)}")
    elif name == "De-Algify":
        _, other_uid, other_s, ai_s = tokens[0].split(":")
        other, other_ai = int(other_s), int(ai_s)
        game.used_cards.add((uid, other))
        sub_pts, sub_notes, sub_prompt = resolve_action(
            game, uid, other, other_ai, paid_cards=[], free=True
        )
        pts += sub_pts
        notes.append(
            f"used {card_name(other)} — {card_def(other)['actions'][other_ai]['name']} for free"
        )
        notes.extend(sub_notes)
    elif name == "Zone Defense":
        game.zone_defense_owner = uid
        game.zone_defense_until = game.turns_taken + 2
        notes.append("opponent's robot abilities cost +1 game piece next turn")
    elif name == "Algae Yeet":
        flip = random.choice(["heads", "tails"])
        notes.append(f"flip: {flip}")
        if flip == "heads":
            algae = [x for x in p.hand if resource_type(x) == "algae"]
            if algae:
                p.hand.remove(algae[0])
                n = _add_counter(game, uid, cid, 1)
                notes.append(f"placed algae from hand on card (total {n})")
            else:
                notes.append("no algae in hand to place")
        else:
            algae = _counter(game, uid, cid)
            gain(algae * 2)
    elif name == "Barge Scoring":
        gain(3)
    elif name == "Rebuild to Lemon Puff":
        owner = next((u for u in game.turn_order if cid in game.player(u).field), uid)
        f = game.player(owner).field
        if cid in f:
            puff = next(
                c["id"] for c in CARD_DEFS.values() if c["name"] == "Lemon Puff"
            )
            f[f.index(cid)] = puff
            notes.append("rebuilt into **Lemon Puff**")
        else:
            notes.append("Croquembouche is no longer in play")
    elif name == "Expand":
        game.extra_draw_until[uid] = game.turns_taken + 3
        notes.append("draw +1 card next turn")
    elif name == "Alliance Captain":
        tc, j = map(int, tokens[0].split(":")[1:])
        ok, msg = _deploy_from_team(game, uid, tc, card_def(tc)["robots"][j], free=True)
        notes.append(msg)
    elif name == "Mafia Homework":
        res = tokens[0].split(":", 1)[1]
        for x in p.hand[:]:
            if resource_type(x) == res:
                p.hand.remove(x)
                break
        game.blocked_resource = res
        game.blocked_until = game.turns_taken + 3
        notes.append(f"broke {res} — neither player can use it during their next turn")
    elif name == "LARP":
        _, other_uid, other_s, ai_s = tokens[0].split(":")
        other, other_ai = int(other_s), int(ai_s)
        act = card_def(other)["actions"][other_ai]
        cost = act.get("cost") or {}
        new_hand, paid_act = pay_cost(p.hand, cost, **game.pay_kwargs(uid, action=True))
        if new_hand is None:
            notes.append(f"can't pay cost: {cost_str(cost)}")
        else:
            p.hand = new_hand
            if cid in p.field:
                p.field.remove(cid)
            game.used_cards.add((uid, other))
            sub_pts, sub_notes, sub_prompt = resolve_action(
                game, uid, other, other_ai, paid_cards=paid_act
            )
            pts += sub_pts
            notes.append(
                f"used opposing {card_name(other)} — {act['name']}; discarded {card_name(cid)}"
            )
            notes.extend(sub_notes)
    elif name == "Uno Reverse":
        game.uno_reverse_owner = uid
        game.uno_reverse_until = game.turns_taken + 2
        notes.append("opponent's points next turn come to you instead")
    elif name == "Kabackread":
        owner, idx, target = _resolve_field_token(game, tokens[0])
        cost = card_def(target).get("cost") or {}
        new_hand, paid_bot = pay_cost(p.hand, cost, **game.pay_kwargs(uid))
        if new_hand is None:
            notes.append(f"can't pay cost: {cost_str(cost)}")
        else:
            p.hand = new_hand
            game.player(owner).field.pop(idx)
            notes.append(
                f"removed {card_name(target)} (paid: {', '.join(card_name(x) for x in paid_bot) or 'free'})"
            )
    elif name == "Alliance" and cid == 43:
        left_s, right_s = tokens[0].split(":", 1)[1].split(";")
        tc1, j1 = map(int, left_s.split(":"))
        tc2, j2 = map(int, right_s.split(":"))
        o1, o2 = card_def(tc1)["robots"][j1], card_def(tc2)["robots"][j2]
        cost = max(
            [o1.get("cost") or {}, o2.get("cost") or {}], key=lambda c: sum(c.values())
        )
        rest = [x for x in p.hand if x not in (tc1, tc2)]
        new_hand, paid_both = pay_cost(rest, cost, **game.pay_kwargs(uid))
        if new_hand is None:
            notes.append(f"can't pay cost: {cost_str(cost)}")
        else:
            p.hand = new_hand
            p.field.extend([o1["robot_id"], o2["robot_id"]])
            notes.append(
                f"played **{card_name(o1['robot_id'])}** + **{card_name(o2['robot_id'])}** "
                f"(paid: {', '.join(card_name(x) for x in paid_both) or 'free'})"
            )
    elif name == "Confusion":
        ta, tb = [_resolve_field_token(game, tok) for tok in tokens[:2]]
        pa, pb = game.player(ta[0]), game.player(tb[0])
        if ta[0] == tb[0] or ta[2] == tb[2]:
            notes.append("pick two robots on opposing sides")
        else:
            pa.field[ta[1]] = tb[2]
            pb.field[tb[1]] = ta[2]
            notes.append(
                f"swapped {card_name(ta[2])} and {card_name(tb[2])} between players"
            )
    elif name == "Happy Birthday":
        res = tokens[0].split(":", 1)[1]
        p.hand.append({"fuel": 0, "algae": 1, "coral": 2}[res])
        notes.append(f"added a {res} to your hand as a gift")
    elif name == "@ everyone":
        drawn = []
        while p.deck:
            c = p.deck.pop()
            p.hand.append(c)
            drawn.append(c)
            if card_kind(c) == "human":
                break
        notes.append(f"drew {len(drawn)} cards until Human Player")
    elif "score" in tl:
        m = re.search(r"score (\d+) points?(?! for)", tl)
        if m:
            gain(int(m.group(1)))
        else:
            notes.append(f"auto-score couldn't parse this effect ({text})")
    elif "draw" in tl:
        m = re.search(r"draw (\d+)", tl)
        n = int(m.group(1)) if m else 1
        drawn = game.draw(uid, n)
        notes.append(f"drew {len(drawn)} cards")
    else:
        notes.append("no auto-effect")

    return done()


def render_hand(hand_ids):
    if not hand_ids:
        img = Image.new("RGB", (400, 120), (35, 35, 40))
        d = ImageDraw.Draw(img)
        d.text((20, 50), "hand is empty", fill=(255, 255, 255))
        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()
    card_w, card_h = 180, 252
    cols = min(5, len(hand_ids))
    rows = (len(hand_ids) + cols - 1) // cols
    pad = 10
    W = cols * (card_w + pad) + pad
    H = rows * (card_h + pad) + pad
    canvas = Image.new("RGBA", (W, H), (35, 35, 40, 255))
    for idx, cid in enumerate(hand_ids):
        r, c = divmod(idx, cols)
        x = pad + c * (card_w + pad)
        y = pad + r * (card_h + pad)
        img = card_image(cid).resize((card_w, card_h), Image.LANCZOS)
        canvas.alpha_composite(img, (x, y))
    out = io.BytesIO()
    canvas.convert("RGB").save(out, format="PNG")
    return out.getvalue()


def render_board(game: Game) -> bytes:
    W, H = 1400, 900
    bg = Image.new("RGBA", (W, H), (30, 30, 30, 255))
    draw = ImageDraw.Draw(bg)
    draw.rectangle([0, 0, W, H // 2], fill=(122, 52, 52, 255))
    draw.rectangle([0, H // 2, W, H], fill=(46, 72, 122, 255))
    try:
        font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 22)
        font_sm = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 15)
    except Exception:
        font = ImageFont.load_default()
        font_sm = font

    pad = 30
    row_h = (H - pad * 3) // 2
    card_h = row_h - 60
    card_w = int(card_h * (180 / 252))

    for i, uid in enumerate(game.turn_order[:2]):
        p = game.player(uid)
        top = i == 0
        y0 = pad if top else pad * 2 + row_h
        name = (game.names.get(uid) or str(uid))[:24]
        draw.text((pad, y0), name, fill=(245, 245, 245, 240), font=font)
        robots = [x for x in p.field if card_kind(x) == "robot"]
        humans = [x for x in p.field if card_kind(x) == "human"]
        others = [x for x in p.field if card_kind(x) not in ("robot", "human")]
        slots = [
            ("Robot 1", robots[0] if len(robots) > 0 else None),
            ("Robot 2", robots[1] if len(robots) > 1 else None),
            ("Robot 3", robots[2] if len(robots) > 2 else None),
            ("Human", humans[0] if humans else None),
        ]
        x = pad
        y = y0 + 34
        for idx_slot, (label, cid) in enumerate(slots):
            draw.rectangle(
                [x, y, x + card_w, y + card_h], outline=(255, 255, 255, 70), width=2
            )
            draw.text((x + 6, y + 6), label, fill=(255, 255, 255, 120), font=font_sm)
            if cid is not None:
                img = card_image(cid).resize((card_w, card_h), Image.LANCZOS)
                bg.alpha_composite(img, (x, y))
                stack = game.stacked.get((uid, cid), [])
                if stack:
                    tw = max(28, card_w // 5)
                    th = int(tw * 252 / 180)
                    shown = stack[-4:]
                    for sidx, scid in enumerate(shown):
                        off = len(shown) - 1 - sidx
                        tx = x + card_w - tw - 4 - off * (tw // 3)
                        ty = y + card_h - th - 4 - off * (th // 5)
                        bg.alpha_composite(
                            card_image(scid).resize((tw, th), Image.LANCZOS), (tx, ty)
                        )
                        draw.rectangle(
                            [tx, ty, tx + tw, ty + th],
                            outline=(255, 255, 255, 180),
                            width=1,
                        )
                    if len(stack) > 4:
                        draw.text(
                            (x + card_w - tw - 4, y + card_h - th - 20),
                            f"+{len(stack) - 4}",
                            fill=(255, 255, 255, 255),
                            font=font_sm,
                        )
            x += card_w + (60 if idx_slot == 2 else 18)
        if others:
            ox = x + 10
            for j, cid in enumerate(others[-2:]):
                img = card_image(cid).resize(
                    (int(card_w * 0.6), int(card_h * 0.6)), Image.LANCZOS
                )
                bg.alpha_composite(img, (ox, y + 22 + j * 18))

    out = io.BytesIO()
    bg.convert("RGB").save(out, format="PNG")
    return out.getvalue()


def board_description(game: Game):
    lines = [f"**Turn {min(game.turns_taken + 1, MAX_TURNS)} / {MAX_TURNS}**"]
    for uid in game.turn_order:
        p = game.player(uid)
        marker = "👉 " if (game.current == uid and not game.over) else ""
        lines.append(
            f"{marker}<@{uid}> — {p.points} pts | {len(p.hand)} cards in hand, {len(p.deck)} in deck"
        )
    if game.log:
        lines.append("")
        lines.append("**This turn:**")
        lines.extend(f"- {entry}" for entry in game.log)
    if game.over:
        ranked = sorted(
            game.turn_order, key=lambda u: game.player(u).points, reverse=True
        )
        lines.append("")
        if (
            len(ranked) == 2
            and game.player(ranked[0]).points == game.player(ranked[1]).points
        ):
            lines.append("**Game over — tie!**")
        else:
            lines.append(f"**Game over — winner: <@{ranked[0]}>!**")
    return "\n".join(lines)


def hand_play_options(game: Game, user_id: int):
    p = game.player(user_id)
    out = []
    for i, cid in enumerate(p.hand):
        d = card_def(cid)
        kind = d.get("kind")
        if kind == "team":
            prefix = d["name"].split()[0]
            for j, opt in enumerate(d.get("robots", [])):
                rid = opt.get("robot_id")
                if rid is None:
                    continue
                rname = card_name(rid)
                cost = cost_str(opt.get("cost"))
                label = f"{prefix} | {rname}" + (f" ({cost})" if cost != "free" else "")
                out.append((label[:80], f"tcg_hp:{i}:{j}", "team", cid, opt))
        elif kind == "human":
            cost = cost_str(d.get("cost"))
            label = d["name"] + (f" ({cost})" if cost != "free" else "")
            out.append((label[:80], f"tcg_hp:{i}:h", "human", cid, None))
    return out


class HandView(discord.ui.View):
    def __init__(self, game: Game, user_id: int):
        super().__init__(timeout=300)
        self.game = game
        self.user_id = user_id
        for label, custom_id, kind, cid, opt in hand_play_options(game, user_id)[:25]:
            ok, _ = (
                game.can_play_team_robot(user_id, cid, opt)
                if kind == "team"
                else game.can_play(user_id, cid)
            )
            btn = discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.primary
                if ok
                else discord.ButtonStyle.secondary,
                disabled=not ok,
                custom_id=custom_id,
            )
            btn.callback = self._make_callback(cid, kind, opt)
            self.add_item(btn)
        if not self.children:
            self.add_item(
                discord.ui.Button(
                    label="No playable cards",
                    style=discord.ButtonStyle.secondary,
                    disabled=True,
                )
            )

    def _make_callback(self, cid, kind, opt):
        async def cb(interaction: discord.Interaction):
            if interaction.user.id != self.user_id:
                return await interaction.response.send_message(
                    "this isn't your menu", ephemeral=True
                )
            if self.game.over:
                return await interaction.response.send_message(
                    "game is over (20 turns played)", ephemeral=True
                )
            if interaction.user.id != self.game.current:
                return await interaction.response.send_message(
                    f"it's not your turn — it's <@{self.game.current}>'s turn",
                    ephemeral=True,
                )
            idx = int(interaction.data["custom_id"].split(":")[1])
            p = self.game.player(self.user_id)
            if idx >= len(p.hand) or p.hand[idx] != cid:
                return await interaction.response.send_message(
                    "your hand changed — press Hand again", ephemeral=True
                )
            if kind == "team":
                ok, msg = self.game.play_team_robot(self.user_id, cid, opt)
                rid = opt["robot_id"]
                played = f"**{card_def(cid)['name']}** and deployed **{card_name(rid)}** (cost: {cost_str(opt.get('cost'))})"
            else:
                ok, msg = self.game.play(self.user_id, cid)
                played = f"**{card_name(cid)}**"
            if not ok:
                return await interaction.response.send_message(msg, ephemeral=True)
            self.game.log.append(
                f"<@{self.user_id}> played {DETAIL_RE.sub('', played)}."
            )
            await interaction.response.defer(ephemeral=True)
            await update_board_message(interaction, self.game)

        return cb


DETAIL_RE = re.compile(r"\s*\([^)]{2,}\)")


def clean_notes(notes):
    out = []
    for n in notes:
        if (
            n.startswith(("flips:", "flip:"))
            or "couldn't parse" in n
            or n == "no auto-effect"
        ):
            continue
        n = DETAIL_RE.sub("", n).strip().rstrip(";").strip()
        if n:
            out.append(n)
    return out


async def dismiss_menu(interaction):
    try:
        await interaction.message.delete()
    except discord.HTTPException:
        pass


async def finish_action(
    interaction, game, uid, cid, ai, paid_cards=None, choice=None, free=False
):
    try:
        pts, notes, prompt = resolve_action(
            game, uid, cid, ai, paid_cards, choice, free
        )
    except (IndexError, ValueError, KeyError) as exc:
        pts, notes, prompt = 0, [f"target no longer valid ({exc})"], None
    d = card_def(cid)
    a = d["actions"][ai]
    if prompt:
        question, options, multi = prompt
        if not options:
            return await interaction.response.send_message(
                "; ".join(notes) or "no valid targets", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                question,
                view=ChoiceView(game, uid, cid, ai, options, multi),
                ephemeral=True,
            )
            await dismiss_menu(interaction)
            return
    results = clean_notes(notes)
    result_str = f": {'; '.join(results)}" if results else ""
    game.log.append(f"<@{uid}> used **{d['name']} — {a['name']}**{result_str}")
    game.used_cards.add((uid, cid))
    await interaction.response.defer(ephemeral=True)
    await dismiss_menu(interaction)
    await update_board_message(interaction, game)


class ChoiceSelect(discord.ui.Select):
    def __init__(self, game, user_id, cid, ai, options, multi):
        super().__init__(
            placeholder="Pick a target",
            options=[
                discord.SelectOption(label=l[:100], value=v[:100])
                for l, v in options[:25]
            ],
            min_values=1,
            max_values=min(25, len(options)) if multi else 1,
        )
        self.game = game
        self.user_id = user_id
        self.cid = cid
        self.ai = ai

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            return await interaction.response.send_message(
                "this isn't your menu", ephemeral=True
            )
        if self.game.over:
            return await interaction.response.send_message(
                "game is over (20 turns played)", ephemeral=True
            )
        if interaction.user.id != self.game.current:
            return await interaction.response.send_message(
                f"it's not your turn — it's <@{self.game.current}>'s turn",
                ephemeral=True,
            )
        await finish_action(
            interaction,
            self.game,
            self.user_id,
            self.cid,
            self.ai,
            choice="|".join(self.values),
        )


class ChoiceView(discord.ui.View):
    def __init__(self, game, user_id, cid, ai, options, multi):
        super().__init__(timeout=120)
        self.add_item(ChoiceSelect(game, user_id, cid, ai, options, multi))


class UseSelect(discord.ui.Select):
    def __init__(self, game: Game, user_id: int):
        p = game.player(user_id)
        options = []
        self.map = {}
        extra = game.pay_kwargs(user_id, action=True)["extra_any"]
        for cid in p.field:
            d = CARD_DEFS[cid]
            if game.defended_until.get((user_id, cid), -1) > game.turns_taken:
                continue
            if (user_id, cid) in game.used_cards:
                continue
            for ai, a in enumerate(d.get("actions", [])):
                if "(passive)" in a.get("name", "").lower():
                    continue
                label = f"{d['name']}: {a['name']}"[:100]
                desc = f"Cost: {cost_str(a.get('cost'))}" + (
                    " (+1 Zone Defense)" if extra else ""
                )
                val = f"{cid}:{ai}"
                options.append(
                    discord.SelectOption(label=label, value=val, description=desc[:100])
                )
                self.map[val] = (cid, ai)
        if not options:
            options = [discord.SelectOption(label="No usable actions", value="none")]
        super().__init__(
            placeholder="Use an action from a card in play",
            options=options[:25],
            min_values=1,
            max_values=1,
        )
        self.game = game
        self.user_id = user_id

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            return await interaction.response.send_message(
                "this isn't your menu", ephemeral=True
            )
        if self.game.over:
            return await interaction.response.send_message(
                "game is over (20 turns played)", ephemeral=True
            )
        if interaction.user.id != self.game.current:
            return await interaction.response.send_message(
                f"it's not your turn — it's <@{self.game.current}>'s turn",
                ephemeral=True,
            )
        val = self.values[0]
        if val == "none":
            return await interaction.response.send_message(
                "no usable actions", ephemeral=True
            )
        cid, ai = self.map.get(val, (None, -1))
        if cid is None:
            return await interaction.response.send_message(
                "invalid selection", ephemeral=True
            )
        d = CARD_DEFS[cid]
        a = d["actions"][ai]
        if self.game.card_counters.get((interaction.user.id, cid, "disabled")):
            return await interaction.response.send_message(
                f"**{d['name']}** is disabled for the rest of the match.",
                ephemeral=True,
            )
        if (interaction.user.id, cid) in self.game.used_cards:
            return await interaction.response.send_message(
                f"**{d['name']}** has already been used this turn.", ephemeral=True
            )
        p = self.game.player(interaction.user.id)
        new_hand, paid = pay_cost(
            p.hand,
            a.get("cost"),
            **self.game.pay_kwargs(interaction.user.id, action=True),
        )
        if new_hand is None:
            extra = self.game.pay_kwargs(interaction.user.id, action=True)["extra_any"]
            suffix = " (+1 Zone Defense)" if extra else ""
            return await interaction.response.send_message(
                f"can't pay cost: {cost_str(a.get('cost'))}{suffix}", ephemeral=True
            )
        p.hand = new_hand
        await finish_action(
            interaction, self.game, interaction.user.id, cid, ai, paid_cards=paid
        )


class UseView(discord.ui.View):
    def __init__(self, game: Game, user_id: int):
        super().__init__(timeout=120)
        self.add_item(UseSelect(game, user_id))


class BoardView(discord.ui.View):
    def __init__(self, game: Game):
        super().__init__(timeout=None)
        self.game = game

    async def _check_player(self, interaction: discord.Interaction):
        if interaction.user.id not in self.game.players:
            await interaction.response.send_message(
                "you're not in this game", ephemeral=True
            )
            return False
        return True

    async def _check_turn(self, interaction: discord.Interaction):
        if self.game.over:
            await interaction.response.send_message(
                "game is over (20 turns played)", ephemeral=True
            )
            return False
        if interaction.user.id != self.game.current:
            await interaction.response.send_message(
                f"it's not your turn — it's <@{self.game.current}>'s turn",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(
        label="Hand", style=discord.ButtonStyle.secondary, custom_id="tcg_hand"
    )
    async def hand_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        if not await self._check_player(interaction):
            return
        p = self.game.player(interaction.user.id)
        if not p.hand:
            return await interaction.response.send_message(
                "your hand is empty", ephemeral=True
            )
        if p.hand_msg:
            try:
                await p.hand_msg.delete()
            except Exception:
                pass
            p.hand_msg = None
        img = discord.File(io.BytesIO(render_hand(p.hand)), filename="hand.png")
        await interaction.response.send_message(
            file=img, view=HandView(self.game, interaction.user.id), ephemeral=True
        )
        p.hand_msg = await interaction.original_response()

    @discord.ui.button(
        label="Use card", style=discord.ButtonStyle.success, custom_id="tcg_use"
    )
    async def use_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        if not await self._check_player(interaction):
            return
        if not await self._check_turn(interaction):
            return
        p = self.game.player(interaction.user.id)
        if not p.field:
            return await interaction.response.send_message(
                "you have no cards in play", ephemeral=True
            )
        await interaction.response.send_message(
            "Choose an action:",
            view=UseView(self.game, interaction.user.id),
            ephemeral=True,
        )

    @discord.ui.button(
        label="End turn", style=discord.ButtonStyle.danger, custom_id="tcg_end"
    )
    async def end_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        if not await self._check_player(interaction):
            return
        if self.game.over:
            return await interaction.response.send_message(
                "game is over (20 turns played)", ephemeral=True
            )
        if interaction.user.id != self.game.current:
            return await interaction.response.send_message(
                "it's not your turn", ephemeral=True
            )
        uid = interaction.user.id
        self.game.player(uid).turn_multiplier = 1
        self.game.turn_points[uid] = 0
        self.game.used_cards.clear()
        extra = (
            1 if self.game.extra_draw_until.get(uid, -1) > self.game.turns_taken else 0
        )
        drawn = self.game.draw(uid, 2 + extra)
        self.game.turns_taken += 1
        self.game.turn_index = (self.game.turn_index + 1) % len(self.game.turn_order)
        if not self.game.over:
            self.game.log = []
        if self.game.over:
            ranked = sorted(
                self.game.turn_order,
                key=lambda u: self.game.player(u).points,
                reverse=True,
            )
            scores = " | ".join(
                f"<@{u}>: {self.game.player(u).points} pts"
                for u in self.game.turn_order
            )
            if (
                len(ranked) == 2
                and self.game.player(ranked[0]).points
                == self.game.player(ranked[1]).points
            ):
                msg = f"Game over after {MAX_TURNS} turns — tie! {scores}"
            else:
                msg = (
                    f"Game over after {MAX_TURNS} turns — <@{ranked[0]}> wins! {scores}"
                )
            await interaction.response.send_message(msg)
        else:
            draw_note = f" Drew {len(drawn)} cards." if drawn else " (deck empty)"
            await interaction.response.send_message(
                f"Turn passed. <@{self.game.current}> is up.{draw_note}",
                ephemeral=True,
            )
        await update_board_message(interaction, self.game)


async def refresh_hand_message(interaction: discord.Interaction, game: Game, uid: int):
    p = game.player(uid)
    if not p or p.hand_msg is None:
        return
    try:
        img = discord.File(io.BytesIO(render_hand(p.hand)), filename="hand.png")
        await p.hand_msg.edit(attachments=[img], view=HandView(game, uid))
    except Exception:
        p.hand_msg = None


async def update_board_message(interaction: discord.Interaction, game: Game):
    for uid in game.turn_order:
        await refresh_hand_message(interaction, game, uid)
    if not game.message_id:
        return
    try:
        msg = await interaction.channel.fetch_message(game.message_id)
        board = discord.File(io.BytesIO(render_board(game)), filename="board.png")
        embed = discord.Embed(
            title="TCG Game",
            description=board_description(game),
            color=discord.Color.green(),
        )
        embed.set_image(url="attachment://board.png")
        await msg.edit(embed=embed, attachments=[board], view=BoardView(game))
    except Exception as e:
        print(f"tcg board update failed: {e}")

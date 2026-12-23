"""Бот торгует только по уточнениям к новостям. Обучен на 48 днях train.

В уточнении есть метрика (отмены, расторжения, просрочки, доработки - плохо;
продления, повторные заказы, оплаты в срок, без доработки - хорошо), факт и план.
Сюрприз = (факт - план) со знаком метрики. Если это цифры своей сети, цена идёт
по знаку сюрприза, если соседней или конкурирующей, то в противоположную сторону.
На train правило угадывало направление за 30 секунд примерно в 85-90% случаев.

Цена реагирует одним скачком через 5-10 секунд после новости и потом стоит на месте
(в среднем около 60 б.п. при издержках 10-15 б.п.). Поэтому бот покупает в первые
секунды, пока скачка нет, заявками IOC по 10 акций, допуская заход на DEPTH тиков
вглубь стакана (на лучшей цене часто лежит меньше 10 акций), но не дороже CHASE от
цены в момент новости. Через HOLD секунд он продаёт всё одной-двумя заявками в секунду.
Коротких продаж нет, поэтому плохой сигнал только закрывает позицию, а в остальное время
бот сидит в деньгах: стакан и тренд не окупали комиссии и спред.
"""
import re

HOLD = 18       # сколько секунд держать позицию
WINDOW = 6      # сколько секунд после новости можно покупать
CHASE = 0.004   # максимум переплаты к средней цене в момент новости
DEPTH = 15     # на сколько тиков выше лучшей цены разрешено заходить в стакан
SELL_DEPTH = 5 # на сколько тиков ниже лучшей покупки разрешено продавать
SHARE = 1.0     # какая доля свободных денег идёт на один сигнал


def signal(item):
    """+1 купить, -1 продавать, 0 не понятно. Только для уточнений."""
    if not item.get("reply_to_id"):
        return 0
    body = " ".join(item["text"].splitlines()[:-1]).lower()
    percents = [int(x) for x in re.findall(r"(\d+)\s*%", body)]
    plan = re.search(r"(?:по прогнозу —|ждали|заложили)\s*(\d+)\s*%", body)
    if len(percents) != 2 or not plan:
        return 0
    expected = int(plan.group(1))
    percents.remove(expected)
    surprise = percents[0] - expected
    if re.search(r"отмен[её]нн|расторгнут|просроченн|с доработк", body):
        surprise = -surprise
    elif not re.search(r"продл[её]нн|повторных|в срок|без доработк", body):
        return 0
    if re.search(r"соседн|конкур", body):
        surprise = -surprise
    elif not re.search(r"своих|свою|наших|нашей", body):
        return 0
    return (surprise > 0) - (surprise < 0)


def init(meta):
    specs = meta["instruments"]
    return {
        "tick": {s: v["tick_size_kopecks"] for s, v in specs.items()},
        "sector": {s: v["sector"] for s, v in specs.items()},
        "max_position": meta["max_position"],
        "duration": meta["duration_s"],
        "deals": {}, 
    }


def targets_of(item, state):
    names = [s for s in item["mentioned_symbols"] if s in state["tick"]]
    if names:
        return names
    sectors = item["mentioned_sectors"]
    if sectors:
        return [s for s, g in state["sector"].items() if g in sectors]
    return sorted(state["tick"])


def read_news(obs, state):
    step = obs["step"]
    for item in obs["news"]:
        direction = signal(item)
        if not direction:
            continue
        symbols = targets_of(item, state)
        for s in symbols:
            if direction < 0:
                if s in state["deals"]:
                    state["deals"][s]["exit"] = step
                continue
            book = obs["books"][s]
            if not book["bids"] or not book["asks"] or step > state["duration"] - HOLD - 30:
                continue
            mid = (book["bids"][0][0] + book["asks"][0][0]) / 2
            budget = int(obs["portfolio"]["free_cash_kopecks"] * SHARE) // len(symbols)
            qty = min(state["max_position"], int(budget / (mid * state["tick"][s] * 1.01)))
            if qty:
                state["deals"][s] = {"qty": qty, "until": step + WINDOW,
                                     "exit": step + HOLD, "cap": int(mid * (1 + CHASE))}


def decide(obs, state):
    read_news(obs, state)
    step, p = obs["step"], obs["portfolio"]
    if step + 1 >= state["duration"]:
        return {"type": "NOOP"}
    selling = {}
    for entry in obs["pending"]:
        c = entry["command"]
        if c["type"] == "PLACE" and c["side"] == "SELL":
            selling[c["symbol"]] = selling.get(c["symbol"], 0) + c["qty_lots"]
    for s in sorted(state["tick"]):
        deal = state["deals"].get(s)
        if deal and step < deal["exit"] and step < state["duration"] - 40:
            continue
        qty = min(10, p["free_positions"][s] - selling.get(s, 0))
        bids = obs["books"][s]["bids"]
        if qty > 0 and bids:
            return {"type": "PLACE", "symbol": s, "side": "SELL", "qty_lots": qty,
                    "price_ticks": max(1, bids[0][0] - SELL_DEPTH), "tif": "IOC"}
    best = None
    for s, deal in state["deals"].items():
        have = p["positions"][s] + p["pending_buys"][s]
        asks = obs["books"][s]["asks"]
        if step > deal["until"] or step >= deal["exit"] or have >= deal["qty"] or not asks:
            continue
        ask = asks[0][0]
        if ask > deal["cap"]:
            continue
        cost = ask * state["tick"][s]
        qty = min(10, deal["qty"] - have, p["free_cash_kopecks"] // (cost + (cost + 1999) // 2000))
        if qty > 0 and (best is None or have / deal["qty"] < best[0]):
            best = (have / deal["qty"], s, qty, ask)
    if best:
        _, s, qty, ask = best
        return {"type": "PLACE", "symbol": s, "side": "BUY", "qty_lots": qty,
                "price_ticks": min(ask + DEPTH, state["deals"][s]["cap"]), "tif": "IOC"}
    return {"type": "NOOP"}


def act(obs, state):
    return decide(obs, state), state
